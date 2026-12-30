"""
A listing saved without its number says why (issue #44).

«No phone element found after clicking contact button» was the whole story
23 times from 1405/07/03 on. Seven of those were a rejected code; five had no
cause anyone could name; five more listings had a number on an earlier scrape
and none on this one — a notice nobody closed, or a number shown without a
tel: link.

These drive get_phone_number against a fake listing page — the contact
button, the dialog it opens, a notice over it, a puzzle that will not go
away — and check two things: the number is read where it can be, and where
it cannot, the run is told which of the known reasons it was.
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_nophone44.db")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from _fake_redis import fake_server, redis_factory  # noqa: E402

from app.scraper import contact_extractor as ce  # noqa: E402
from app.scraper import otp_store  # noqa: E402
from app.scraper.contact_extractor import ContactExtractor  # noqa: E402
from app.services import job_log  # noqa: E402

ACCOUNT = "09120000040"          # the account logged in; never the listing's number
LISTED = "09120000044"
JOB = str(uuid.UUID(int=44))
KEY = f"{JOB}:gaXYZ44"
CAPTCHA = "#challenge, #voiceChallenge, [data-arcaptcha-site-key]"


class El:
    def __init__(self, text="", attrs=None, on_click=None, page=None):
        self.text, self.attrs, self.on_click, self.page = text, attrs or {}, on_click, page
        self.shown = True
        self.clicks = 0

    async def is_visible(self):
        return self.shown

    async def inner_text(self):
        return self.text

    async def get_attribute(self, name):
        return self.attrs.get(name)

    async def scroll_into_view_if_needed(self):
        pass

    async def click(self, **kw):
        self.clicks += 1
        if self.on_click:
            self.on_click()


class Modal(El):
    """A dialog: its own text, its own buttons, maybe a tel: link."""

    def __init__(self, text, buttons=(), tel=None):
        super().__init__(text)
        self.buttons = list(buttons)
        self.tel = tel

    async def query_selector(self, sel):
        if sel == 'a[href^="tel:"]' and self.tel:
            return El(attrs={"href": f"tel:{self.tel}"})
        return None

    async def query_selector_all(self, sel):
        return [b for b in self.buttons if b.shown] if sel.startswith("button") else []


class ListingPage:
    """A Divar listing after «اطلاعات تماس»: whatever dialogs are open, top first."""

    def __init__(self, *, puzzle=False, body="آپارتمان ۸۵ متری"):
        self.dialogs = []
        self.puzzle = puzzle
        self.body = body
        self.escapes = 0
        self.on_contact = None
        self.contact = El("اطلاعات تماس", on_click=lambda: self.on_contact and self.on_contact())
        page = self

        class Keyboard:
            async def press(self, key):
                if key == "Escape":
                    page.escapes += 1
                    top = page._open()[0] if page._open() else None
                    if top is not None and getattr(top, "escape_closes", False):
                        top.shown = False
                        if getattr(top, "on_close", None):
                            top.on_close()
        self.keyboard = Keyboard()

    def _open(self):
        return [d for d in self.dialogs if d.shown]

    async def query_selector(self, sel):
        if sel == ".post-actions__get-contact":
            return self.contact
        if sel == CAPTCHA:
            return El() if self.puzzle else None
        return None

    async def wait_for_selector(self, sel, timeout=None):
        if sel == CAPTCHA and self.puzzle:
            return El()
        raise TimeoutError(sel)

    async def query_selector_all(self, sel):
        if sel in ContactExtractor._MODAL_SELECTORS:
            return self._open() if sel == ".kt-new-modal" else []
        if 'a[href^="tel:"]' in sel:
            return [El(attrs={"href": f"tel:{d.tel}"}) for d in self._open() if d.tel]
        return []

    async def inner_text(self, sel):
        return "\n".join([self.body] + [d.text for d in self._open()])

    async def content(self):
        return "<html>" + "".join(
            f'<div class="kt-new-modal">{d.text}'
            + (f'<a href="tel:{d.tel}">x</a>' if d.tel else "") + "</div>"
            for d in self._open()) + "</html>"

    async def screenshot(self, **kw):
        pass

    async def evaluate(self, *a, **kw):
        return None


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(otp_store, "get_redis", redis_factory(fake_server()))

    async def instant(_):
        return None
    monkeypatch.setattr(ce.asyncio, "sleep", instant)


@pytest.fixture
def run_log(monkeypatch):
    lines = []

    async def record(job_id, stage, message, *, level="info", **details):
        lines.append({"stage": stage, "message": message, "level": level, **details})
        return True
    monkeypatch.setattr(job_log, "record", record)
    return lines


def extractor(page):
    return ContactExtractor(page, images_dir=None, otp_key=KEY, account_phone=ACCOUNT)


class TestANumberShownWithoutATelLink:

    async def test_it_is_read_off_the_dialog(self, run_log):
        """Spaced, in Persian digits, no link: the dialog is showing it."""
        page = ListingPage()
        page.on_contact = lambda: page.dialogs.insert(
            0, Modal("اطلاعات تماس\nشمارهٔ موبایل\n۰۹۱۲ ۰۰۰ ۰۰۴۴\nتماس"))
        e = extractor(page)
        assert await e.get_phone_number() == LISTED
        assert e.miss_reason is None

    async def test_a_landline_in_the_dialog_is_a_number_too(self, run_log):
        page = ListingPage()
        page.on_contact = lambda: page.dialogs.insert(
            0, Modal("اطلاعات تماس\nتلفن ثابت\n۰۲۱-۸۸۰۰۰۰۴۴"))
        assert await extractor(page).get_phone_number() == "02188000044"

    async def test_the_accounts_own_number_in_the_dialog_is_not_the_listings(self, run_log):
        page = ListingPage()
        page.on_contact = lambda: page.dialogs.insert(
            0, Modal("کد به ۰۹۱۲ ۰۰۰ ۰۰۴۰ پیامک شد"))
        assert await extractor(page).get_phone_number() is None

    async def test_a_masked_number_is_named_as_such(self, run_log):
        page = ListingPage()
        page.on_contact = lambda: page.dialogs.insert(
            0, Modal("اطلاعات تماس\n۰۹۱۲ *** ۰۰۴۴"))
        e = extractor(page)
        assert await e.get_phone_number() is None
        assert e.miss_reason == "no_tel"
        assert [x["miss"] for x in run_log if "miss" in x] == ["no_tel"]


class TestANoticeLeftOpen:
    """Divar puts the number up only once its notice is out of the way."""

    def notice(self, page, *buttons, escape_closes=False):
        m = Modal("پیش از تماس\nاین نکات را بخوانید", buttons=[El(b) for b in buttons])
        m.escape_closes = escape_closes
        m.on_close = lambda: page.dialogs.append(Modal("اطلاعات تماس", tel=LISTED))
        return m

    async def test_a_notice_nobody_could_close_is_the_reason(self, run_log):
        """Two buttons, neither one the scraper may guess at, and Escape does
        not close it: the number never comes up, and the run says why."""
        page = ListingPage()
        notice = self.notice(page, "حذف", "گزارش")
        page.on_contact = lambda: page.dialogs.append(notice)
        e = extractor(page)
        assert await e.get_phone_number() is None
        assert all(b.clicks == 0 for b in notice.buttons), "guessed at a button"
        assert page.escapes >= 1
        assert e.miss_reason == "notice"
        assert "اطلاعیه" in ce.no_phone_detail(e.miss_reason)

    async def test_escape_closes_it_and_the_number_behind_it_is_read(self, run_log):
        page = ListingPage()
        notice = self.notice(page, "حذف", "گزارش", escape_closes=True)
        page.on_contact = lambda: page.dialogs.append(notice)
        e = extractor(page)
        assert await e.get_phone_number() == LISTED
        assert all(b.clicks == 0 for b in notice.buttons)
        assert e.miss_reason is None


class TestTheOtherReasons:

    async def test_a_puzzle_still_there_after_every_try(self, run_log):
        page = ListingPage(puzzle=True)
        e = extractor(page)
        assert await e.get_phone_number() is None
        assert e.miss_reason == "puzzle_failed"

    async def test_safe_call(self, run_log):
        page = ListingPage()
        page.on_contact = lambda: page.dialogs.insert(
            0, Modal("تماس امن\nآگهی‌دهنده تماس امن را فعال کرده است",
                     buttons=[El("تماس امن"), El("چت")]))
        e = extractor(page)
        assert await e.get_phone_number() is None
        assert e.miss_reason == "safe_call"

    async def test_nothing_to_go_on_is_unknown(self, run_log):
        page = ListingPage()
        e = extractor(page)
        assert await e.get_phone_number() is None
        assert e.miss_reason == "unknown"

    async def test_no_contact_button(self, run_log):
        page = ListingPage()
        page.contact = None
        e = extractor(page)
        assert await e.get_phone_number() is None
        assert e.miss_reason == "no_button"

    @pytest.mark.parametrize("outcome,reason", [
        ("rejected", "code_rejected"), ("lost", "code_lost"), ("no_code", "code_missing")])
    async def test_what_happened_to_the_code_comes_first(self, run_log, outcome, reason):
        """A code prompt nobody got past explains everything after it."""
        page = ListingPage(puzzle=True)

        async def prompt():
            e.otp_outcome = outcome
        e = extractor(page)
        e._handle_sms_otp_if_present = prompt
        assert await e.get_phone_number() is None
        assert e.miss_reason == reason

    async def test_the_run_log_line_is_structured(self, run_log):
        page = ListingPage(puzzle=True)
        await extractor(page).get_phone_number()
        lines = [x for x in run_log if x.get("miss")]
        assert len(lines) == 1
        assert lines[0]["miss"] == "puzzle_failed"
        assert lines[0]["stage"] == job_log.ITEM
        assert lines[0]["divar_id"] == "gaXYZ44"
        assert ce.MISS_REASONS["puzzle_failed"] in lines[0]["message"]


class TestEachPuzzleIsWrittenDown:
    """One line per dragged puzzle, in the words
    scripts/captcha_success_rate.py counts."""

    async def test_a_failed_then_a_solved_puzzle(self, run_log):
        import io

        from loguru import logger

        page = ListingPage(puzzle=True)
        page.on_contact = None
        e = extractor(page)
        drags = []

        async def drag():
            drags.append(1)
            e._last_captcha = {"bg": "", "gap": "", "result": ""}
            if len(drags) == 2:
                page.puzzle = False           # the second slide was right
        e._handle_captcha_if_present = drag
        kept = []

        def keep():
            if e._last_captcha:
                kept.append(1)
            e._last_captcha = None
        e._keep_failed_captcha = keep

        sink = io.StringIO()
        handle = logger.add(sink, format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | - | "
                            "{name}:{function}:{line} - {message}", level="INFO")
        try:
            assert await e.get_phone_number() is None
        finally:
            logger.remove(handle)
        text = sink.getvalue()
        assert "[captcha] puzzle 1/3: failed" in text
        assert "[captcha] puzzle 2/3: solved" in text

        csr = _script()
        got = csr.judge(_lines(csr, text))
        assert (got["solved"], got["failed"]) == (1, 1)
        # Only the failed one is kept for tuning. The solved one used to be
        # filed beside it, after «No captcha challenge remaining».
        assert kept == [1]
        assert e.miss_reason == "unknown"


def _script():
    """scripts/captcha_success_rate.py, loaded as a module."""
    import importlib.util
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location(
        "captcha_success_rate", os.path.join(root, "scripts", "captcha_success_rate.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _lines(csr, text):
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False, encoding="utf-8") as fh:
        fh.write(text)
    try:
        return csr.read_lines([fh.name])
    finally:
        os.unlink(fh.name)


class TestTheDetail:

    def test_every_reason_has_words(self):
        for code in ("code_rejected", "code_lost", "code_missing", "puzzle_failed",
                     "notice", "no_tel", "safe_call", "no_button", "unknown"):
            d = ce.no_phone_detail(code)
            assert ce.MISS_REASONS[code] in d
            assert len(d) <= 300, "skipped_listings.detail is 300 characters"

    def test_no_reason_is_unknown_not_an_error(self):
        assert ce.MISS_REASONS["unknown"] in ce.no_phone_detail(None)
        assert ce.MISS_REASONS["unknown"] in ce.no_phone_detail("??")


class TestTheRunReportSaysWhy:
    """The «بدون شماره» row in the run's skipped list carries the reason —
    the list the panel shows per run, one row per listing."""

    async def test_the_no_phone_row_names_the_reason(self, monkeypatch, run_log):
        from _fake_redis import patch_redis
        from test_deleted_listing import LIVE, URL, FakePage, FakeSession, scraper

        from app.models.scraping_job import ScrapingJob
        from app.scraper import divar_scraper as ds
        from app.services import skipped_listings

        rows = []

        class RejectedCode:
            """What the extractor hands back when Divar refused the code."""
            contact_channel, needs_identity, miss_reason = "unavailable", False, "code_rejected"

            def __init__(self, *_a, **_k):
                pass

            async def get_phone_number(self):
                return None

        async def nothing(*_a, **_k):
            return None

        async def record(_job_id, **row):
            rows.append(row)
            return True

        async def save(_pd):
            s._last_save_created = True
            return object()

        monkeypatch.setattr(ds, "ContactExtractor", RejectedCode)
        monkeypatch.setattr(skipped_listings, "record", record)
        monkeypatch.setattr(skipped_listings, "prune", nothing)
        monkeypatch.setattr(job_log, "prune", nothing)
        patch_redis(monkeypatch, otp_store)

        job = ScrapingJob(job_id=uuid.uuid4(), status="pending", new_items=0, updated_items=0,
                          failed_items=0, scraped_items=0, total_items=0, scraped_pages=0)
        s = scraper(FakePage(200, LIVE), [])
        s.db_session = FakeSession(job)
        s.maybe_rotate_account = nothing
        s._human_like_delay = nothing
        s._phone_required = True
        s.save_property = save
        await s.start_scraping_job(city="—", category="اسکرپ تکی", max_items=1,
                                   job_id=str(job.job_id), urls=[URL])

        assert job.failed_items == 1
        assert [r["reason"] for r in rows] == ["no_phone"], "the bucket stays no_phone"
        assert ce.MISS_REASONS["code_rejected"] in rows[0]["detail"]
