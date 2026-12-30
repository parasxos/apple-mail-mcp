"""The fast read paths give what the plain ones would.

Listings pick where to start (a filter, the newest messages, recipients,
texts), headers skip the parser when their text is known to survive it, and
index counts skip the common case. Each is checked here against the plain
way of getting the same answer. Synthetic data only.
"""
from __future__ import annotations

import dataclasses
import email
import email.policy
import random
import sqlite3
from datetime import datetime, timezone

import pytest

from email_mcp import fts
from email_mcp.domain.mail import SearchQuery
from email_mcp.envelope import to_jsonable
from email_mcp.fts import FtsIndex
from email_mcp.sources import apple_mail
from email_mcp.sources.apple_mail import (
    AppleMailSource,
    _header_text,
    _TextMatch,
)

START = 1_700_000_000
WORDS = ("harbor", "Ledger", "crane", "100%", "a_b", "quay's", "Ελλάδα")


@pytest.fixture
def store(mail_fixture):
    """400 messages: shared dates, sent dates hours off the received ones,
    and rows with no sender, no sent date, no subject or mailbox record."""
    rng = random.Random(4)
    conn = sqlite3.connect(mail_fixture / "MailData" / "Envelope Index")
    text = lambda: " ".join(rng.choices(WORDS, k=2))
    for i in range(1000, 1040):
        conn.execute("INSERT INTO subjects(ROWID, subject) VALUES (?, ?)", (i, text()))
        conn.execute("INSERT INTO summaries(ROWID, summary) VALUES (?, ?)", (i, text()))
        conn.execute("INSERT INTO addresses(ROWID, address, comment) VALUES (?, ?, ?)",
                     (i, f"user{i % 7}@host{i % 3}.example", rng.choice(WORDS)))
    boxes = [r[0] for r in conn.execute("SELECT ROWID FROM mailboxes")]
    for rowid in range(2000, 2400):
        received = START + 3600 * rng.randrange(150)
        sent = None if rowid % 97 == 0 else received + 3600 * rng.choice((0, 0, 0, -30, 30))
        conn.execute(
            "INSERT INTO messages(ROWID, subject, sender, summary, date_sent, "
            "date_received, mailbox, read, flagged, deleted, conversation_id, "
            "global_message_id) VALUES (?,?,?,?,?,?,?,?,0,?,?,?)",
            (rowid, 1 if rowid % 89 == 0 else rng.randrange(1000, 1040),
             None if rowid % 83 == 0 else rng.randrange(1000, 1040),
             rng.randrange(1000, 1040), sent, received,
             999 if rowid % 79 == 0 else rng.choice(boxes),
             rng.random() < .8, rng.random() < .1, rowid // 5, rowid // 2))
        for position in range(rng.randrange(4)):
            conn.execute("INSERT INTO recipients(message, address, type, position) "
                         "VALUES (?, ?, ?, ?)",
                         (rowid, rng.randrange(1000, 1040), rng.randrange(3), position))
        if rng.random() < .3:
            conn.execute("INSERT INTO attachments(message, attachment_id, name) "
                         "VALUES (?, '2', 'a.pdf')", (rowid,))
    conn.execute("DELETE FROM subjects WHERE ROWID = 1")
    conn.commit()
    conn.close()
    return AppleMailSource(mail_base=mail_fixture)


def _plain(src: AppleMailSource, filters: list, term: str | None,
           hits: list[int]) -> list[int]:
    """Every match, newest first: one test per message, nothing clever."""
    where = " AND ".join(f"({clause})" for _, clause, _ in filters) or "1"
    args = [arg for _, _, values in filters for arg in values]
    if term is not None:
        where += (" AND (s.subject LIKE ? ESCAPE '\\' OR a.address LIKE ? ESCAPE '\\' "
                  "OR a.comment LIKE ? ESCAPE '\\' OR (SELECT summary FROM summaries "
                  "WHERE ROWID = m.summary) LIKE ? ESCAPE '\\' "
                  f"OR m.ROWID IN ({','.join(map(str, hits)) or 'NULL'}))")
        args += [f"%{term}%"] * 4
    return [r[0] for r in src._conn.execute(
        "SELECT m.ROWID FROM messages m JOIN subjects s ON s.ROWID = m.subject "
        "LEFT JOIN addresses a ON a.ROWID = m.sender "
        f"JOIN mailboxes mb ON mb.ROWID = m.mailbox WHERE {where} "
        "ORDER BY m.date_sent DESC, m.ROWID DESC", args)]


# (window, few): each forces other starting points, the last is production's.
@pytest.mark.parametrize("window, few", [
    (5, -1), (5, 30), (5, 10**9), (60, -1), (60, 150), (10**9, -1), (4000, 60000)])
def test_every_route_gives_the_same_page(store, monkeypatch, window, few):
    monkeypatch.setattr(AppleMailSource, "_WINDOW", window)
    monkeypatch.setattr(AppleMailSource, "_FEW", few)
    rng = random.Random(window * 31 + few)
    when = lambda: datetime.fromtimestamp(START + 3600 * rng.randrange(160), timezone.utc)
    maybe = lambda chance, value: value() if rng.random() < chance else None
    filled = 0
    for _ in range(150):
        query = SearchQuery(
            from_addr=maybe(.3, lambda: rng.choice(("user1", "host", "crane", "nobody"))),
            to_addr=maybe(.3, lambda: rng.choice(("user2", "host1", "nobody"))),
            mailbox=maybe(.2, lambda: rng.choice(("Inbox", "All Mail", "nowhere"))),
            after=maybe(.3, when), before=maybe(.3, when),
            has_attachment=maybe(.2, lambda: rng.random() < .5),
            unread_only=rng.random() < .15, exclude_trash=rng.random() < .2)
        filters = store._search_filters(query)
        term = maybe(.6, lambda: apple_mail._like_escape(rng.choice((*WORDS, "a", "zzz"))))
        hits = rng.sample(range(1990, 2400), 12) if rng.random() < .5 else []
        limit, offset = rng.choice((1, 10, 500)), rng.choice((0, 0, 3, 40))
        expected = _plain(store, filters, term, hits)[offset:offset + limit]
        per_message = store._PER_MESSAGE
        assert store._newest(
            [f for f in filters if f[0] not in per_message],
            [f for f in filters if f[0] in per_message],
            limit, offset, None if term is None else _TextMatch(term, hits),
        ) == expected, query
        filled += bool(expected)
    assert filled > 40


def test_unified_inbox_hides_archived_mail_beyond_the_window(store, monkeypatch):
    whole = [r.id for r in store.recent(None, None, 300)]
    monkeypatch.setattr(AppleMailSource, "_WINDOW", 1)
    assert whole and [r.id for r in store.recent(None, None, 300)] == whole
    assert [r.id for r in store.recent(None, None, 7)] == whole[:7]


def test_pages_split_messages_of_one_date_without_overlap(store):
    listed = [r.id for r in store.search(SearchQuery(limit=500))]
    paged = [r.id for start in range(0, len(listed), 9)
             for r in store.search(SearchQuery(limit=9, offset=start))]
    assert paged == listed and len(set(listed)) == len(listed)


def test_a_thread_and_a_listing_agree_on_every_message(store):
    listed = {r.id: r for r in store.search(SearchQuery(limit=500))}
    refs = store.thread("410")
    assert refs == sorted(refs, key=lambda r: (r.date, int(r.id)))
    assert any(r.to for r in refs) and any(r.cc for r in refs)
    assert all(listed[r.id] == r for r in refs if r.id in listed)


HEADERS = [
    ("Received", "from a.example (a.example [192.0.2.1])\r\n\tby b.example; Mon, 1 Jan 2024"),
    ("Subject", "plain  double  spaces "), ("Subject", " leading"), ("Subject", ""),
    ("Subject", "=?utf-8?B?zpXOu867zqzOtM6x?= and more"), ("Subject", "half =?utf-8?Q?a"),
    ("Subject", "raw \udcce\udc95 bytes"), ("Subject", "tab\tand\x01control"),
    ("X-Long", "a" * 900 + "\n " + "b" * 900), ("DKIM-Signature", "v=1; b=ab\r\n c d=="),
    ("Message-ID", "<abc.def-1@host.example>"), ("Message-ID", "<a b@host>"),
    ("Message-ID", "no-brackets@host"), ("Message-ID", " <abc@host>"),
    ("From", "Ann Lee <ann.lee@host.example>"), ("From", "ann@host"),
    ("From", '"Lee, Ann" <ann@host>'), ("From", "Ann  Lee <ann@host>"),
    ("From", "Ann Lee <ann@host> (work)"), ("From", "ann..lee@host"), ("From", "Ann"),
    ("To", "a@x.example, B C <b@x.example>"), ("To", "undisclosed-recipients:;"),
    ("Cc", "J. Doe <j@x.example>"), ("Reply-To", "<r@x.example>"), ("Sender", "s@x"),
    ("To", '"Lee, Ann" <a@x>,\r\n\t"Bo Li" <b@x>,c@x'), ("To", "<a@x>, b@x"), ("To", "a@x>"),
    ("To", "<a@x"), ("To", "a@x,"), ("To", ", a@x"), ("To", "a@x b@x"), ("To", '"" <a@x>'),
    ("To", '"Ann" Lee <a@x>'), ("To", '"A (B)" <a@x>'), ("To", "Team: a@x, b@x;"),
    ("To", '"a@x" <a@x>'), ("To", "O'Neil <o@x>"), ("To", "a@x ,b@x"), ("To", "a@x, b@x "),
    ("To", "a+b=c@x.example"), ("To", "Ann <a@x>,,b@x"), ("From", ""), ("To", "a@x\n"),
    ("Date", "Mon, 1 Jan 2024 10:00:00 +0100"), ("Date", "yesterday"), ("Date", ""),
    ("Date", "Fri, 01 Jan 2024 10:00:00 GMT"), ("Date", "31 Feb 2024 10:00:00 +0000"),
    ("Date", "Tue, 2 Jan 2024 10:00:00 -0000 (UTC)"), ("Date", "2 Jan 2024 25:00:00 +0000"),
    ("Date", "Tue, 2 Jan 2024 10:00:00 +9999"), ("Date", "Tue, 2 Jan 24 10:00:00 +0000"),
    ("MIME-Version", "1.0"), ("Content-Type", 'text/plain; charset="utf-8"'),
    ("Content-Disposition", "attachment; filename*=utf-8''%CE%95.pdf"),
]


@pytest.mark.parametrize("name, value", HEADERS)
def test_header_text_is_what_the_standard_library_gives(name, value):
    try:
        expected = str(email.policy.default.header_fetch_parse(name, value))
    except Exception as error:
        with pytest.raises(type(error)):
            _header_text(name, value)
    else:
        assert _header_text(name, value) == expected
        assert _header_text(name.upper(), value) == expected


def test_read_policy_answers_mime_questions_like_the_default():
    raw = (b'Content-Type: multipart/mixed; boundary="x"\n\n--x\n'
           b"Content-Type: text/html; charset=latin-1\n\n<p>\xe9</p>\n--x\n"
           b'Content-Type: application/pdf; name="a.pdf"\n'
           b"Content-Disposition: attachment; filename=b.pdf\n"
           b"Content-Transfer-Encoding: base64\n\nQUJD\n--x--\n")
    ask = lambda policy: [
        (p.get_content_type(), p.get_filename(), p.get_content_charset(),
         p.get_content_disposition(), p.get_payload(decode=True))
        for p in email.message_from_bytes(raw, policy=policy).walk()]
    assert ask(apple_mail._READ_POLICY) == ask(email.policy.default)


def test_a_mailbox_folder_that_moved_is_found_again(store, mail_fixture):
    rowid, url = next(
        (row[0], row[1]) for row in store._conn.execute(
            "SELECT m.ROWID, mb.url FROM messages m JOIN mailboxes mb "
            "ON mb.ROWID = m.mailbox WHERE m.ROWID < 1000 "
            "AND mb.url LIKE 'local%'").fetchall()
        if store._emlx_path(row[1], row[0]))
    first = store._emlx_path(url, rowid)
    inner = store._data_dirs[url].parent
    inner.rename(inner.with_name("DDDDDDDD-0000-0000-0000-000000000004"))
    again = store._emlx_path(url, rowid)
    assert again is not None and again != first and again.exists()


def test_index_counts_match_a_plain_count(mail_fixture):
    index = FtsIndex(mail_base=mail_fixture)
    index.build()
    with sqlite3.connect(fts.db_path()) as conn:
        for n, (status, source) in enumerate([
                ("indexed", "graph"), ("indexed", "imap"), ("indexed", "local"),
                ("partial", "graph_miss"), ("partial", "imap_miss"),
                ("missing", "graph_none"), ("error", "local"), ("queued", "local")]):
            conn.executemany("INSERT INTO docs(rowid, status, source) VALUES (?, ?, ?)",
                             [(9000 + 10 * n + i, status, source) for i in range(n + 1)])
        plain = dict(conn.execute("SELECT status, COUNT(*) FROM docs GROUP BY 1"))
        total = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    conn.close()
    status = index.status()
    assert {k: status["docs"][k] for k in ("indexed", "partial", "missing", "error")} == {
        k: plain.get(k, 0) for k in ("indexed", "partial", "missing", "error")}
    assert status["docs"]["total"] == total
    assert status["docs"]["backfilled"] == 1 + 2
    assert status["recovery"]["confirmed_misses"] == 4 + 5
    assert status["recovery"]["unclassified_unavailable"] == 6


def test_wire_conversion_reaches_every_level_and_copies():
    @dataclasses.dataclass
    class One:
        x: object

    @dataclasses.dataclass
    class Two:
        a: object
        b: object

    when = datetime(2026, 1, 2, tzinfo=timezone.utc)
    names = ["p", "q"]
    out = to_jsonable(Two(One([One(when), {"k": (1, when)}]), names))
    assert out == {"a": {"x": [{"x": when.isoformat()}, {"k": [1, when.isoformat()]}]},
                   "b": ["p", "q"]}
    assert out["b"] is not names

    @dataclasses.dataclass(slots=True)
    class Slotted:
        x: object
        y: object = ()

    extra = One("kept")
    extra.note = "not a field"
    value = Two(Slotted(when), extra)
    assert to_jsonable(value) == {
        "a": {"x": when.isoformat(), "y": []}, "b": {"x": "kept"}}
    assert value.a.x is when and value.b is extra  # the source is untouched
