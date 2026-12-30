"""
«وقتی با یک شماره در حال اسکرپ به مشکل خورد، بتوان شماره را در حین اسکرپ
عوض کرد و ادامه را با شمارهٔ جدید ادامه داد.»  (issue #45)

The run is parked on Divar's code prompt for a number whose phone is in
nobody's hand, and the person watching asks for another number from the
panel. Until now the only check on that path read the handler's source for
the name of the function it calls. This drives the real wait loop against a
fake Divar dialog and a fake Redis and asks what the person at the panel
would: did the run stop waiting at once, did the prompt leave the screen,
was nothing typed, and will the next number's code still be asked for?
"""
import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_switch45.db")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from _fake_redis import fake_server, redis_factory  # noqa: E402

from app.scraper import contact_extractor as ce  # noqa: E402
from app.scraper import otp_store  # noqa: E402
from app.scraper.contact_extractor import ContactExtractor  # noqa: E402

JOB = "job45"
KEY = f"{JOB}:gaXYZ"
PHONE = "09120000045"      # the number the run is on; its phone is in nobody's hand
OTHER = "09120000046"      # the owner's other number

CODE_PROMPT = "کد تایید به شمارهٔ ۰۹۱۲۰۰۰۰۰۴۵ پیامک شد"
CODE_BOX = {"name": "otp", "type": "tel", "maxlength": "6"}
PHONE_PROMPT = "شماره موبایل خود را وارد کنید"
PHONE_BOX = {"name": "mobile", "type": "tel", "maxlength": "11"}


class Box:
    def __init__(self, attrs):
        self.attrs, self.typed = attrs, ""

    async def get_attribute(self, name):
        return self.attrs.get(name)

    async def is_visible(self):
        return True

    async def click(self, **kw):
        pass

    async def fill(self, v):
        self.typed = v

    async def press(self, key):
        pass


class Dialog:
    def __init__(self, text):
        self.text = text

    async def is_visible(self):
        return True

    async def inner_text(self):
        return self.text


class Page:
    """Divar's dialog with one box in it, and no button anywhere."""

    def __init__(self, text, box):
        self.dialog, self.box = Dialog(text), box

    async def query_selector_all(self, sel):
        if sel in ContactExtractor._MODAL_SELECTORS:
            return [self.dialog]
        if sel in ContactExtractor._MODAL_INPUT_SELECTORS:
            return [self.box]
        return []

    async def query_selector(self, sel):
        return None


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(otp_store, "get_redis", redis_factory(fake_server()))
    # A ten-second window: long enough that leaving early is unmistakable,
    # short enough that a broken check fails the test instead of parking it
    # for the six hours production waits. No automatic resend, no e-mail.
    monkeypatch.setattr(ce.settings, "otp_wait_for_human", False)
    monkeypatch.setattr(ce.settings, "otp_wait_timeout", 10)
    monkeypatch.setattr(ce.settings, "otp_resend_after_seconds", 0)
    monkeypatch.setattr(ce.settings, "otp_notify_after_seconds", 9999)


def _extractor(page, calls):
    def challenge():
        calls.append("challenge")

    async def pause():
        calls.append("pause")

    async def resume():
        calls.append("resume")
    return ContactExtractor(page, images_dir=None, otp_key=KEY, account_phone=PHONE,
                            on_pause=pause, on_resume=resume, on_challenge=challenge)


async def _prompt_is_up(timeout=5.0):
    """The handler is a task on this loop; yield until its prompt is registered."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        got = await otp_store.get_pending()
        if got:
            return got
        await asyncio.sleep(0.05)
    raise AssertionError("the code prompt never reached the store")


class TestTheRunIsParkedOnACodePrompt:

    async def test_the_wait_ends_as_soon_as_another_number_is_asked_for(self):
        box, calls = Box(CODE_BOX), []
        e = _extractor(Page(CODE_PROMPT, box), calls)
        run = asyncio.create_task(e._handle_sms_otp_if_present())

        pending = await _prompt_is_up()
        assert [p["key"] for p in pending] == [KEY]
        assert [p["phone_hint"] for p in pending] == [PHONE]
        assert calls == ["challenge", "pause"]

        # «گوشی در دسترس نیست — تعویض شماره»
        t0 = time.monotonic()
        await otp_store.request_switch(JOB, OTHER, by=1)
        await asyncio.wait_for(run, timeout=8)
        assert time.monotonic() - t0 < 6, "the wait ran on towards its timeout"

        assert await otp_store.get_pending() == [], "the prompt is still on the panel"
        assert box.typed == "", "something was typed into Divar's form"
        assert calls == ["challenge", "pause", "resume"]
        # Peeked, not taken: the scraper consumes it at its next safe point.
        assert await otp_store.has_switch(JOB)
        # Leaving for a switch is not an unanswered prompt. A strike here
        # would shorten the next number's window, or suppress it outright.
        assert await otp_store.strikes(JOB) == 0
        assert not await otp_store.is_cancelled(JOB)

    async def test_switching_the_number_off_ends_the_wait_the_same_way(self):
        """The owner flips the number's switch instead of picking another one
        — the panel asks for «any other of mine, away from this one»."""
        box, calls = Box(CODE_BOX), []
        e = _extractor(Page(CODE_PROMPT, box), calls)
        run = asyncio.create_task(e._handle_sms_otp_if_present())
        await _prompt_is_up()

        await otp_store.request_switch(JOB, None, by=1, reason="disabled", from_phone=PHONE)
        await asyncio.wait_for(run, timeout=8)

        assert await otp_store.get_pending() == [] and box.typed == ""
        req = await otp_store.take_switch(JOB)
        assert req and req["phone"] is None and req["from_phone"] == PHONE

    async def test_a_code_that_arrives_first_is_still_typed(self):
        """The control: the same loop, a code instead of a switch, so the
        early exit above is the switch's doing and not the window's."""
        box, calls = Box(CODE_BOX), []
        e = _extractor(Page(CODE_PROMPT, box), calls)
        run = asyncio.create_task(e._handle_sms_otp_if_present())
        await _prompt_is_up()

        assert await otp_store.submit(KEY, "246810")
        await asyncio.wait_for(run, timeout=8)

        assert box.typed == "246810"
        assert calls == ["challenge", "pause", "resume"]
        assert not await otp_store.has_switch(JOB)


class TestASwitchIsAlreadyWaiting:

    async def test_the_old_number_is_not_typed_into_divars_form(self):
        """The person asked for another number a moment before this
        listing's challenge opened on the phone step. Typing the old number
        in would send a code to the phone they just said is out of reach —
        and park the run on it."""
        box, calls = Box(PHONE_BOX), []
        e = _extractor(Page(PHONE_PROMPT, box), calls)
        await otp_store.request_switch(JOB, None, by=1)

        await asyncio.wait_for(e._handle_sms_otp_if_present(), timeout=8)

        assert box.typed == ""
        assert await otp_store.get_pending() == [], "a prompt was raised for a number being left"
        assert calls == ["challenge"], "the run was parked"
        assert await otp_store.has_switch(JOB), "the request is the scraper's to consume"


class TestTheScraperThenMoves:

    async def test_the_request_is_taken_once_and_the_new_number_may_be_asked_for_a_code(self, monkeypatch):
        """What the extractor left behind is consumed at the run's next safe
        point: the run is on the other number, the request is gone, and the
        old number's dismissal and strikes do not follow it there."""
        from app.scraper.divar_scraper import DivarScraper
        from app.services import job_log

        # The state a bad spell on the old number leaves: two unanswered
        # prompts, the last one dismissed from the panel, then the switch.
        await otp_store.note_timeout(JOB)
        await otp_store.note_timeout(JOB)
        await otp_store.cancel_all(JOB)
        await otp_store.request_switch(JOB, OTHER, by=1)

        s = DivarScraper.__new__(DivarScraper)
        s.active_phone, s._job_id_str = PHONE, JOB
        s._force_rotate, s._reveals_since_rotation = True, 0
        s._rotate_every_override = 0          # pinned: a person's request still moves it
        restored, logged = [], []

        class _Auth:
            def browser_alive(self):
                return True

            async def restore_session(self, phone):
                restored.append(phone)
                return True
        s.auth = _Auth()

        async def _pool():
            return [PHONE, OTHER]

        async def _noop(*a, **k):
            return None

        async def _record(job_id, stage, message, **kw):
            logged.append((str(job_id), message))
            return True
        s._load_rotation_pool = _pool
        s._persist_active_session = _noop
        s._human_like_delay = _noop
        s._log_run = _noop
        monkeypatch.setattr(job_log, "record", _record)

        assert await s.maybe_rotate_account() is True
        assert s.active_phone == OTHER and restored == [OTHER]
        assert not s._force_rotate, "the next listing would rotate straight off the number just picked"
        assert not await otp_store.has_switch(JOB), "a consumed request is still pending"
        assert await otp_store.strikes(JOB) == 0
        assert not await otp_store.is_cancelled(JOB), "the new number's codes are still suppressed"
        assert any(j == JOB and "تعویض دستی شماره" in m and OTHER in m for j, m in logged), logged
