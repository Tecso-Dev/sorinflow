"""
Adding a Divar number from the panel failed 14 times out of 20 (issue #42).

What each failure looked like, and what was actually behind it:

* «کد ارسال شد» was reported the instant «بعدی» was clicked. Nothing read
  Divar's answer, so a number Divar refused to text was reported as texted,
  and the person waited for an SMS that was never coming.
* «Login button not clickable (Timeout 8000ms exceeded.)». Divar submits the
  code by itself on the sixth digit and has no button; the one the lookup
  found sits in one of the hidden, pre-rendered dialogs Divar keeps ahead of
  the real one. Eight seconds went on waiting for it to become clickable —
  long enough for Divar's own «wrong code» notice to come and go unseen.
* «No session cookie after 30s and no complaint from Divar», then «Login
  failed. No authentication tokens found». Divar's rejection was not in the
  phrase list, so a refused code read as thirty seconds of silence.
* «Target page, context or browser has been closed». The browser closed
  under the attempt, the poll went on reading an empty cookie jar from it for
  thirty seconds, and a jar that had already been read was then lost to a
  storage read on the dead page.

A fake Divar here — the dialog, the six code boxes, the auto-submit, the
cookie — stands in for the real one: Playwright's own Chromium does not start
on every machine this suite runs on, and the real Divar is not a test
fixture. Time is virtual: asyncio.sleep advances a clock, and the module's
_clock() reads it, so «it waited eight seconds» is a measurement, not a
guess. The numbers below are made up.
"""
import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_login_steps.db")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/9")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from app.scraper import auth as divar_auth  # noqa: E402

PHONE = "09120000042"
GOOD = "135790"
STALE = "246801"
CLOSED = "Target page, context or browser has been closed"


class TooLong(BaseException):
    """The attempt went on far past anything a person would wait for.
    BaseException, so the code under test cannot swallow it."""


class Clock:
    def __init__(self):
        self.t = 0.0


class PlaywrightTimeout(Exception):
    pass


class TargetClosed(Exception):
    pass


# ── a very small DOM ─────────────────────────────────────────────────────────

_SIMPLE = re.compile(r'^([a-z]+)?((?:\[[^\]]+\]|\.[\w-]+)*)$')
_ATTR = re.compile(r'\[([\w-]+)(?:([*^]?=)"([^"]*)")?\]|\.([\w-]+)')


def _matches(el, selector):
    for part in selector.split(","):
        m = _SIMPLE.match(part.strip())
        if not m:
            continue
        tag, rest = m.group(1), m.group(2)
        if tag and el.tag != tag:
            continue
        ok = True
        for name, op, want, cls in _ATTR.findall(rest):
            if cls:
                ok = cls in (el.attrs.get("class") or "").split()
            else:
                have = el.attrs.get(name)
                if op == "=":
                    ok = have == want
                elif op == "*=":
                    ok = have is not None and want in have
                elif op == "^=":
                    ok = have is not None and have.startswith(want)
                else:
                    ok = have is not None
            if not ok:
                break
        if ok:
            return True
    return False


class El:
    def __init__(self, page, tag, text="", *, attrs=None, visible=True, enabled=True,
                 children=(), on_click=None):
        self.page, self.tag, self.text = page, tag, text
        self.attrs = dict(attrs or {})
        self.visible, self.enabled = visible, enabled
        self.children = list(children)
        self.parent = None
        for c in self.children:
            c.parent = self
        self.on_click = on_click
        self.value = ""
        self.clicks = 0

    # Playwright refuses to touch an element of a closed page
    def _alive(self):
        if self.page.closed:
            raise TargetClosed(CLOSED)

    def shown(self):
        """Visible and still in the page — an element React unmounted is not
        visible to Playwright, whatever it was before."""
        el = self
        while el is not None:
            if not el.visible:
                return False
            if el.parent is None:
                return el in self.page.roots()
            if el not in el.parent.children:
                return False
            el = el.parent
        return True

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()

    def all_text(self):
        if not self.shown():
            return ""
        parts = [self.text] if self.text else []
        parts += [c.all_text() for c in self.children]
        return "\n".join(p for p in parts if p)

    async def is_visible(self):
        self._alive()
        self.page.tick()
        return self.shown()

    async def is_enabled(self):
        self._alive()
        return self.enabled

    async def is_editable(self):
        self._alive()
        return self.tag == "input" and self.enabled

    async def get_attribute(self, name):
        self._alive()
        return self.attrs.get(name)

    async def inner_text(self):
        self._alive()
        self.page.tick()
        return self.all_text()

    async def input_value(self):
        self._alive()
        return self.value

    async def click(self, timeout=30000, **kw):
        self._alive()
        self.page.tick()
        if not self.shown() or not self.enabled:
            # Playwright waits for the element to become actionable, then gives up
            self.page.clock.t += timeout / 1000
            self.page.waited_on.append(self)
            raise PlaywrightTimeout(f"Timeout {timeout}ms exceeded.")
        self.clicks += 1
        if self.tag == "input":
            self.page.focused = self
        if self.on_click:
            await self.on_click()

    async def fill(self, value):
        self._alive()
        self.value = value
        self.page.focused = self
        self.page.changed(self)

    async def type(self, text, delay=0):
        self._alive()
        for ch in text:
            self.page.key(ch, into=self)

    async def press(self, key):
        self._alive()

    async def query_selector_all(self, selector):
        self._alive()
        self.page.tick()
        return [e for c in self.children for e in c.walk() if _matches(e, selector)]

    async def query_selector(self, selector):
        found = await self.query_selector_all(selector)
        return found[0] if found else None


class Keyboard:
    def __init__(self, page):
        self.page = page

    async def press(self, key):
        self.page._alive()
        f = self.page.focused
        if f is not None and key in ("Delete", "Backspace"):
            f.value = ""

    async def type(self, text, delay=0):
        self.page._alive()
        for ch in text:
            self.page.key(ch, into=self.page.focused)


class Context:
    def __init__(self, page):
        self.page = page
        self.jar = []
        self.pages = [page]

    async def cookies(self):
        if self.page.closed:
            raise TargetClosed(CLOSED)
        self.page.tick()
        jar = list(self.jar)
        if jar and self.page.close_after_jar_read:
            self.page.closed = True
        return jar

    async def clear_cookies(self):
        self.jar = []


class FakeDivar:
    """Divar's login: «ورود» → phone box + «بعدی» → six code boxes that
    submit themselves on the sixth digit.

    `after_next` is what Divar does with «بعدی»: "code" (shows the code
    boxes), "refuse" (shows `refusal`, sends nothing), "nothing", "vanish"
    (the dialog goes away and only the page behind it is left).
    `answers` maps a submitted code to "accept" or "reject"; `reject_text` is
    what Divar shows for a rejection, for `reject_for` seconds (None: stays),
    and `clear_on_reject` empties the boxes the way a form reset would;
    `clear_on_submit` empties them the moment a code goes in, whatever the
    answer turns out to be. A rejection notice goes away when the boxes are
    edited, the usual form behaviour, unless `keep_error`. `success_alert`
    announces a good code in an alert before the cookie lands.
    """

    url = "https://divar.ir/my-divar/my-posts"

    def __init__(self, clock, *, after_next="code", refusal="", answers=None,
                 reject_text="کد تأیید اشتباه است", reject_for=None, clear_on_reject=False,
                 accept_after=1.0, hidden_submit=False, clear_on_submit=False,
                 keep_error=False, success_alert=False):
        self.clock = clock
        self.closed = False
        self.close_after_jar_read = False
        self.after_next, self.refusal = after_next, refusal
        self.answers = answers or {GOOD: "accept"}
        self.reject_text, self.reject_for = reject_text, reject_for
        self.clear_on_reject, self.accept_after = clear_on_reject, accept_after
        self.clear_on_submit = clear_on_submit
        self.keep_error, self.success_alert = keep_error, success_alert
        self.events = []          # (at, fn)
        self.submitted = []
        self.waited_on = []
        self.focused = None
        self.keyboard = Keyboard(self)
        self.context = Context(self)

        # Divar keeps pre-rendered dialogs ahead of the one on screen. Their
        # buttons exist and never become clickable.
        self.hidden = [
            El(self, "div", attrs={"class": "kt-new-modal", "role": "dialog"}, visible=False,
               children=[El(self, "p", "نصب اپلیکیشن دیوار"),
                         El(self, "button", "نصب",
                            attrs={"type": "submit"} if hidden_submit else {})])
            for _ in range(4)
        ]
        self.header = El(self, "a", "ورود", on_click=self._open_login)
        self.phone = El(self, "input", attrs={"type": "tel", "name": "mobile", "maxlength": "11",
                                              "placeholder": "شمارهٔ موبایل"})
        self.next_btn = El(self, "button", "بعدی", attrs={"type": "submit"}, on_click=self._next)
        self.message = El(self, "p", "")
        self.alert = El(self, "div", "", attrs={"role": "alert"})
        # the page behind the dialog: «my posts», with its relative times
        self.behind = El(self, "div", "آگهی‌های من\nبه‌روزرسانی ۵ دقیقه پیش")
        self.title = El(self, "p", "ورود به حساب کاربری")
        self.hint = El(self, "p", "شمارهٔ موبایل خود را وارد کنید")
        self.boxes = [El(self, "input", attrs={"type": "tel", "inputmode": "numeric",
                                               "maxlength": "1", "autocomplete": "one-time-code"})
                      for _ in range(6)]
        self.code_row = El(self, "div", children=self.boxes, visible=False)
        self.resend = El(self, "button", "ارسال مجدد کد", enabled=False, visible=False)
        self.dialog = El(self, "div", attrs={"class": "kt-new-modal", "role": "dialog"},
                         visible=False,
                         children=[El(self, "button", "", attrs={"aria-label": "بستن"}),
                                   self.title, self.hint, self.phone, self.next_btn,
                                   self.code_row, self.resend, self.message, self.alert])

    # what Divar does
    async def _open_login(self):
        self.dialog.visible = True

    async def _next(self):
        if self.after_next == "code":
            # React swaps the step: the phone box and «بعدی» are unmounted
            self.hint.text = f"کد تأیید به شمارهٔ {PHONE} پیامک شد"
            self.dialog.children = [c for c in self.dialog.children
                                    if c not in (self.phone, self.next_btn)]
            self.code_row.visible = True
            self.resend.visible = True
        elif self.after_next == "refuse":
            self.message.text = self.refusal
        elif self.after_next == "vanish":
            self.dialog.visible = False

    def changed(self, el):
        if el in self.boxes and not self.keep_error:
            self.message.text = ""
        if el in self.boxes and all(b.value for b in self.boxes):
            self._submit("".join(b.value for b in self.boxes))

    def key(self, ch, into):
        if into is None or self.closed:
            return
        if into in self.boxes:
            if into.value and into.attrs.get("maxlength") == "1":
                return     # a full one-digit box takes nothing more
            into.value = ch
            i = self.boxes.index(into)
            if i + 1 < len(self.boxes):
                self.focused = self.boxes[i + 1]
            self.changed(into)
        else:
            into.value += ch

    def _submit(self, code):
        self.submitted.append(code)
        if self.clear_on_submit:
            for b in self.boxes:
                b.value = ""
        verdict = self.answers.get(code, "reject")
        if verdict == "accept":
            if self.success_alert:
                self.alert.text = "ورود با موفقیت انجام شد"
            self.events.append((self.clock.t + self.accept_after, self._log_in))
        else:
            self.message.text = self.reject_text
            if self.clear_on_reject:
                for b in self.boxes:
                    b.value = ""
                self.focused = self.boxes[0]
            if self.reject_for is not None:
                self.events.append((self.clock.t + self.reject_for, self._hide_message))

    def _log_in(self):
        self.context.jar = [{"name": "sAccessToken", "value": "a.b.c", "domain": ".divar.ir"},
                            {"name": "sRefreshToken", "value": "r", "domain": ".divar.ir"}]
        self.dialog.visible = False

    def _hide_message(self):
        self.message.text = ""

    def tick(self):
        due = [e for e in self.events if e[0] <= self.clock.t]
        self.events = [e for e in self.events if e[0] > self.clock.t]
        for _, fn in sorted(due, key=lambda e: e[0]):
            fn()

    # the Page surface the login code uses
    def _alive(self):
        if self.closed:
            raise TargetClosed(CLOSED)

    def is_closed(self):
        return self.closed

    def roots(self):
        return [*self.hidden, self.header, self.behind, self.dialog]

    async def goto(self, url, **kw):
        self._alive()

    async def content(self):
        self._alive()
        return "<html></html>"

    async def title(self):
        self._alive()
        return "دیوار"

    async def screenshot(self, **kw):
        self._alive()

    async def evaluate(self, script, *a):
        self._alive()
        return {} if "Storage" in script else []

    async def wait_for_selector(self, selector, timeout=30000, **kw):
        self._alive()
        self.tick()
        for root in self.roots():
            for el in root.walk():
                if _matches(el, selector) and el.shown():
                    return el
        self.clock.t += timeout / 1000
        raise PlaywrightTimeout(f"Timeout {timeout}ms exceeded.")

    async def query_selector_all(self, selector):
        self._alive()
        self.tick()
        return [el for root in self.roots() for el in root.walk() if _matches(el, selector)]

    async def query_selector(self, selector):
        found = await self.query_selector_all(selector)
        return found[0] if found else None

    async def inner_text(self, selector="body"):
        self._alive()
        self.tick()
        return "\n".join(t for t in (r.all_text() for r in self.roots()) if t)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *a, **k):
        c.t += float(seconds)
        if c.t > 300:
            raise TooLong(f"still going after {c.t:.0f} virtual seconds")
        await real_sleep(0)

    monkeypatch.setattr(divar_auth.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(divar_auth, "_clock", lambda: c.t, raising=False)
    # nothing here may reach Redis or the disk's debug folder for real
    from app.scraper import otp_store

    async def _no_click(*a, **k):
        return None
    monkeypatch.setattr(otp_store, "note_click", _no_click)
    return c


def driver(page):
    a = divar_auth.DivarAuth.__new__(divar_auth.DivarAuth)
    a.db_session = None
    a.page, a.context, a.browser = page, page.context, None

    class _Stealth:
        typing_delay = 0
    a.stealth_config = _Stealth()
    a.cookies_dir = Path(tempfile.mkdtemp(prefix="login-steps-"))
    return a


async def at_code_step(page):
    """Get the fake Divar to the code boxes the way login_with_phone does."""
    await page._open_login()
    await page._next()


# ── «بعدی»: what did Divar actually say? ─────────────────────────────────────

class TestAfterNext:

    async def test_the_code_screen_is_what_says_the_code_was_sent(self, clock):
        page = FakeDivar(clock, after_next="code")
        r = await driver(page).login_with_phone(PHONE)
        assert r["requires_code"] is True
        assert r.get("reason") == "code_sent", r
        # the person is told how long Divar can take, and not to ask again
        assert "۳ دقیقه" in r["message"] and "دوباره" in r["message"], r["message"]

    async def test_a_refusal_is_reported_as_one_not_as_a_code_on_its_way(self, clock):
        refusal = "تعداد درخواست‌های شما بیش از حد مجاز است. لطفاً چند دقیقهٔ دیگر تلاش کنید."
        page = FakeDivar(clock, after_next="refuse", refusal=refusal)
        r = await driver(page).login_with_phone(PHONE)
        assert r["requires_code"] is False, "Divar sent nothing — there is no code to wait for"
        assert r.get("reason") == "divar_refused", r
        # Divar's own words, so the person knows what happened
        assert "بیش از حد مجاز" in r["message"], r["message"]
        assert "ارسال شد" not in r["message"]

    async def test_no_answer_at_all_is_not_called_a_sent_code(self, clock):
        page = FakeDivar(clock, after_next="nothing")
        r = await driver(page).login_with_phone(PHONE)
        assert r.get("reason") == "code_unconfirmed", r
        assert "ارسال شد" not in r["message"], r["message"]
        assert clock.t < 40, f"waited {clock.t:.0f}s for an answer"

    async def test_the_page_behind_a_closed_dialog_is_not_divar_refusing(self, clock):
        """Lines from the page behind the dialog — «۵ دقیقه پیش» — are not
        Divar's answer to «بعدی»; reading them as one closed the browser of a
        login whose code was on its way."""
        page = FakeDivar(clock, after_next="vanish")
        r = await driver(page).login_with_phone(PHONE)
        assert r.get("reason") != "divar_refused", r
        assert r["requires_code"] is True, r

    async def test_a_hidden_dialogs_buttons_are_never_waited_on(self, clock):
        page = FakeDivar(clock, after_next="code", hidden_submit=True)
        r = await driver(page).login_with_phone(PHONE)
        assert r.get("reason") == "code_sent", r
        assert page.waited_on == [], "clicked a button that is not on screen"


# ── the code: Divar submits it itself ────────────────────────────────────────

class TestTheCode:

    async def test_no_time_is_spent_on_a_button_that_is_not_there(self, clock):
        """The log line from production, reproduced: a submit button that is
        only in a hidden dialog, and Divar submitting on the sixth digit."""
        page = FakeDivar(clock, hidden_submit=True)
        await at_code_step(page)
        start = clock.t
        r = await driver(page).submit_otp_code(GOOD, PHONE)
        assert r["success"] is True, r
        assert page.waited_on == [], "waited for a hidden dialog's button"
        assert clock.t - start < 8, f"took {clock.t - start:.1f}s to see a login that took one"

    async def test_divars_rejection_is_recognised_in_words_it_was_not_listed_under(self, clock):
        page = FakeDivar(clock, answers={GOOD: "accept"}, reject_text="کد تأیید اشتباه است")
        await at_code_step(page)
        start = clock.t
        r = await driver(page).submit_otp_code(STALE, PHONE)
        assert r["success"] is False
        assert r.get("reason") == "otp_rejected", r
        assert "کد تأیید اشتباه است" in r["message"], r["message"]
        assert clock.t - start < 10, f"took {clock.t - start:.0f}s to notice Divar said no"

    async def test_a_rejection_shown_only_briefly_is_still_caught(self, clock):
        """Divar's notice can be a toast. It used to come and go during the
        eight seconds spent on a button that was not there."""
        page = FakeDivar(clock, hidden_submit=True, reject_text="کد وارد شده صحیح نیست",
                         reject_for=3.0)
        await at_code_step(page)
        r = await driver(page).submit_otp_code(STALE, PHONE)
        assert r.get("reason") == "otp_rejected", r
        assert "صحیح نیست" in r["message"], r["message"]

    async def test_boxes_divar_emptied_are_a_rejection_too(self, clock):
        """No words at all — the form simply reset itself."""
        page = FakeDivar(clock, reject_text="", clear_on_reject=True)
        await at_code_step(page)
        start = clock.t
        r = await driver(page).submit_otp_code(STALE, PHONE)
        assert r.get("reason") == "otp_rejected", r
        assert clock.t - start < 15, f"took {clock.t - start:.0f}s"

    async def test_the_same_refusal_twice_is_still_a_refusal(self, clock):
        """The watcher tries the next code two seconds after a refusal, so
        Divar's identical complaint about it must not be taken for the old
        one and waited out for thirty seconds."""
        page = FakeDivar(clock, answers={GOOD: "accept"})
        await at_code_step(page)
        a = driver(page)
        assert (await a.submit_otp_code(STALE, PHONE)).get("reason") == "otp_rejected"
        start = clock.t
        r = await a.submit_otp_code("999999", PHONE)
        assert r.get("reason") == "otp_rejected", r
        assert clock.t - start < 10, f"took {clock.t - start:.0f}s"

    async def test_a_complaint_left_on_screen_is_not_the_answer_to_the_next_code(self, clock):
        page = FakeDivar(clock, answers={GOOD: "accept"}, keep_error=True, accept_after=2.0)
        await at_code_step(page)
        a = driver(page)
        assert (await a.submit_otp_code(STALE, PHONE)).get("reason") == "otp_rejected"
        r = await a.submit_otp_code(GOOD, PHONE)
        assert r["success"] is True, r

    async def test_a_complaint_that_never_leaves_is_still_called_a_refusal(self, clock):
        """Same words, never off screen: indistinguishable from the old one
        until the wait runs out — and then, with no session, it is a refusal,
        not «Divar said nothing»."""
        page = FakeDivar(clock, keep_error=True)
        await at_code_step(page)
        a = driver(page)
        assert (await a.submit_otp_code(STALE, PHONE)).get("reason") == "otp_rejected"
        r = await a.submit_otp_code("999999", PHONE)
        assert r.get("reason") == "otp_rejected", r
        assert "کد تأیید اشتباه است" in r["message"]

    async def test_an_alert_that_is_not_a_complaint_is_not_a_refusal(self, clock):
        page = FakeDivar(clock, success_alert=True, accept_after=1.5)
        await at_code_step(page)
        r = await driver(page).submit_otp_code(GOOD, PHONE)
        assert r["success"] is True, r

    async def test_a_form_that_clears_itself_while_checking_is_not_a_refusal(self, clock):
        """Emptied boxes count only once they have stayed empty longer than
        Divar takes to answer: a good code on a slow afternoon still logs in."""
        page = FakeDivar(clock, clear_on_submit=True, accept_after=3.5)
        await at_code_step(page)
        r = await driver(page).submit_otp_code(GOOD, PHONE)
        assert r["success"] is True, r

    async def test_the_rejection_message_says_what_to_do(self, clock):
        page = FakeDivar(clock)
        await at_code_step(page)
        r = await driver(page).submit_otp_code(STALE, PHONE)
        # the stale-code story from the issue, in the panel's words
        assert "ارسال کد" in r["message"] and "نزنید" in r["message"], r["message"]

    async def test_the_next_code_goes_into_clean_boxes(self, clock):
        """After a rejection the old digits can still be in the boxes; a
        one-digit box that is full takes nothing more, so the second code
        used to reach Divar as its first digit plus the stale five."""
        page = FakeDivar(clock, answers={GOOD: "accept"}, reject_text="کد تأیید اشتباه است")
        await at_code_step(page)
        a = driver(page)
        first = await a.submit_otp_code(STALE, PHONE)
        assert first["success"] is False
        second = await a.submit_otp_code(GOOD, PHONE)
        assert page.submitted[-1] == GOOD, page.submitted
        assert second["success"] is True, second

    async def test_silence_ends_with_what_divar_is_showing(self, clock):
        page = FakeDivar(clock, answers={GOOD: "accept"}, accept_after=999)
        await at_code_step(page)
        r = await driver(page).submit_otp_code(GOOD, PHONE)
        assert r["success"] is False
        assert r.get("reason") == "no_answer", r
        assert "No authentication tokens" not in r["message"]
        assert "کد تأیید به شمارهٔ" in r["message"], "the panel should quote what Divar shows"


# ── the browser goes away ────────────────────────────────────────────────────

class TestTheBrowserCloses:

    async def test_a_browser_closed_mid_wait_is_named_and_not_polled(self, clock):
        page = FakeDivar(clock, answers={GOOD: "accept"}, accept_after=20)
        await at_code_step(page)

        def _close():
            page.closed = True
        page.events.append((clock.t + 4, _close))
        start = clock.t
        r = await driver(page).submit_otp_code(GOOD, PHONE)
        assert r["success"] is False
        assert r.get("reason") == "browser_closed", r
        assert CLOSED not in r["message"], "the panel should say it in words, not Playwright's"
        assert "ارسال کد" in r["message"], r["message"]
        assert clock.t - start < 12, f"polled a closed browser for {clock.t - start:.0f}s"

    async def test_a_session_already_read_is_not_lost_to_a_close_after_it(self, clock, monkeypatch, tmp_path):
        """The cookie jar is the outcome. Once it has been read, the browser
        closing does not undo the login — the storage reads after it are
        diagnostics, and they used to turn a success into «Target page,
        context or browser has been closed»."""
        page = FakeDivar(clock)
        await at_code_step(page)
        page.close_after_jar_read = True
        a = driver(page)
        saved = {}

        async def _save(phone, cookies):
            saved[phone] = cookies
            return True
        monkeypatch.setattr(a, "save_cookies_to_file", _save)
        r = await a.submit_otp_code(GOOD, PHONE)
        assert r["success"] is True, r
        assert saved.get(PHONE), "the session that was read was not kept"


# ── the words ────────────────────────────────────────────────────────────────

class TestReadingDivar:

    @pytest.mark.parametrize("text", [
        "کد تأیید اشتباه است",
        "کد وارد شده صحیح نیست",
        "كد وارد شده صحيح نيست",            # Arabic yeh and kaf
        "کد\u200cتایید نامعتبر است",   # zero-width non-joiner
        "کد منقضی شده است، دوباره درخواست دهید",
        "این کد باطل شده است",
    ])
    def test_a_rejection_in_any_of_its_spellings(self, text):
        assert divar_auth.otp_complaint(text), text

    @pytest.mark.parametrize("text", [
        "کد تأیید به شمارهٔ ۰۹۱۲ پیامک شد",
        "ارسال مجدد کد تا ۰۱:۵۹",
        "کد ۶ رقمی را وارد کنید",
        "شمارهٔ موبایل خود را وارد کنید",
    ])
    def test_the_ordinary_code_screen_is_not_a_rejection(self, text):
        assert not divar_auth.otp_complaint(text), text
