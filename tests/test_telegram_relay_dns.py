"""
Issue #46: the Telegram relay set on the panel is reached even when the
server's own DNS will not give its address — and the address guard still
never lets a request go anywhere internal.

The scheduler's log said, poll after poll:
  [telegram] getUpdates via relay refused: نام «…» پیدا نشد
  [assistant] poll crashed: BlockedAddress: …
Before the relay could be used, the guard asked the server's resolver alone,
and gave it 5 seconds. Now (app/services/net_guard.py, pin_https) the
server's resolver gets a longer budget and one retry; then a DNS-over-HTTPS
resolver fixed in the code is asked; or root names the address. Every answer
must be public, and the request goes to the checked address with the relay's
name as Host and SNI, so TLS still checks the relay's own certificate.

No network: getaddrinfo is a stub, and HTTP — Telegram, the relay and the
DNS-over-HTTPS resolvers alike — is httpx's MockTransport.
"""
import asyncio
import json
import os
import socket
import sys
import time

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_test_relay_dns.db")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from fastapi import HTTPException  # noqa: E402

from app.services import backup_service as bk  # noqa: E402
from app.services import net_guard, secret_box  # noqa: E402
from app.services.net_guard import BlockedAddress  # noqa: E402

# what the code ships with — tests/conftest.py empties it for every other test
SHIPPED_DOH = net_guard.DOH_RESOLVERS

RELAY = "https://relay.example"
HOST = "relay.example"
RELAY_IP = "93.184.216.34"      # where the relay answers, with its own certificate
OTHER_IP = "93.184.216.35"      # public, but not the relay
FILTERED = "10.10.34.36"        # what a filtering resolver answers for a blocked name
TOKEN = "123456:" + "x" * 35
ROUTE = bk._route("relay", [], RELAY, "k")


class Net:
    """The server's resolver, the DNS-over-HTTPS resolvers, Telegram (filtered)
    and the relay, all recorded.

    dns[host]  — a list of addresses, an exception, or a callable giving one;
                 a name not in it does not exist.
    doh[name]  — a list of addresses, or "nx"; a name not in it means the
                 resolvers cannot be reached from the server at all.
    """
    def __init__(self, monkeypatch):
        self.dns, self.doh = {}, {}
        self.dns_delay = 0.0
        self.asked, self.doh_asked, self.sent = [], [], []
        self.doh_down = set()
        self.relay_at = {RELAY_IP}
        self.direct_works = False
        self.answer = {"ok": True, "result": []}
        self.slow = False                   # the relay connects, then never answers
        monkeypatch.setattr(socket, "getaddrinfo", self._getaddrinfo)
        real = httpx.AsyncClient
        handler = self._handle

        class Fake(real):
            def __init__(self, *a, **kw):
                kw.pop("proxy", None)
                kw["transport"] = httpx.MockTransport(handler)
                super().__init__(*a, **kw)
        monkeypatch.setattr(httpx, "AsyncClient", Fake)

    def _getaddrinfo(self, host, port, family=0, type=0, proto=0, flags=0):
        self.asked.append(host)
        if self.dns_delay:
            time.sleep(self.dns_delay)
        answer = self.dns.get(host, socket.gaierror(socket.EAI_NONAME, "Name or service not known"))
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))
                for ip in answer]

    def _handle(self, req):
        where = req.url.host
        if any(where == httpx.URL(r).host for r in SHIPPED_DOH):
            name = req.url.params.get("name")
            self.doh_asked.append((where, name))
            if where in self.doh_down or name not in self.doh:
                raise httpx.ConnectError("unreachable from here")
            if self.doh[name] == "nx":
                return httpx.Response(200, json={"Status": 3})
            answer = [{"name": name, "type": 5, "TTL": 300, "data": "edge.example."}]      # a CNAME on the way
            answer += [{"name": "edge.example.", "type": 1, "TTL": 300, "data": ip} for ip in self.doh[name]]
            return httpx.Response(200, json={"Status": 0, "Answer": answer})
        self.sent.append({"to": where, "host": req.headers.get("host"), "sni": req.extensions.get("sni_hostname"),
                          "key": req.headers.get("X-Relay-Key"), "path": req.url.path})
        if where == "api.telegram.org":
            if self.direct_works:
                return httpx.Response(200, json=self.answer)
            raise httpx.ConnectTimeout("filtered")
        if where not in self.relay_at:
            # in life: TLS refuses, the certificate is not the relay's
            raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        if self.slow:
            raise httpx.ReadTimeout("no answer in time")
        return httpx.Response(200, json=self.answer)

    def to_relay(self):
        return [s for s in self.sent if s["to"] != "api.telegram.org"]


@pytest.fixture
def net(monkeypatch):
    monkeypatch.setattr(bk, "_direct_down_until", 0.0)
    monkeypatch.setattr(bk.settings, "telegram_direct_first", "1", raising=False)
    monkeypatch.setattr(bk.settings, "telegram_api_base", "", raising=False)
    monkeypatch.setattr(bk.settings, "telegram_proxy", "", raising=False)
    monkeypatch.setattr(net_guard, "DOH_RESOLVERS", SHIPPED_DOH)
    return Net(monkeypatch)


def poll(route=ROUTE):
    return asyncio.run(bk.tg_request(TOKEN, "getUpdates", route, params={"timeout": 25}, timeout=40))


def eai_again():
    return socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")


# ── the issue: the relay is up, the server's DNS will not say where ──────────

class TestTheRelayIsReachedAgain:

    def test_a_name_the_servers_dns_cannot_find_is_found_over_https(self, net):
        """The log line «getUpdates via relay refused: نام «…» پیدا نشد»."""
        net.dns[HOST] = eai_again()
        net.doh[HOST] = [RELAY_IP]
        resp, used = poll()
        assert used == "relay" and resp.status_code == 200
        assert net.to_relay() == [{"to": RELAY_IP, "host": HOST, "sni": HOST, "key": "k",
                                   "path": f"/bot{TOKEN}/getUpdates"}]

    def test_a_name_the_servers_dns_answers_with_the_filter_address(self, net):
        net.dns[HOST] = [FILTERED]
        net.doh[HOST] = [RELAY_IP]
        resp, used = poll()
        assert used == "relay" and resp.status_code == 200
        assert [s["to"] for s in net.to_relay()] == [RELAY_IP], "nothing goes to the filter's address"

    def test_a_lookup_slower_than_the_old_five_seconds_still_counts(self, net, monkeypatch):
        """The guard's 5-second budget stays for everything else; the relay's
        lookup has its own, longer one (scaled down here)."""
        monkeypatch.setattr(net_guard, "RESOLVE_TIMEOUT", 0.2)
        net.dns[HOST], net.dns_delay = [RELAY_IP], 0.4
        resp, used = poll()
        assert used == "relay" and net.to_relay()[0]["to"] == RELAY_IP
        assert net.doh_asked == [], "the server's own answer was good enough"

    def test_try_again_is_tried_again_once(self, net):
        answers = iter([eai_again(), [RELAY_IP]])
        net.dns[HOST] = lambda: next(answers)
        _resp, used = poll()
        assert used == "relay" and net.asked.count(HOST) == 2 and net.doh_asked == []

    def test_no_such_name_is_not_asked_twice_before_going_over_https(self, net):
        net.doh[HOST] = [RELAY_IP]
        _resp, used = poll()
        assert used == "relay" and net.asked.count(HOST) == 1

    def test_the_assistants_poll_gets_its_updates(self, net, monkeypatch):
        """«[assistant] poll crashed: BlockedAddress» — no more."""
        from app.ai import assistant
        net.dns[HOST] = eai_again()
        net.doh[HOST] = [RELAY_IP]

        async def cfg(_db):
            return {"token": TOKEN, "chat_id": "", "source": "panel"}

        async def route(_db):
            return ROUTE

        async def yes(_db):
            return True

        async def zero(_db):
            return 0
        monkeypatch.setattr(bk, "resolve_telegram", cfg)
        monkeypatch.setattr(bk, "resolve_route", route)
        monkeypatch.setattr(assistant, "enabled", yes)
        monkeypatch.setattr(assistant, "_offset", zero)
        assert asyncio.run(assistant.poll_once(None)) == {"updates": 0, "answered": 0, "offset": 0}

    def test_the_nightly_backup_is_delivered(self, net, store, tmp_path):
        net.dns[HOST] = eai_again()
        net.doh[HOST] = [RELAY_IP]
        store.rows.update({bk.KEY_TOKEN: secret_box.encrypt(TOKEN), bk.KEY_CHAT: "42",
                           bk.KEY_PROXY_MODE: "relay", bk.KEY_RELAY: RELAY,
                           bk.KEY_RELAY_KEY: secret_box.encrypt("k")})
        f = tmp_path / "sorinflow-backup-20261005-0000.json.gz"
        f.write_bytes(b"x" * 100)
        assert asyncio.run(bk.send_to_telegram(f, store)) is True
        sent = net.to_relay()
        assert sent[-1]["to"] == RELAY_IP and sent[-1]["sni"] == HOST and sent[-1]["path"].endswith("/sendDocument")
        assert json.loads(store.rows[bk.KEY_LAST])["ok"] is True


# ── what the guard is for, and what no fix may undo ──────────────────────────

class TestNeverInside:

    def test_internal_from_the_server_and_over_https_is_refused_and_nothing_is_sent(self, net):
        net.dns[HOST] = ["10.0.0.9"]
        net.doh[HOST] = ["10.0.0.9"]
        with pytest.raises(BlockedAddress, match="نشانی داخلی"):
            poll()
        assert net.to_relay() == []

    def test_an_internal_answer_over_https_is_refused(self, net):
        net.doh[HOST] = ["127.0.0.1"]
        with pytest.raises(BlockedAddress, match="DNS عمومی هم به نشانی داخلی"):
            poll()
        assert net.to_relay() == []

    def test_one_internal_address_among_public_ones_refuses_the_name(self, net):
        net.dns[HOST] = eai_again()
        net.doh[HOST] = [RELAY_IP, "169.254.169.254"]
        with pytest.raises(BlockedAddress):
            poll()
        assert net.to_relay() == []

    def test_the_dns_over_https_resolvers_are_fixed_public_addresses(self, net):
        """Nothing on the panel or in a request decides where that question
        goes, and asking it needs no DNS of its own."""
        assert SHIPPED_DOH
        for r in SHIPPED_DOH:
            u = httpx.URL(r)
            assert u.scheme == "https" and net_guard.is_ip(u.host) and net_guard.is_public(u.host)
        net.doh[HOST] = [RELAY_IP]
        poll()
        assert net.asked == [HOST], "only the relay's name was asked of the server's resolver"
        assert net.doh_asked == [(httpx.URL(SHIPPED_DOH[0]).host, HOST)]

    def test_an_address_found_over_https_still_has_to_be_the_relay_in_tls(self, net):
        """A resolver that lies sends the call to an address whose certificate
        is not the relay's: refused there, and that address is not kept."""
        net.doh[HOST] = [OTHER_IP]
        with pytest.raises(httpx.ConnectError):
            poll()
        assert net.to_relay()[0] == {"to": OTHER_IP, "host": HOST, "sni": HOST, "key": "k",
                                     "path": f"/bot{TOKEN}/getUpdates"}
        assert net_guard._pins == {}


# ── what the panel says ──────────────────────────────────────────────────────

class TestWhatThePanelSays:

    def test_nothing_from_the_server_and_no_answer_over_https(self, net):
        with pytest.raises(BlockedAddress) as e:
            poll()
        assert str(e.value) == net_guard.RELAY_NOT_FOUND.format(host=HOST)
        assert "DNS سرور نام رله" in str(e.value) and "نشانی IP ثابت رله" in str(e.value)

    def test_the_filter_address_and_no_answer_over_https(self, net):
        net.dns[HOST] = [FILTERED]
        with pytest.raises(BlockedAddress) as e:
            poll()
        assert "نشانی داخلی داد (معمولاً پاسخ فیلترینگ)" in str(e.value) and "نشانی IP ثابت رله" in str(e.value)
        assert net.to_relay() == []

    def test_a_name_that_does_not_exist_anywhere(self, net):
        net.doh[HOST] = "nx"
        with pytest.raises(BlockedAddress, match="در DNS عمومی هم پیدا نشد"):
            poll()

    def test_the_second_resolver_is_asked_when_the_first_does_not_answer(self, net):
        net.doh_down.add(httpx.URL(SHIPPED_DOH[0]).host)
        net.doh[HOST] = [RELAY_IP]
        _resp, used = poll()
        assert used == "relay" and [w for w, _ in net.doh_asked] == [httpx.URL(r).host for r in SHIPPED_DOH]

    def test_the_route_test_says_how_the_relays_address_was_found(self, net):
        net.dns[HOST] = eai_again()
        net.doh[HOST] = [RELAY_IP]
        relay = next(r for r in asyncio.run(bk.diagnose(TOKEN, ROUTE)) if r["route"] == "relay")
        assert relay["ok"] is True and relay["via"] == "doh" and relay["via_fa"] == "DNS-over-HTTPS"
        assert relay["address"] == RELAY_IP

        net.dns[HOST] = [RELAY_IP]
        relay = next(r for r in asyncio.run(bk.diagnose(TOKEN, ROUTE)) if r["route"] == "relay")
        assert relay["ok"] is True and relay["via_fa"] == "DNS سرور", "looked up afresh, not from the cache"

    def test_the_route_test_names_the_failure_and_the_fix(self, net):
        relay = next(r for r in asyncio.run(bk.diagnose(TOKEN, ROUTE)) if r["route"] == "relay")
        assert relay["ok"] is False and relay["error"] == net_guard.RELAY_NOT_FOUND.format(host=HOST)

    def test_test_this_way_says_how_too(self, net):
        net.dns[HOST] = eai_again()
        net.doh[HOST] = [RELAY_IP]
        net.answer = {"ok": True, "result": {"username": "sorin_bot"}}
        info = asyncio.run(bk.telegram_ping(TOKEN, route=ROUTE))
        assert info["bot"] == "sorin_bot" and info["via"] == f"رله {RELAY} — نشانی از DNS-over-HTTPS"


# ── root's fixed address ─────────────────────────────────────────────────────

def fixed(ip):
    return bk._route("relay", [], RELAY, "k", ip)


class TestTheFixedAddress:

    def test_it_is_used_without_asking_any_dns(self, net):
        resp, used = poll(fixed(RELAY_IP))
        assert used == "relay" and resp.status_code == 200
        assert net.asked == [] and net.doh_asked == []
        assert net.to_relay()[0]["to"] == RELAY_IP and net.to_relay()[0]["sni"] == HOST

    def test_a_wrong_one_fails_closed_and_says_what_to_do(self, net):
        with pytest.raises(bk.RelayAddressError) as e:
            poll(fixed(OTHER_IP))
        assert OTHER_IP in str(e.value) and "پاک کنید" in str(e.value)
        assert net.asked == [] and net.doh_asked == [], "no falling back to some other address"
        relay = next(r for r in asyncio.run(bk.diagnose(TOKEN, fixed(OTHER_IP))) if r["route"] == "relay")
        assert relay["ok"] is False and relay["via"] == "fixed" and "پاک کنید" in relay["error"]

    def test_a_slow_answer_there_is_not_blamed_on_the_address(self, net):
        net.slow = True
        with pytest.raises(httpx.ReadTimeout):
            poll(fixed(RELAY_IP))

    def test_the_route_test_shows_it(self, net):
        relay = next(r for r in asyncio.run(bk.diagnose(TOKEN, fixed(RELAY_IP))) if r["route"] == "relay")
        assert relay["ok"] is True and relay["via_fa"] == "نشانی IP ثابت" and relay["address"] == RELAY_IP

    @pytest.mark.parametrize("ip", ["10.0.0.1", "127.0.0.1", "169.254.169.254", "::1", "relay.example"])
    def test_an_internal_one_is_refused_even_straight_from_the_database(self, net, ip):
        with pytest.raises(BlockedAddress, match="نشانی IP ثابت رله"):
            poll(fixed(ip))
        assert net.to_relay() == []


# ── setting it: root alone, a public address alone ───────────────────────────

class _User:
    def __init__(self, role):
        self.username, self.role = role, role


ROOT, BOSS = _User("root"), _User("super_admin")


class _Store:
    def __init__(self):
        self.rows = {}


@pytest.fixture
def store(monkeypatch):
    db = _Store()

    async def get_many(_db, keys):
        return {k: db.rows[k] for k in keys if k in db.rows}

    async def put(_db, key, value, actor=""):
        db.rows[key] = value
    monkeypatch.setattr(secret_box, "get_many", get_many)
    monkeypatch.setattr(secret_box, "put", put)
    monkeypatch.setattr(bk.settings, "telegram_bot_token", "", raising=False)
    monkeypatch.setattr(bk.settings, "telegram_chat_id", "", raising=False)
    return db


def put(payload, user, db):
    from app.api.routes.backup import put_backup_settings
    return asyncio.run(put_backup_settings(payload, db=db, user=user))


class TestSettingIt:

    def test_only_root_may_set_or_try_it(self, net, store):
        from app.api.routes.backup import BackupSettingsIn, ProbeIn, _route_for
        for raw in (RELAY_IP, ""):
            with pytest.raises(HTTPException) as e:
                put(BackupSettingsIn(relay_ip=raw), BOSS, store)
            assert e.value.status_code == 403
        with pytest.raises(HTTPException) as e:
            asyncio.run(_route_for(ProbeIn(proxy_mode="relay", relay=RELAY, relay_ip=RELAY_IP), store, BOSS))
        assert e.value.status_code == 403
        assert bk.KEY_RELAY_IP not in store.rows

    @pytest.mark.parametrize("raw", ["10.10.34.36", "192.168.1.5", "127.0.0.1", "::1", "100.64.0.1"])
    def test_root_cannot_save_an_internal_one(self, net, store, raw):
        from app.api.routes.backup import BackupSettingsIn
        with pytest.raises(HTTPException) as e:
            put(BackupSettingsIn(relay_ip=raw), ROOT, store)
        assert e.value.status_code == 400 and "عمومی" in e.value.detail
        assert bk.KEY_RELAY_IP not in store.rows

    def test_root_cannot_save_a_name_instead(self, net, store):
        from app.api.routes.backup import BackupSettingsIn
        with pytest.raises(HTTPException) as e:
            put(BackupSettingsIn(relay_ip="relay.example"), ROOT, store)
        assert e.value.status_code == 400 and "نه نام" in e.value.detail

    def test_nothing_is_written_when_it_is_refused(self, net, store):
        from app.api.routes.backup import BackupSettingsIn
        with pytest.raises(HTTPException):
            put(BackupSettingsIn(chat_id="42", relay_ip="10.0.0.1"), ROOT, store)
        assert store.rows == {}

    def test_root_saves_a_public_one_and_the_relay_is_checked_against_it(self, net, store):
        """The server's DNS and DNS-over-HTTPS both fail here: saving the relay
        alone is refused with the fix in the message, and with the fixed
        address it goes through — and the nightly route carries it."""
        from app.api.routes.backup import BackupSettingsIn
        with pytest.raises(HTTPException) as e:
            put(BackupSettingsIn(proxy_mode="relay", relay=RELAY), ROOT, store)
        assert e.value.status_code == 400 and "نشانی IP ثابت رله" in e.value.detail

        st = put(BackupSettingsIn(proxy_mode="relay", relay=RELAY, relay_ip=f" {RELAY_IP} "), ROOT, store)
        assert store.rows[bk.KEY_RELAY_IP] == RELAY_IP and st["relay_ip"] == RELAY_IP
        assert st["relay_ip_editable"] is True and "نشانی IP ثابت" in st["route_label"]
        route = asyncio.run(bk.resolve_route(store))
        assert route["relay_ip"] == RELAY_IP
        net.asked.clear()
        net.doh_asked.clear()
        _resp, used = poll(route)
        assert used == "relay" and net.asked == [] and net.doh_asked == []

    def test_super_admin_sees_it_but_may_not_edit_it(self, net, store):
        from app.api.routes.backup import backup_status
        store.rows[bk.KEY_RELAY_IP] = RELAY_IP
        st = asyncio.run(backup_status(db=store, user=BOSS))
        assert st["relay_ip"] == RELAY_IP and st["relay_ip_editable"] is False
        # and saving the rest of the card does not touch it
        from app.api.routes.backup import BackupSettingsIn
        put(BackupSettingsIn(chat_id="42"), BOSS, store)
        assert store.rows[bk.KEY_RELAY_IP] == RELAY_IP

    def test_clearing_it(self, net, store):
        from app.api.routes.backup import BackupSettingsIn
        store.rows[bk.KEY_RELAY_IP] = RELAY_IP
        put(BackupSettingsIn(relay_ip=""), ROOT, store)
        assert store.rows[bk.KEY_RELAY_IP] is None

    def test_a_typed_one_is_tried_before_it_is_saved(self, net, store):
        from app.api.routes.backup import ProbeIn, _route_for
        route = asyncio.run(_route_for(ProbeIn(proxy_mode="relay", relay=RELAY, relay_ip=RELAY_IP), store, ROOT))
        assert route["relay_ip"] == RELAY_IP and bk.KEY_RELAY_IP not in store.rows
        store.rows[bk.KEY_RELAY_IP] = RELAY_IP
        route = asyncio.run(_route_for(ProbeIn(proxy_mode="relay", relay=RELAY), store, BOSS))
        assert route["relay_ip"] == RELAY_IP, "without one typed, the saved one is tried"


# ── the cache ────────────────────────────────────────────────────────────────

class TestTheCache:

    @pytest.fixture
    def clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(net_guard, "_clock", lambda: now[0])
        return now

    def test_a_found_address_is_reused_for_a_few_minutes(self, net, clock):
        net.dns[HOST] = eai_again()
        net.doh[HOST] = [RELAY_IP]
        poll()
        clock[0] += net_guard.PIN_TTL - 1
        poll()
        assert net.asked.count(HOST) == 2, "one lookup (and its retry), not one per call"
        assert len(net.doh_asked) == 1 and len(net.to_relay()) == 2

    def test_then_it_is_looked_up_again(self, net, clock):
        net.dns[HOST] = [RELAY_IP]
        poll()
        clock[0] += net_guard.PIN_TTL + 1
        net.dns[HOST] = [OTHER_IP]
        net.relay_at = {OTHER_IP}           # the relay moved
        _resp, used = poll()
        assert used == "relay" and net.to_relay()[-1]["to"] == OTHER_IP

    def test_an_address_that_stopped_answering_is_not_kept(self, net, clock):
        net.dns[HOST] = [RELAY_IP]
        poll()
        net.relay_at = {OTHER_IP}           # the relay moved, inside the cache's minutes
        with pytest.raises(httpx.ConnectError):
            poll()
        net.dns[HOST] = [OTHER_IP]
        _resp, used = poll()
        assert used == "relay" and net.to_relay()[-1]["to"] == OTHER_IP

    def test_a_slow_answer_keeps_the_address(self, net, clock):
        net.dns[HOST] = [RELAY_IP]
        net.slow = True
        with pytest.raises(httpx.ReadTimeout):
            poll()
        net.slow = False
        poll()
        assert net.asked.count(HOST) == 1


# ── the direct way, and the operator's own relay, are as they were ──────────

class TestNothingElseChanges:

    def test_when_direct_works_the_relay_is_not_even_looked_up(self, net):
        net.direct_works = True
        _resp, used = poll()
        assert used == "direct" and net.asked == [] and net.doh_asked == [] and net.to_relay() == []

    def test_direct_still_goes_by_name(self, net):
        net.doh[HOST] = [RELAY_IP]
        poll()
        direct = net.sent[0]
        assert direct["to"] == "api.telegram.org" and direct["host"] == "api.telegram.org" and direct["sni"] is None

    def test_the_operators_relay_from_the_environment_is_still_reached_by_name(self, net, monkeypatch):
        monkeypatch.setattr(bk.settings, "telegram_api_base", RELAY, raising=False)
        net.relay_at = {HOST}
        _resp, used = poll()
        assert used == "relay" and net.to_relay()[0]["to"] == HOST
        assert net.asked == [] and net.doh_asked == []
