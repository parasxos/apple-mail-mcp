# Benchmarks

Every number this project quotes is produced by a script in `tools/`, run on a
real mailbox, and reported with the method. Run them on your own Mac; mailbox
sizes and Mail versions differ, and so will your numbers.

## Addressing one message in a large mailbox

Script: [`tools/bench_addressing.py`](../tools/bench_addressing.py)

The operation: fetch one known message (sender, subject, date) out of the
largest mailbox in the store.

| Mechanism | What it does | Result |
|---|---|---|
| Envelope Index (this server) | `SELECT ... WHERE ROWID = ?` against Mail's own SQLite store, read-only | **< 0.1 ms** median (10 runs) |
| AppleScript whose-clause | `first message of mailbox M whose subject is S` via Mail.app | **7.2–9.9 s** (7 runs, three scan depths) |

The whose-clause time was measured at three target depths (10%, 50%, 90% into
the mailbox) and is essentially depth-independent on this Mail version —
about 9.3 s median wherever the message sits.

Measured 2026-08-26 on Apple Silicon (arm64), macOS 26.5.2, against a live
store of 298,980 messages; the haystack mailbox held 71,344 messages. The
whose-clause is the *primitive* that AppleScript-based tooling builds on; how
any particular tool composes it varies, and a cold Mail.app or a bigger
mailbox pushes the AppleScript side well past this.

Earlier in this project's history the same operation measured 85.6 s on a
comparable mailbox; Mail's scripting layer appears faster today. We quote the
current reproducible number, not the historical one.

## Searching the whole store

Script: [`tools/bench_search.py`](../tools/bench_search.py)

A search is more than a lookup in the body index. The `search_emails` tool
also matches subjects, senders and snippets, orders by date, and loads a page
of up to 50 messages with their recipients. The script times both, calling the
tool in-process; an MCP client adds its own round trip.

| Operation | Median | p95 |
|---|---|---|
| Body-index lookup alone (4 terms) | 0.3 ms or less | 0.4 ms or less |
| Whole search, all mail (4 terms) | **145–181 ms** | 174–243 ms |
| Whole search, last 30 days (1 term) | **34–41 ms** | 41–54 ms |

Ranges cover two sessions of 40 runs per term. A word found in many recent
messages is faster, because the newest messages already fill the page.

Measured 2026-12-30 on Apple Silicon (arm64), macOS 27.3, against a live
store of 266,238 messages and an index of 312,862 message bodies.

## Caveats, stated plainly

- The index side reads Mail's store directly and requires Full Disk Access.
- AppleScript timings vary with Mail.app state (cold vs warm); the reported
  range covers 7 runs across two sessions.
- Until 2026-12-30 this project quoted "p95 under 1 ms" for full-text search.
  That was the body-index lookup alone, not a whole search.
- Building the body index on first setup takes minutes and is reported by
  `status`.
