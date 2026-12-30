"""
The login routes around one Divar login browser (issue #42).

«Target page, context or browser has been closed» was the panel's answer to
a code that was still being checked: starting a new login for the number
closed the browser the check was running in, and so did a second check of the
same login finishing first. The browser is one per number and every request
that touches it now takes its turn.

Also here, the answers the panel acts on: a code Divar refused leaves the
login open for the next code to arrive (the stale-code case from the issue —
two «ارسال کد» presses, the first press's code arriving first and failing), a
login Divar refused to text closes its browser at once, and a code that is on
its way says how long to wait before asking again.

The route functions are called directly with a fake browser behind them; the
ownership checks they make first have their own Postgres tests
(test_divar_numbers_are_personal.py) and are stubbed here. The numbers below
are made up.
"""
import asyncio
import os
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_login_routes.db")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/9")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from app.api.routes import auth as R  # noqa: E402
from app.schemas import LoginRequest, OTPVerifyRequest  # noqa: E402

PHONE = "09120000042"
OTHER = "09120000043"


class User:
    def __init__(self, uid=7):
        self.id, self.divar_phone, self.role = uid, None, "admin"


class _Rows:
    def scalar_one_or_none(self):
        return None

    def scalars(self):
        return self

    def all(self):
        return []


class DB:
    def __init__(self):
        self.added = []

    async def execute(self, *a, **k):
        return _Rows()

    def add(self, x):
        self.added.append(x)

    async def flush(self):
        pass

    async def commit(self):
        pass


class FakeAuth:
    """One login browser. `login` and `verify` are what Divar answers;
    `gate` (an Event) holds a verify mid-flight until the test lets it go."""

    instances: list = []

    def __init__(self, db=None, *, login=None, verify=None):
        self.login_result = login or {"success": False, "requires_code": True,
                                      "reason": "code_sent", "message": "sent"}
        self.verify_result = verify or {"success": False, "reason": "otp_rejected",
                                        "message": "rejected"}
        self.gate = None
        self.closed = False
        self.active = 0
        self.max_active = 0
        self.codes = []
        self.started = asyncio.Event()
        FakeAuth.instances.append(self)

    async def login_with_phone(self, phone, wait_for_code=True):
        return dict(self.login_result)

    async def submit_otp_code(self, code, phone_number=None):
        if self.closed:
            return {"success": False, "reason": "browser_closed", "message": "closed under us"}
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.codes.append(code)
        self.started.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
            else:
                await asyncio.sleep(0.01)
            if self.closed:
                return {"success": False, "reason": "browser_closed",
                        "message": "OTP verification failed: Target page, context or browser has been closed"}
            return dict(self.verify_result)
        finally:
            self.active -= 1

    async def close_browser(self):
        self.closed = True


@pytest.fixture(autouse=True)
def wired(monkeypatch):
    from _fake_redis import patch_redis
    patch_redis(monkeypatch, R)

    async def _mine(db, user, phone):
        return None
    monkeypatch.setattr(R, "_refuse_somebody_elses", _mine)
    FakeAuth.instances = []
    monkeypatch.setattr(R, "DivarAuth", FakeAuth)
    R._login_done.clear()
    yield
    for p in (PHONE, OTHER):
        R.auth_instances.pop(p, None)
    R._login_done.clear()
    assert not R._login_turns, "a turn on a login browser was never given back"


async def _open_login(phone=PHONE, user=None, **kw):
    """A login whose code step is open: a browser in auth_instances, the
    registry saying who started it."""
    a = FakeAuth(**kw)
    R.auth_instances[phone] = a
    await R._note_login_started(phone, (user or User()).id)
    return a


def _verify(code="135790", phone=PHONE, user=None):
    return R.verify_otp(OTPVerifyRequest(code=code), phone, DB(), user or User())


def _login(phone=PHONE, user=None):
    return R.initiate_login(LoginRequest(phone_number=phone), DB(), user or User())


class TestOneBrowserOneTurn:

    async def test_a_new_login_does_not_close_the_browser_a_code_is_being_checked_in(self):
        a = await _open_login()
        a.gate = asyncio.Event()
        checking = asyncio.create_task(_verify())
        await asyncio.wait_for(a.started.wait(), 2)

        with pytest.raises(HTTPException) as e:
            await _login()
        assert e.value.status_code == 409
        assert "کد" in e.value.detail, e.value.detail
        assert a.closed is False, "the browser was closed under the code being checked"

        a.gate.set()
        r = await asyncio.wait_for(checking, 2)
        assert "Target page" not in r.message

    async def test_two_checks_of_one_login_run_one_after_the_other(self):
        a = await _open_login()
        await asyncio.gather(_verify("111111"), _verify("222222"))
        assert a.max_active == 1, "two codes were typed into one Divar page at once"
        assert sorted(a.codes) == ["111111", "222222"]

    async def test_a_check_that_waited_for_a_successful_one_is_told_so(self, monkeypatch):
        """The old panel can send the same login twice (the forwarded code
        and the person typing it). The first one logs in and closes the
        browser; the second used to land on the closed browser."""
        a = await _open_login(verify={"success": True, "message": "ok",
                                      "cookies": [{"name": "sAccessToken", "value": "x"}]})
        a.gate = asyncio.Event()
        first = asyncio.create_task(_verify("111111"))
        await asyncio.wait_for(a.started.wait(), 2)
        second = asyncio.create_task(_verify("222222"))
        await asyncio.sleep(0.05)
        a.gate.set()
        r1 = await asyncio.wait_for(first, 2)
        r2 = await asyncio.wait_for(second, 2)
        assert r1.success is True
        assert r2.success is True, r2.message
        assert a.codes == ["111111"], "the second code was typed into a finished login"

    async def test_the_sweep_leaves_a_login_that_is_mid_check_alone(self):
        a = await _open_login()
        a.gate = asyncio.Event()
        checking = asyncio.create_task(_verify())
        await asyncio.wait_for(a.started.wait(), 2)
        # the registry entry ran out while the code was being checked
        await R._clear_login_started(PHONE)
        await R._sweep_auth_instances()
        assert a.closed is False and PHONE in R.auth_instances
        a.gate.set()
        await asyncio.wait_for(checking, 2)

    async def test_somebody_elses_check_is_refused_without_queueing_for_the_browser(self):
        """A colleague sending checks for the owner's number must not hold
        the number's turn — while one waits, the owner's «ارسال کد» would get
        «a code is being checked»."""
        a = await _open_login(user=User(7))
        a.gate = asyncio.Event()
        owners = asyncio.create_task(_verify(user=User(7)))
        await asyncio.wait_for(a.started.wait(), 2)
        with pytest.raises(HTTPException) as e:
            await asyncio.wait_for(_verify(user=User(8)), 0.5)
        assert e.value.status_code == 403
        assert a.codes == ["135790"], "the colleague's code reached the browser"
        a.gate.set()
        await asyncio.wait_for(owners, 2)
        assert not R._login_in_use(PHONE)

    async def test_a_login_for_another_number_is_not_held_up(self):
        a = await _open_login()
        a.gate = asyncio.Event()
        checking = asyncio.create_task(_verify())
        await asyncio.wait_for(a.started.wait(), 2)
        r = await asyncio.wait_for(_login(OTHER), 2)
        assert r.requires_code is True
        a.gate.set()
        await asyncio.wait_for(checking, 2)


class TestWhatThePanelIsTold:

    async def test_a_refused_code_keeps_the_login_open_for_the_next_one(self):
        a = await _open_login()
        r = await _verify()
        assert r.success is False and r.reason == "otp_rejected"
        assert r.login_open is True
        assert PHONE in R.auth_instances and a.closed is False

    async def test_a_closed_browser_ends_the_login_and_says_so(self):
        await _open_login(verify={"success": False, "reason": "browser_closed",
                                  "message": "پنجرهٔ ورود بسته شد"})
        r = await _verify()
        assert r.reason == "browser_closed" and r.login_open is False
        assert PHONE not in R.auth_instances

    async def test_a_login_divar_refused_to_text_closes_its_browser_at_once(self, monkeypatch):
        refused = {"success": False, "requires_code": False, "reason": "divar_refused",
                   "message": "دیوار کد نفرستاد"}

        def _make(db=None):
            return FakeAuth(db, login=refused)
        monkeypatch.setattr(R, "DivarAuth", _make)
        r = await _login()
        assert r.requires_code is False and r.reason == "divar_refused"
        assert FakeAuth.instances[-1].closed is True
        assert PHONE not in R.auth_instances

    async def test_a_code_on_its_way_says_how_long_to_wait(self):
        r = await _login()
        assert r.requires_code is True and r.reason == "code_sent"
        assert r.retry_after == 180

    async def test_asking_twice_warns_that_the_first_code_may_be_dead(self):
        first = await _login()
        assert "قبلی" not in first.message
        second = await _login()
        assert "قبلی" in second.message, second.message

    async def test_a_new_login_forgets_that_the_last_one_completed(self, monkeypatch):
        """«ورود همین حالا کامل شد» is for a check that waited behind the
        success — not for one that comes after a new login Divar refused."""
        await _open_login(verify={"success": True, "message": "ok",
                                  "cookies": [{"name": "sAccessToken", "value": "x"}]})
        assert (await _verify()).success is True

        refused = {"success": False, "requires_code": False, "reason": "divar_refused",
                   "message": "دیوار کد نفرستاد"}
        monkeypatch.setattr(R, "DivarAuth", lambda db=None: FakeAuth(db, login=refused))
        assert (await _login()).requires_code is False
        with pytest.raises(HTTPException) as e:
            await _verify()
        assert e.value.status_code == 400

    async def test_no_login_to_finish_is_said_in_persian(self):
        with pytest.raises(HTTPException) as e:
            await _verify()
        assert e.value.status_code == 400
        assert "ارسال کد" in e.value.detail, e.value.detail
