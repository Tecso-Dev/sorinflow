"""
Divar rebuilds its code box while the scraper is using it (issue #39).

«Element is not attached to the DOM» came back after the first fix — 29 times
in the scraper log, 11 of them after it shipped — and on 1405/07/07 it cost a
number outright: a code the forwarder delivered on time was never typed, the
listing was saved without its phone, and the run moved on.

Playwright raises that when an action is sent to an element handle whose node
Divar has already replaced. Reading such a handle still works; acting on it
does not. The fakes below behave the same way, and Divar's dialog here
replaces its box when it is focused, when a resend is pressed, and while it
counts down — and the new box can take a moment to mount.

The sibling bug from the same day is here too: a city picker (a checkbox in
`.kt-new-modal`, «انتخاب شهر …») was taken for the code box and the run parked
for a code that was never coming.
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_rebuilt39.db")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from _fake_redis import fake_server, redis_factory  # noqa: E402

from app.scraper import contact_extractor as ce  # noqa: E402
from app.scraper import otp_store  # noqa: E402
from app.scraper.contact_extractor import ContactExtractor  # noqa: E402
from app.services import job_log  # noqa: E402

PHONE = "09120000039"
CODE = "482915"
JOB = str(uuid.UUID(int=39))
KEY = f"{JOB}:gaXYZ39"

DETACHED = "Element is not attached to the DOM"
CODE_PROMPT = "کد تایید\nکد ۶ رقمی ارسال‌شده به شمارهٔ ۰۹۱۲۰۰۰۰۰۳۹ را وارد کنید"
CODE_BOX = {"name": "otp", "type": "tel", "inputmode": "numeric", "maxlength": "6"}
PHONE_PROMPT = "ورود به دیوار\nشماره موبایل خود را وارد کنید"
PHONE_BOX = {"type": "tel", "maxlength": "11"}
CITY_PICKER = ("انتخاب شهر\nقبل از انتخاب دسته‌بندی، لازم است حداقل یک شهر را "
               "انتخاب کنید\nتهران\nکرج")


class Clock:
    """Time as the extractor experiences it: every asyncio.sleep moves it."""

    def __init__(self):
        self.t = 0.0


class Node:
    """What a Playwright ElementHandle allows once its node has been replaced:
    reading still answers, acting raises."""

    def __init__(self):
        self.attached = True
        self.stale_actions = 0

    def _live(self):
        if not self.attached:
            self.stale_actions += 1
            raise RuntimeError(DETACHED)

    async def is_visible(self):
        return self.attached


class Field(Node):
    def __init__(self, attrs, mount_at=0.0):
        super().__init__()
        self.attrs = dict(attrs)
        self.mount_at = mount_at
        self.typed = ""
        self.on_click = None        # Divar re-rendering the dialog on focus
        self.on_keystroke = None

    async def get_attribute(self, name):
        return self.attrs.get(name)

    async def click(self, **kw):
        self._live()
        if self.on_click:
            hook, self.on_click = self.on_click, None
            hook()

    async def fill(self, value):
        self._live()
        self.typed = value

    async def type(self, ch, delay=None):
        self._live()
        self.typed += ch
        if self.on_keystroke:
            self.on_keystroke(self)

    async def press(self, key):
        self._live()


class Button(Node):
    def __init__(self, text, on_click=None, enabled=True):
        super().__init__()
        self.text, self.on_click, self.enabled = text, on_click, enabled
        self.clicks = 0
        self.on_enabled_check = None

    async def inner_text(self):
        return self.text

    async def is_enabled(self):
        if self.on_enabled_check:
            hook, self.on_enabled_check = self.on_enabled_check, None
            hook()
        return self.enabled

    async def click(self, **kw):
        self._live()
        self.clicks += 1
        if self.on_click:
            self.on_click()


class Dialog(Node):
    def __init__(self, text):
        super().__init__()
        self.text = text

    async def inner_text(self):
        return self.text


class CodeDialogPage:
    """Divar's code dialog, as the scraper meets it after «اطلاعات تماس».

    `rebuild()` is a re-render: the box and the resend control are replaced,
    every handle to the old ones goes stale, and the new box mounts `gap`
    seconds later.
    """

    def __init__(self, clock, *, text=CODE_PROMPT, attrs=CODE_BOX,
                 resend_enabled=False, gap=0.0):
        self.clock = clock
        self.dialog = Dialog(text)
        self.attrs = attrs
        self.gap = gap
        self.resend_enabled = resend_enabled
        self.boxes, self.resends = [], []
        self.submitted = []
        self.ok = Button("تأیید", on_click=self._submit)
        self.rebuild(gap=0.0)

    # ── what Divar does ──
    def rebuild(self, gap=None):
        for b in self.boxes:
            b.attached = False
        for r in self.resends:
            r.attached = False
        wait = self.gap if gap is None else gap
        self.boxes.append(Field(self.attrs, mount_at=self.clock.t + wait))
        label = "ارسال مجدد کد" if self.resend_enabled else "ارسال مجدد (۰۱:۵۹)"
        self.resends.append(Button(label, on_click=self._resend,
                                   enabled=self.resend_enabled))

    def _resend(self):
        self.rebuild()

    refusal = "کد وارد شده اشتباه است"

    def _submit(self):
        self.submitted.append(self.box.typed)
        if self.box.typed == CODE:
            self.dialog.attached = False      # accepted: the dialog goes away
            for b in self.boxes:
                b.attached = False
        elif self.refusal:
            self.dialog.text += "\n" + self.refusal

    @property
    def box(self):
        return self.boxes[-1]

    @property
    def resend(self):
        return self.resends[-1]

    def _box_on_screen(self):
        b = self.box
        return b if (b.attached and self.clock.t >= b.mount_at) else None

    # ── what the scraper can ask ──
    async def query_selector_all(self, sel):
        if sel in ContactExtractor._MODAL_SELECTORS:
            return [self.dialog] if self.dialog.attached else []
        if sel in ContactExtractor._MODAL_INPUT_SELECTORS:
            b = self._box_on_screen()
            return [b] if b else []
        if sel.startswith("button"):
            return [self.resend, self.ok] if self.dialog.attached else []
        if sel == ".kt-new-modal button.kt-button--primary":
            return [self.ok] if self.dialog.attached else []
        return []

    async def query_selector(self, sel):
        found = await self.query_selector_all(sel)
        return found[0] if found else None


@pytest.fixture
def clock(monkeypatch):
    c = Clock()

    async def sleep(s):
        c.t += float(s)
    monkeypatch.setattr(ce.asyncio, "sleep", sleep)
    return c


@pytest.fixture
def run_log(monkeypatch):
    lines = []

    async def record(job_id, stage, message, *, level="info", **details):
        lines.append({"job": str(job_id), "stage": stage, "message": message,
                      "level": level, **details})
        return True
    monkeypatch.setattr(job_log, "record", record)
    return lines


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(otp_store, "get_redis", redis_factory(fake_server()))

    # A slice of the wait that never blocks: a code that is there is taken,
    # one that is not counts as the slice going by. A broken handler then
    # fails here instead of parking the suite on a blocking pop.
    async def wait_code(key, timeout):
        r = await otp_store.get_redis()
        return (await r.lpop(otp_store._signal_key(key))) is not None
    monkeypatch.setattr(otp_store, "wait_code", wait_code)
    monkeypatch.setattr(ce.settings, "otp_wait_for_human", False)
    monkeypatch.setattr(ce.settings, "otp_wait_timeout", 60)
    monkeypatch.setattr(ce.settings, "otp_resend_after_seconds", 0)
    monkeypatch.setattr(ce.settings, "otp_notify_after_seconds", 9999)


def extractor(page, calls=None):
    calls = [] if calls is None else calls

    def challenge():
        calls.append("challenge")

    async def verified():
        calls.append("verified")
    return ContactExtractor(page, images_dir=None, otp_key=KEY, account_phone=PHONE,
                            on_challenge=challenge, on_verified=verified)


def stale_touches(page):
    return sum(b.stale_actions for b in page.boxes)


class TestTheCodeGoesIntoTheBoxDivarIsShowingNow:

    async def test_a_box_rebuilt_the_moment_it_is_focused(self, clock, run_log):
        """The handle found right before typing goes stale between the click
        and the fill — the window the first fix left open."""
        page = CodeDialogPage(clock)
        first = page.box
        first.on_click = lambda: page.rebuild(gap=0.0)
        assert await otp_store.park_early_code(PHONE, CODE)

        e = extractor(page)
        await e._handle_sms_otp_if_present()

        assert page.submitted == [CODE], "the code never reached Divar"
        assert page.box is not first and first.typed == ""
        assert stale_touches(page) <= 1, "the stale box was retried instead of found again"
        assert e.otp_outcome == "typed"

    async def test_a_box_still_mounting_when_the_code_arrives(self, clock, run_log):
        """A resend replaces the box and Divar takes a moment to put the new
        one up. The handler used to reach for the box it found before the
        resend — gone — and the code was thrown away."""
        page = CodeDialogPage(clock, resend_enabled=True, gap=2.0)
        first = page.box
        assert await otp_store.park_early_code(PHONE, CODE)

        e = extractor(page)
        await e._handle_sms_otp_if_present()

        assert len(page.boxes) == 2, "the resend before the wait should have rebuilt it"
        assert page.submitted == [CODE]
        assert page.box.typed == CODE and first.typed == ""
        assert stale_touches(page) == 0, "a box from before the resend was acted on"
        assert e.otp_outcome == "typed"

    async def test_rebuilt_after_every_resend(self, clock, run_log, monkeypatch):
        """Two automatic resends and one from the panel, each rebuilding the
        box with a moment's gap; the code arrives right after the last one.
        It goes into the newest box and nothing older is typed into."""
        monkeypatch.setattr(ce.settings, "otp_resend_after_seconds", 2)
        page = CodeDialogPage(clock, resend_enabled=True, gap=2.0)
        waits = []

        async def wait_code(key, timeout):
            waits.append(key)
            if len(waits) == 2:
                assert (await otp_store.ask_resend(key))["ok"]   # «ارسال دوباره» in the panel
            if len(waits) < 3:
                return False
            assert await otp_store.submit(key, CODE)
            return True
        monkeypatch.setattr(otp_store, "wait_code", wait_code)

        e = extractor(page)
        await e._handle_sms_otp_if_present()

        # one before the wait, two automatic, one from the panel
        assert sum(r.clicks for r in page.resends) == 4
        assert len(page.boxes) == 5
        assert page.box.typed == CODE
        assert [b.typed for b in page.boxes[:-1]] == [""] * 4
        assert page.submitted == [CODE]
        assert stale_touches(page) == 0, "a box from before a resend was acted on"
        assert e.otp_outcome == "typed"

    async def test_a_box_that_never_comes_back_is_reported_as_a_lost_number(
            self, clock, run_log):
        """The dialog closed before the code could go in. Nothing to type
        into — and the run log has to say so, not «کد وارد شد»."""
        page = CodeDialogPage(clock)
        first = page.box
        first.on_click = lambda: setattr(page.dialog, "attached", False) or \
            setattr(first, "attached", False)
        assert await otp_store.park_early_code(PHONE, CODE)
        calls = []

        e = extractor(page, calls)
        await e._handle_sms_otp_if_present()

        assert e.otp_outcome == "lost"
        lost = [x for x in run_log if x.get("otp") == "lost"]
        assert lost and "از دست رفت" in lost[0]["message"]
        assert lost[0]["job"] == JOB

        # The challenge was reported once, as before — and a code that came
        # in time is not an unanswered prompt: no strike, no suppression.
        assert calls == ["challenge"]
        assert await otp_store.strikes(JOB) == 0
        assert await otp_store.is_cancelled(KEY) is False

    async def test_a_typed_code_is_written_to_the_run_log(self, clock, run_log):
        page = CodeDialogPage(clock)
        page.box.on_click = lambda: page.rebuild(gap=0.0)
        assert await otp_store.park_early_code(PHONE, CODE)
        calls = []

        e = extractor(page, calls)
        await e._handle_sms_otp_if_present()

        typed = [x for x in run_log if x.get("otp") == "typed"]
        assert typed and "تایپ شد" in typed[0]["message"]
        assert typed[0]["stage"] == job_log.CHALLENGE
        assert calls == ["challenge", "verified"]


class TestARejectedCodeIsNamed:
    """Seven listings of 1405/07/06 lost their number to a code Divar
    refused, and the log said only «No phone element found» (#44)."""

    async def test_divar_saying_no_is_a_rejection(self, clock, run_log):
        page = CodeDialogPage(clock)
        assert await otp_store.park_early_code(PHONE, "111111")
        e = extractor(page)
        await e._handle_sms_otp_if_present()
        assert page.submitted == ["111111"]
        assert e.otp_outcome == "rejected"
        said = [x for x in run_log if x.get("otp") == "rejected"]
        assert said and "اشتباه" in said[0]["message"]

    async def test_words_that_were_there_before_the_submit_are_not_a_refusal(
            self, clock, run_log):
        """«کد تا ۲ دقیقه منقضی می‌شود» sits on the prompt from the start."""
        page = CodeDialogPage(clock, text=CODE_PROMPT + "\nکد پس از ۲ دقیقه منقضی می‌شود")
        page.refusal = ""
        assert await otp_store.park_early_code(PHONE, "111111")
        e = extractor(page)
        await e._handle_sms_otp_if_present()
        assert e.otp_outcome == "typed"

    async def test_an_accepted_code_is_not_a_rejection(self, clock, run_log):
        page = CodeDialogPage(clock)
        assert await otp_store.park_early_code(PHONE, CODE)
        e = extractor(page)
        await e._handle_sms_otp_if_present()
        assert e.otp_outcome == "typed"
        assert not [x for x in run_log if x.get("otp") == "rejected"]


class TestThePhoneStepSurvivesARebuild:

    async def test_the_number_goes_into_the_box_divar_put_up_mid_typing(self, clock):
        class Page:
            def __init__(self):
                self.step = "phone"
                self.dialog = Dialog(PHONE_PROMPT)
                self.phones = [Field(PHONE_BOX)]
                self.code = Field({"name": "code", "maxlength": "6"})
                self.next = Button("بعدی", on_click=self._next)
                self.phones[0].on_keystroke = self._rerender_after_three

            def _rerender_after_three(self, box):
                if len(box.typed) == 3:
                    box.attached = False
                    self.phones.append(Field(PHONE_BOX))

            def _next(self):
                if self.phones[-1].typed == PHONE:
                    self.step = "code"
                    self.dialog.text = CODE_PROMPT

            async def query_selector_all(self, sel):
                if sel in ContactExtractor._MODAL_SELECTORS:
                    return [self.dialog]
                if sel in ContactExtractor._MODAL_INPUT_SELECTORS:
                    return [self.phones[-1] if self.step == "phone" else self.code]
                if sel.startswith("button"):
                    return [self.next]
                return []

            async def query_selector(self, sel):
                return None

        page = Page()
        e = ContactExtractor(page, images_dir=None, otp_key=KEY, account_phone=PHONE)
        got = await e._submit_phone_step(page.phones[0])

        assert page.phones[-1].typed == PHONE
        assert page.next.clicks == 1
        assert got is page.code


class TestTheResendControlIsFoundAgain:

    async def test_a_countdown_tick_between_the_lookup_and_the_click(self, clock):
        """Divar re-renders «ارسال مجدد» while it counts; the button in hand
        can be replaced before it is pressed. That resend used to be dropped
        with «No OTP resend control on the page»."""
        page = CodeDialogPage(clock, resend_enabled=True)
        before = page.resend
        before.on_enabled_check = lambda: page.rebuild()

        e = ContactExtractor(page, images_dir=None, otp_key=KEY, account_phone=PHONE)
        assert await e._request_otp_resend() is True
        assert before.clicks == 0
        assert page.resends[1].clicks == 1


class CityPickerPage:
    """«انتخاب شهر» over the listing: a checkbox in `.kt-new-modal`."""

    def __init__(self):
        self.dialog = Dialog(CITY_PICKER)
        self.checkbox = Field({"type": "checkbox", "name": "city"})
        self.ok = Button("تأیید")
        self.cancel = Button("انصراف")
        self.escape = 0
        page = self

        class Keyboard:
            async def press(self, key):
                if key == "Escape":
                    page.escape += 1
        self.keyboard = Keyboard()

        async def q(sel):
            if sel == "input":
                return self.checkbox
            return None

        async def qa(sel):
            if sel == "input":
                return [self.checkbox]
            if sel.startswith("button"):
                return [self.ok, self.cancel]
            return []
        self.dialog.query_selector = q
        self.dialog.query_selector_all = qa

    async def query_selector_all(self, sel):
        if sel in ContactExtractor._MODAL_SELECTORS:
            return [self.dialog]
        if sel == ".kt-new-modal input":
            return [self.checkbox]
        return []

    async def query_selector(self, sel):
        return None


class TestOnlyACodeBoxIsTheCodeBox:

    async def test_a_city_pickers_checkbox_is_not_the_code_box(self, clock):
        e = ContactExtractor(CityPickerPage(), images_dir=None, otp_key=KEY,
                             account_phone=PHONE)
        assert await e._find_modal_input() is None

    async def test_the_run_does_not_park_on_a_city_picker(self, clock):
        calls = []
        e = extractor(CityPickerPage(), calls)
        await e._handle_sms_otp_if_present()
        assert calls == [], "a city picker is not Divar asking for a code"
        assert await otp_store.get_pending() == []

    async def test_the_city_picker_is_closed_not_confirmed(self, clock):
        page = CityPickerPage()
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._acknowledge_notice() is True
        assert page.ok.clicks == 0, "confirming a city picker picks a city"
        assert page.cancel.clicks == 1

    async def test_a_numeric_field_in_a_dialog_about_something_else(self, clock):
        """A box can look like a code box and still be a price filter."""
        class Page(CityPickerPage):
            def __init__(self):
                super().__init__()
                self.dialog.text = "محدودهٔ قیمت\nحداقل قیمت را وارد کنید"
                self.checkbox = Field({"inputmode": "numeric", "type": "text"})

            async def query_selector_all(self, sel):
                if sel in ContactExtractor._MODAL_SELECTORS:
                    return [self.dialog]
                if sel in ContactExtractor._MODAL_INPUT_SELECTORS:
                    return [self.checkbox]
                return []
        e = ContactExtractor(Page(), images_dir=None, account_phone=PHONE)
        assert await e._find_modal_input() is None

    async def test_a_box_named_for_a_code_needs_only_the_word_کد(self, clock):
        """Divar's exact sentence is not known; a prompt missed costs the
        number. A one-time-code box beside «کد» is the code box."""
        page = CodeDialogPage(clock, text="کد دریافتی را اینجا بنویسید",
                              attrs={"autocomplete": "one-time-code", "maxlength": "5"})
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._find_modal_input() is page.box

    async def test_a_dialog_with_a_field_and_no_words_is_left_alone(self, clock):
        page = CityPickerPage()
        page.dialog.text = ""
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._acknowledge_notice() is False
        assert page.ok.clicks == page.cancel.clicks == page.escape == 0

    async def test_a_dialog_showing_the_number_is_never_closed(self, clock):
        """The contact dialog itself can carry a field; closing it would hide
        the number _scan_for_phone is about to read."""
        page = CityPickerPage()
        page.dialog.text = "اطلاعات تماس\n۰۹۱۲۰۰۰۰۰۹۹\nیادداشت شما"
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._acknowledge_notice() is False
        assert page.ok.clicks == page.cancel.clicks == page.escape == 0

    async def test_a_city_list_costs_one_read_per_checkbox(self, clock):
        """A city picker is a column of checkboxes; describing each in full
        would be seven round trips a city, three times a listing."""
        class Counting(Field):
            reads = 0

            async def get_attribute(self, name):
                Counting.reads += 1
                return await super().get_attribute(name)

        page = CityPickerPage()
        boxes = [Counting({"type": "checkbox", "name": f"city{i}"}) for i in range(30)]

        async def qa(sel):
            if sel in ContactExtractor._MODAL_SELECTORS:
                return [page.dialog]
            return boxes if sel == ".kt-new-modal input" else []
        page.query_selector_all = qa
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._find_modal_input() is None
        assert Counting.reads == len(boxes)

    async def test_the_phone_step_worded_with_ezafe(self, clock):
        """«شمارهٔ تلفن همراه» is «شماره تلفن همراه» with an ezafe."""
        page = CodeDialogPage(clock, text="لطفاً شمارهٔ تلفن همراه خود را بنویسید",
                              attrs={"type": "tel", "maxlength": "11"})
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._find_modal_input() is page.box
        assert await e._challenge_step(page.box) == "phone"

    async def test_the_real_code_box_still_counts(self, clock):
        page = CodeDialogPage(clock)
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._find_modal_input() is page.box

    async def test_the_phone_step_still_counts(self, clock):
        page = CodeDialogPage(clock, text=PHONE_PROMPT, attrs=PHONE_BOX)
        e = ContactExtractor(page, images_dir=None, account_phone=PHONE)
        assert await e._find_modal_input() is page.box
