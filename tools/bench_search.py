#!/usr/bin/env python3
"""Reproducible benchmark: the body-index lookup, and a whole search.

  lookup  an FTS5 MATCH query against the index this server builds
          (~/.email-mcp/fts/fts.db): one step of a search
  search  the search_emails tool, which also matches subjects, senders and
          snippets, orders by date and loads the page

Reports p50/p95 over N runs for a few terms of different selectivity. Run it
on your own index; sizes differ. The search part needs the package installed
in the Python that runs this.

Usage:  python3 tools/bench_search.py [--runs N]
"""

from __future__ import annotations

import argparse
import platform
import sqlite3
import statistics
import time
from datetime import date, timedelta
from pathlib import Path

DB = Path.home() / ".email-mcp/fts/fts.db"
TERMS = ["invoice", "meeting agenda", "stride_view", "reconnection"]


def report(label: str, samples: list[float], found: str) -> None:
    samples.sort()
    p50 = statistics.median(samples) * 1000
    p95 = samples[int(len(samples) * 0.95) - 1] * 1000
    print(f"  {label:34} p50 {p50:7.1f} ms   p95 {p95:7.1f} ms   "
          f"hits {found}   runs {len(samples)}")


def bench_search(runs: int) -> None:
    from email_mcp.mcp_api import tool_search_emails
    month_ago = (date.today() - timedelta(days=30)).isoformat()
    tool_search_emails(query=TERMS[0])  # opens the store, untimed
    for term, after in [*((t, None) for t in TERMS), (TERMS[0], month_ago)]:
        samples = []
        for _ in range(runs):
            t0 = time.perf_counter()
            result = tool_search_emails(query=term, after=after)
            samples.append(time.perf_counter() - t0)
            if not result["ok"]:
                raise SystemExit(f"search failed: {result['error']}")
        report(f"{term!r}{', last 30 days' if after else ''}", samples,
               str(len(result["results"])))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=20)
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    n = conn.execute("SELECT COUNT(*) FROM body_fts").fetchone()[0]
    print(f"host: {platform.machine()}, macOS {platform.mac_ver()[0]}")
    print(f"index: {n:,} message bodies in {DB.name}")
    print("lookup")
    for term in TERMS:
        samples = []
        hits = 0
        for _ in range(args.runs):
            t0 = time.perf_counter()
            rows = conn.execute(
                "SELECT rowid FROM body_fts WHERE body_fts MATCH ? LIMIT 50",
                (term,)).fetchall()
            samples.append(time.perf_counter() - t0)
            hits = len(rows)
        report(repr(term), samples, f"{hits}{'+' if hits == 50 else ''}")
    conn.close()
    print("search")
    bench_search(args.runs)


if __name__ == "__main__":
    main()
