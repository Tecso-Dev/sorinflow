"""
scripts/captcha_success_rate.py reads the arc-puzzle success rate out of the
scraper's log (#44). Production logs cannot be read from here, so the script
is proven on a synthetic week: old-style lines (before the scraper wrote one
line per puzzle), the new «[captcha] puzzle n/m» lines, two runs writing at
once, a rotated .gz file, and noise.
"""
import gzip
import importlib.util
import io
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "captcha_success_rate", os.path.join(ROOT, "scripts", "captcha_success_rate.py"))
assert _spec is not None and _spec.loader is not None
csr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(csr)


def line(ts, msg, level="INFO", fn="get_phone_number"):
    return (f"{ts} | {level:<8} | - | app.scraper.contact_extractor:{fn}:200 - {msg}\n")


# Day one, the old way: three drags.
#   1 → failed (retrying with a fresh puzzle)
#   2 → solved (no challenge remaining)
#   3 → solved (a number was read)
OLD_DAY = [
    line("2026-09-29 10:00:00", "Captcha container detected, attempting to solve"),
    line("2026-09-29 10:00:03", "PuzzleCaptchaSolver hole x=120 travel=98 scale=1.00"),
    line("2026-09-29 10:00:05", "Captcha slider dragged 98.0px"),
    line("2026-09-29 10:00:09", "Captcha attempt 1/3 did not reveal phone — retrying with a fresh puzzle"),
    line("2026-09-29 10:00:09", "Kept the failed puzzle in 20260929-100009-000001"),
    line("2026-09-29 10:00:12", "Captcha slider dragged 143.5px"),
    line("2026-09-29 10:00:15", "No captcha challenge remaining; stopping phone retries"),
    line("2026-09-29 10:00:15", "No phone element found after clicking contact button"),
    line("2026-09-29 11:00:00", "Captcha solver failed, using fallback position: 80.0px", "WARNING"),
    line("2026-09-29 11:00:02", "Captcha slider dragged 80.0px"),
    line("2026-09-29 11:00:06", "Phone number link found in page content", fn="_scan_for_phone"),
    line("2026-09-29 11:00:06", "Raw phone text: 09120000044", fn="_scan_for_phone"),
]

# Day two, two runs at once: a drag, then the other run's drag before any
# outcome. The first cannot be judged; the second fails at the end.
INTERLEAVED = [
    line("2026-09-30 09:00:00", "Captcha slider dragged 50.0px"),
    line("2026-09-30 09:00:01", "Captcha slider dragged 60.0px"),
    line("2026-09-30 09:00:05", "No phone element found after clicking contact button", "WARNING"),
]

# Day three, after the deploy: the scraper says it itself. Also an old-style
# drag line in the same stretch, which must not be counted twice.
NEW_DAY = [
    line("2026-10-01 08:00:00", "Captcha slider dragged 77.0px"),
    line("2026-10-01 08:00:04", "[captcha] puzzle 1/3: failed"),
    line("2026-10-01 08:00:08", "Captcha slider dragged 88.0px"),
    line("2026-10-01 08:00:12", "[captcha] puzzle 2/3: solved"),
    line("2026-10-01 08:30:00", "[captcha] puzzle 1/3: solved"),
    line("2026-10-01 08:30:00", "No captcha challenge remaining; stopping phone retries"),
    "    a traceback line with no timestamp\n",
    line("2026-10-01 09:00:00", "Error handling captcha: boom", "WARNING", fn="_handle_captcha_if_present"),
]


@pytest.fixture
def logs(tmp_path):
    rotated = tmp_path / "scraper.2026-09-30_00-00-00_000000.log.gz"
    with gzip.open(rotated, "wt", encoding="utf-8") as fh:
        fh.writelines(OLD_DAY + INTERLEAVED)
    current = tmp_path / "scraper.log"
    current.write_text("".join(NEW_DAY), encoding="utf-8")
    # current first: the order files arrive in must not matter
    return [str(current), str(rotated)]


def run(args):
    out = io.StringIO()
    assert csr.main(args, stdout=out) == 0
    return out.getvalue()


def test_the_week_is_counted(logs):
    r = json.loads(run(["--json", *logs]))
    # old: 1 failed, 2 solved, (1 unknown), 1 failed ; new: 1 failed, 2 solved
    assert (r["solved"], r["failed"]) == (4, 3)
    assert r["attempts"] == 7
    assert r["success_rate"] == round(100 * 4 / 7, 1)
    assert r["unknown"] == 1
    assert r["from_explicit_lines"] == 3
    assert r["inferred_from_older_lines"] == 4
    assert r["first_try"] == {"failed": 1, "solved": 1}
    assert r["by_day"]["2026-09-29"] == {"solved": 2, "failed": 1, "rate": 66.7}
    assert r["by_day"]["2026-09-30"] == {"solved": 0, "failed": 1, "rate": 0.0}
    assert r["by_day"]["2026-10-01"] == {"solved": 2, "failed": 1, "rate": 66.7}
    assert r["solver_notes"]["fallback"] == 1
    assert r["solver_notes"]["errors"] == 1
    assert r["solver_notes"]["seen"] == 1


def test_a_window_of_days(logs):
    r = json.loads(run(["--json", "--days", "1", *logs]))
    assert set(r["by_day"]) == {"2026-10-01"}
    assert (r["solved"], r["failed"]) == (2, 1)


def test_since_and_until(logs):
    r = json.loads(run(["--json", "--since", "2026-09-29", "--until", "2026-09-29", *logs]))
    assert set(r["by_day"]) == {"2026-09-29"}


def test_the_text_report_says_the_rate(logs):
    out = run(logs)
    assert "success rate: 57.1%" in out
    assert "not judged: 1" in out
    assert "2026-10-01  2/3  66.7%" in out


def test_standard_input(monkeypatch):
    monkeypatch.setattr(csr.sys, "stdin", io.StringIO("".join(NEW_DAY)))
    r = json.loads(run(["--json", "-"]))
    assert (r["solved"], r["failed"]) == (2, 1)


def test_an_empty_log_says_so(tmp_path):
    p = tmp_path / "scraper.log"
    p.write_text("nothing with a timestamp\n", encoding="utf-8")
    assert "No timestamped" in run([str(p)])


def test_it_only_reads(logs, tmp_path):
    before = {p: os.path.getmtime(p) for p in logs}
    listing = sorted(os.listdir(tmp_path))
    run(logs)
    assert {p: os.path.getmtime(p) for p in logs} == before
    assert sorted(os.listdir(tmp_path)) == listing
