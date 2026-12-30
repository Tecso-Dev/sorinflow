"""
Two login codes for one number (issue #42).

Divar can take two minutes to text a new number. The person pressed «ارسال
کد» again after one; both SMS arrived after that second press, the first
press's code — already void, because the second request replaced it — first.
The click guard of #37 cannot tell them apart: both arrived after the latest
click. The store kept one code per number, so whichever came last silently
replaced the other, and the panel typed whatever it found.

Now every code that arrives for a number is held (for the same three minutes
as before), the panel is handed the newest one first, and if Divar refuses
it the next one is still there to try. A code is handed out once, a copy of
one SMS under another label still goes with it, and a code from before the
latest «ارسال کد» is still refused as stale (#37's stale_held).
The numbers below are made up.
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./_login_held.db")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/9")
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from app.scraper import otp_store  # noqa: E402
from _fake_redis import patch_redis  # noqa: E402

A = "09120000061"
B = "09120000062"


def now_ms():
    return int(time.time() * 1000)


@pytest.fixture(autouse=True)
def wired(monkeypatch):
    patch_redis(monkeypatch, otp_store)
    from app.services import sms_log

    async def _rec(*a, **k):
        return True
    monkeypatch.setattr(sms_log, "record", _rec)


class TestTwoCodesForOneLogin:

    async def test_the_newest_is_tried_first_and_the_other_is_still_there(self):
        t = now_ms()
        await otp_store.note_click(A, "login", opens=True, at_ms=t - 60_000)
        await otp_store.put_login_code(A, "111111", sms="s1", at_ms=t - 20_000)
        await otp_store.put_login_code(A, "222222", sms="s2", at_ms=t - 5_000)
        assert await otp_store.take_login_code(A) == "222222"
        # Divar refused it: the code that arrived before it is next
        assert await otp_store.take_login_code(A) == "111111"
        assert await otp_store.take_login_code(A) is None

    async def test_a_code_is_handed_out_once(self):
        await otp_store.put_login_code(A, "333333", sms="s3")
        assert await otp_store.take_login_code(A) == "333333"
        assert await otp_store.take_login_code(A) is None

    async def test_one_that_came_before_the_latest_ask_is_still_refused(self):
        t = now_ms()
        await otp_store.put_login_code(A, "111111", sms="s1", at_ms=t - 90_000)
        await otp_store.note_click(A, "login", opens=True, at_ms=t - 60_000)
        await otp_store.put_login_code(A, "222222", sms="s2", at_ms=t - 5_000)
        assert await otp_store.take_login_code(A) == "222222"
        assert await otp_store.take_login_code(A) is None, "a stale code outlived the guard"

    async def test_a_copy_under_another_label_goes_with_the_one_used(self):
        await otp_store.put_login_code(A, "444444", sms="same")
        await otp_store.put_login_code(B, "444444", sms="same")
        assert await otp_store.take_login_code(B) == "444444"
        assert await otp_store.take_login_code(A) is None

    async def test_a_held_copy_is_recognised_as_held(self):
        await otp_store.put_login_code(A, "555555", sms="s5")
        await otp_store.put_login_code(A, "666666", sms="s6")
        # the phone posting the first SMS again is a duplicate, not a third code
        assert await otp_store.copy_of("s5", A, "login") == "held"

    async def test_codes_older_than_three_minutes_are_gone(self):
        await otp_store.put_login_code(A, "777777", sms="s7",
                                       at_ms=now_ms() - (otp_store.LOGIN_CODE_TTL + 5) * 1000)
        assert await otp_store.take_login_code(A) is None
