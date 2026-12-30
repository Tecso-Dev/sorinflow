#!/usr/bin/env python3
"""
How often the arc-puzzle captcha is solved, read from the scraper's own log.

Read-only. It reads log files — plain, or .gz as loguru rotates them — or
standard input, and prints a summary. Nothing is written and nothing is sent
anywhere; the solver is not touched.

Usage:
    python scripts/captcha_success_rate.py scraper.log scraper.*.log.gz
    python scripts/captcha_success_rate.py --days 7 logs/scraper*
    python scripts/captcha_success_rate.py --json logs/scraper.log
    ... | python scripts/captcha_success_rate.py -        # a log on stdin

How an attempt is judged
------------------------
The scraper now writes one line per puzzle it drags:

    [captcha] puzzle 1/3: solved
    [captcha] puzzle 2/3: failed

and those are counted as they stand. Logs from before that line existed are
read the older way: each «Captcha slider dragged» is matched with the first
outcome after it —

    solved   «No captcha challenge remaining», or a number read off the page
             («Phone number link found», «Raw phone text», «Extracted phone
             via regex fallback»)
    failed   «did not reveal phone — retrying with a fresh puzzle», or «No
             phone element found after clicking contact button» first
    unknown  another drag came first (two runs writing at once), or the log
             ended — reported, never counted either way

Where both kinds are present (a deploy in the middle of the window), the
explicit lines are used from the first one on and the older reading before
it, so no attempt is counted twice.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import Counter
from datetime import datetime, time, timedelta
from typing import IO, Iterable, List, Optional, Tuple

# «2026-10-05 06:42:11 | INFO     | - | app.scraper.contact_extractor:… - message»
# — the file sink's format (app/main.py). The stdout sink has the same shape
# once its colour codes are gone.
LINE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?:[.,]\d+)?\s*\|"
    r"\s*(?P<level>[A-Z]+)\s*\|.*? - (?P<msg>.*)$")
ANSI = re.compile(r"\x1b\[[0-9;]*m")

EXPLICIT = re.compile(r"\[captcha\] puzzle (?P<n>\d+)/(?P<of>\d+): (?P<outcome>solved|failed)")

DRAGGED = "Captcha slider dragged"
SOLVED_MARKS = ("No captcha challenge remaining", "Phone number link found",
                "Raw phone text", "Extracted phone via regex fallback")
FAILED_MARKS = ("did not reveal phone — retrying with a fresh puzzle",
                "No phone element found after clicking contact button")

# What the solver itself says when it is guessing, counted alongside.
SOLVER_NOTES = {
    "seen": "Captcha container detected",
    "no_images": "Captcha elements not found",
    "no_slider": "Captcha slider not found",
    "fallback": "Captcha solver failed, using fallback position",
    "too_small": "looks too small, using 40% fallback",
    "errors": "Error handling captcha",
}


def _open(path: str) -> IO[str]:
    if path == "-":
        return sys.stdin
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def read_lines(paths: Iterable[str]) -> List[Tuple[datetime, str]]:
    """Every timestamped line of every file, oldest first."""
    out: List[Tuple[datetime, str]] = []
    for path in paths:
        fh = _open(path)
        try:
            for raw in fh:
                m = LINE.match(ANSI.sub("", raw.rstrip("\n")))
                if not m:
                    continue
                ts = datetime.strptime(m.group("ts").replace("T", " "), "%Y-%m-%d %H:%M:%S")
                out.append((ts, m.group("msg")))
        finally:
            if fh is not sys.stdin:
                fh.close()
    out.sort(key=lambda x: x[0])      # rotated files arrive in any order
    return out


def window(lines: List[Tuple[datetime, str]], days: Optional[int],
           since: Optional[str], until: Optional[str]) -> List[Tuple[datetime, str]]:
    if not lines:
        return lines
    lo = datetime.min
    hi = datetime.max
    if days:
        # Calendar days, the newest line's day being the last of them.
        lo = datetime.combine(lines[-1][0].date() - timedelta(days=days - 1), time.min)
    if since:
        lo = max(lo, datetime.fromisoformat(since))
    if until:
        hi = datetime.fromisoformat(until) + timedelta(days=1)
    return [x for x in lines if lo <= x[0] < hi]


def judge(lines: List[Tuple[datetime, str]]) -> dict:
    """Count solved/failed attempts. See the module docstring for the rules."""
    first_explicit = next((ts for ts, msg in lines if EXPLICIT.search(msg)), None)

    solved: Counter = Counter()          # by day
    failed: Counter = Counter()
    first_try: Counter = Counter()       # explicit lines only: {solved, failed}
    unknown = 0
    explicit_n = inferred_n = 0
    notes: Counter = Counter()
    pending: Optional[str] = None        # day of a drag still waiting for an outcome

    def settle(day: str, ok: bool) -> None:
        (solved if ok else failed)[day] += 1

    for ts, msg in lines:
        day = ts.strftime("%Y-%m-%d")
        for key, text in SOLVER_NOTES.items():
            if text in msg:
                notes[key] += 1

        m = EXPLICIT.search(msg)
        if m:
            ok = m.group("outcome") == "solved"
            settle(day, ok)
            explicit_n += 1
            pending = None               # it is the outcome of the drag before it
            if m.group("n") == "1":
                first_try["solved" if ok else "failed"] += 1
            continue
        if first_explicit is not None and ts >= first_explicit:
            continue                     # the explicit lines speak for this stretch

        if DRAGGED in msg:
            if pending is not None:
                unknown += 1
            pending = day
        elif pending is not None and any(s in msg for s in SOLVED_MARKS):
            settle(pending, True)
            inferred_n += 1
            pending = None
        elif pending is not None and any(f in msg for f in FAILED_MARKS):
            settle(pending, False)
            inferred_n += 1
            pending = None
    if pending is not None:
        unknown += 1

    days = sorted(set(solved) | set(failed))
    total_ok, total_bad = sum(solved.values()), sum(failed.values())
    judged = total_ok + total_bad
    return {
        "from": lines[0][0].isoformat(sep=" ") if lines else None,
        "to": lines[-1][0].isoformat(sep=" ") if lines else None,
        "attempts": judged,
        "solved": total_ok,
        "failed": total_bad,
        "success_rate": round(100.0 * total_ok / judged, 1) if judged else None,
        "unknown": unknown,
        "from_explicit_lines": explicit_n,
        "inferred_from_older_lines": inferred_n,
        "first_try": dict(first_try),
        "by_day": {d: {"solved": solved[d], "failed": failed[d],
                       "rate": round(100.0 * solved[d] / (solved[d] + failed[d]), 1)}
                   for d in days},
        "solver_notes": {k: notes[k] for k in SOLVER_NOTES},
    }


def render(r: dict) -> str:
    if not r["from"]:
        return "No timestamped scraper log lines found."
    out = [f"Arc-puzzle captcha, {r['from']} → {r['to']}"]
    if not r["attempts"]:
        out.append("  no puzzle attempt with an outcome in this window")
    else:
        out.append(f"  attempts judged: {r['attempts']}   solved: {r['solved']}   "
                   f"failed: {r['failed']}   success rate: {r['success_rate']}%")
    if r["unknown"]:
        out.append(f"  not judged: {r['unknown']} (a second drag before an outcome, "
                   "or the log ended)")
    ft = r["first_try"]
    if ft:
        n = ft.get("solved", 0) + ft.get("failed", 0)
        out.append(f"  first try: {ft.get('solved', 0)}/{n} "
                   f"({round(100.0 * ft.get('solved', 0) / n, 1)}%)")
    if r["by_day"]:
        out.append("  by day:")
        for d, v in r["by_day"].items():
            out.append(f"    {d}  {v['solved']}/{v['solved'] + v['failed']}  {v['rate']}%")
    s = r["solver_notes"]
    out.append(f"  puzzles seen: {s['seen']}; solver fell back to the 40% guess "
               f"{s['fallback']}×, position too small {s['too_small']}×; no images "
               f"{s['no_images']}×, no slider {s['no_slider']}×, errors {s['errors']}×")
    out.append(f"  source: {r['from_explicit_lines']} from «[captcha] puzzle» lines, "
               f"{r['inferred_from_older_lines']} inferred from older lines")
    return "\n".join(out)


def main(argv: Optional[List[str]] = None, stdout: IO[str] = sys.stdout) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="+", help="log files (.gz is fine), or - for stdin")
    ap.add_argument("--days", type=int, help="only the last N days before the newest line")
    ap.add_argument("--since", help="YYYY-MM-DD, inclusive")
    ap.add_argument("--until", help="YYYY-MM-DD, inclusive")
    ap.add_argument("--json", action="store_true", help="print the numbers as JSON")
    args = ap.parse_args(argv)

    lines = window(read_lines(args.paths), args.days, args.since, args.until)
    result = judge(lines)
    stdout.write((json.dumps(result, ensure_ascii=False, indent=1) if args.json
                  else render(result)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
