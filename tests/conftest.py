"""Build an in-test Apple Mail fixture: an Envelope Index DB + a few .emlx files."""
from __future__ import annotations

import sqlite3
import textwrap
from pathlib import Path

import pytest

from email_mcp import bootstrap


@pytest.fixture
def monkeypatch(home_guard, state_dir_guard, attach_dir_guard,
                no_host_launchd, no_host_launchctl):
    """Keep the host guards alive until every test override is restored."""
    with pytest.MonkeyPatch.context() as patch:
        yield patch


@pytest.fixture(autouse=True)
def reset_composed_application(monkeypatch):
    """Every test receives a fresh composition root and lazy source."""
    monkeypatch.setattr(bootstrap, "_application", None)


def _make_emlx(rfc822: bytes, flags: int = 0) -> bytes:
    """Wrap an RFC 822 message in Apple's .emlx framing (length prefix + plist)."""
    plist = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<plist version="1.0"><dict>\n'
        b"<key>flags</key><integer>" + str(flags).encode() + b"</integer>\n"
        b"</dict></plist>\n"
    )
    return f"{len(rfc822):<10}\n".encode() + rfc822 + plist


def _write(p: Path, body: bytes) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(body)


def _build_envelope_index(db_path: Path) -> None:
    """Minimal Envelope Index reproducing only the columns the source touches.

    Schema mirrors what we probed on the live install — extra columns omitted.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript(textwrap.dedent("""
        CREATE TABLE messages (
            ROWID INTEGER PRIMARY KEY,
            subject INTEGER NOT NULL,
            sender INTEGER,
            summary INTEGER,
            date_sent INTEGER,
            date_received INTEGER,
            mailbox INTEGER NOT NULL,
            flags INTEGER NOT NULL DEFAULT 0,
            read INTEGER NOT NULL DEFAULT 0,
            flagged INTEGER NOT NULL DEFAULT 0,
            deleted INTEGER NOT NULL DEFAULT 0,
            conversation_id INTEGER NOT NULL DEFAULT 0,
            global_message_id INTEGER,
            flag_color INTEGER,
            remote_id TEXT
        );
        CREATE TABLE message_global_data (
            ROWID INTEGER PRIMARY KEY,
            message_id_header TEXT
        );
        CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
        CREATE TABLE summaries (ROWID INTEGER PRIMARY KEY, summary TEXT);
        CREATE TABLE addresses (
            ROWID INTEGER PRIMARY KEY,
            address TEXT,
            comment TEXT
        );
        CREATE TABLE mailboxes (
            ROWID INTEGER PRIMARY KEY,
            url TEXT,
            total_count INTEGER DEFAULT 0,
            unread_count INTEGER DEFAULT 0
        );
        CREATE TABLE recipients (
            ROWID INTEGER PRIMARY KEY,
            message INTEGER,
            address INTEGER,
            type INTEGER,
            position INTEGER
        );
        CREATE TABLE attachments (
            ROWID INTEGER PRIMARY KEY,
            message INTEGER,
            attachment_id TEXT,
            name TEXT
        );
    """))

    # Two accounts: one local, one IMAP-like.
    LOCAL_ACCT = "AAAAAAAA-0000-0000-0000-000000000001"
    IMAP_ACCT = "BBBBBBBB-0000-0000-0000-000000000002"

    cur.executemany(
        "INSERT INTO mailboxes(ROWID, url, total_count, unread_count) VALUES (?,?,?,?)",
        [
            (1, f"local://{LOCAL_ACCT}/Inbox", 3, 1),
            (2, f"imap://{IMAP_ACCT}/%5BGmail%5D/All%20Mail", 1, 0),
            # Ghost label mailbox (field-observed 2026-08-01): Gmail
            # advertises a server-side count but keeps every local copy
            # under [Gmail]/All Mail — no message row ever points here.
            (30, f"imap://{IMAP_ACCT}/Promo", 133, 5),
        ],
    )

    # Subjects + summaries + senders/recipients
    cur.executemany(
        "INSERT INTO subjects(ROWID, subject) VALUES (?,?)",
        [
            (1, "I2C disclosure on April 20"),
            (2, "EMCI production update"),
            (3, "Weekly DCS ops digest"),
            (4, "All-mail archived note"),
        ],
    )
    cur.executemany(
        "INSERT INTO summaries(ROWID, summary) VALUES (?,?)",
        [
            (1, "Snippet of the I2C email body"),
            (2, "Production figures attached"),
            (3, "Routine ops digest"),
            (4, "Archived item"),
        ],
    )
    cur.executemany(
        "INSERT INTO addresses(ROWID, address, comment) VALUES (?,?,?)",
        [
            (1, "stefan.schlenker@cern.ch", "Stefan Schlenker"),
            (2, "paris.moschovakos@cern.ch", "Paris Moschovakos"),
            (3, "ops-bot@cern.ch", "DCS Ops"),
            (4, "noreply@example.com", "Example"),
        ],
    )

    # Messages: ROWID 100, 101 in Inbox (one with attachment, one unread),
    #           ROWID 200 in Inbox (no .emlx on disk — simulates IMAP-only),
    #           ROWID 300 in [Gmail]/All Mail (HTML-only body).
    cur.executemany(
        "INSERT INTO messages(ROWID, subject, sender, summary, date_sent, date_received, mailbox, read, flagged, deleted, conversation_id, global_message_id, flag_color) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (100, 1, 1, 1, 1714600000, 1714600100, 1, 0, 0, 0, 7001, 9100, None),
            (101, 2, 3, 2, 1714700000, 1714700100, 1, 1, 0, 0, 7002, 9101, None),
            (200, 3, 3, 3, 1714500000, 1714500100, 1, 1, 0, 0, 7001, 9200, None),  # same convo as 100
            (300, 4, 4, 4, 1714400000, 1714400100, 2, 1, 0, 0, 7003, 9300, None),
        ],
    )
    # Global data: RFC Message-ID headers (9200 has none — exercises the
    # triage skip-recheck path for the rare header-less rows).
    cur.executemany(
        "INSERT INTO message_global_data(ROWID, message_id_header) VALUES (?,?)",
        [
            (9100, "<i2c-2026-05-01@cern.ch>"),
            (9101, "<emci-update@cern.ch>"),
            (9200, ""),
            (9300, "<archived@example.com>"),
        ],
    )
    # Recipients: 100 To paris, 101 To paris + Cc ops, 300 To paris
    cur.executemany(
        "INSERT INTO recipients(message, address, type, position) VALUES (?,?,?,?)",
        [
            (100, 2, 0, 0),
            (101, 2, 0, 0),
            (101, 3, 1, 1),
            (300, 2, 0, 0),
        ],
    )
    # Attachments: 101 has one
    cur.execute(
        "INSERT INTO attachments(message, attachment_id, name) VALUES (?,?,?)",
        (101, "1.2", "production.csv"),
    )

    conn.commit()
    conn.close()


def _build_emlx_tree(mail_dir: Path) -> None:
    """Write the inner UUID dir + Data/<shard>/Messages/<rowid>.emlx for each
    message that should have a body on disk."""
    LOCAL_ACCT = "AAAAAAAA-0000-0000-0000-000000000001"
    IMAP_ACCT = "BBBBBBBB-0000-0000-0000-000000000002"
    INNER = "CCCCCCCC-0000-0000-0000-000000000003"

    def shard(rowid: int) -> Path:
        s = str(rowid)
        if len(s) <= 3:
            return Path("Messages") / f"{rowid}.emlx"
        return Path(*reversed(s[:-3])) / "Messages" / f"{rowid}.emlx"

    # Message 100: plain-text body in local Inbox
    msg100 = textwrap.dedent("""\
        From: Stefan Schlenker <stefan.schlenker@cern.ch>
        To: Paris Moschovakos <paris.moschovakos@cern.ch>
        Subject: I2C disclosure on April 20
        Date: Fri, 01 May 2026 23:07:00 +0200
        Message-ID: <i2c-2026-05-01@cern.ch>
        Content-Type: text/plain; charset=utf-8

        Paris,

        The I2C disclosure on April 20 should be retracted.

        Stefan
    """).encode()
    _write(
        mail_dir / LOCAL_ACCT / "Inbox.mbox" / INNER / "Data" / shard(100),
        _make_emlx(msg100),
    )

    # Message 101: multipart with attachment
    msg101 = textwrap.dedent("""\
        From: DCS Ops <ops-bot@cern.ch>
        To: Paris Moschovakos <paris.moschovakos@cern.ch>
        Cc: DCS Ops <ops-bot@cern.ch>
        Subject: EMCI production update
        Date: Sat, 02 May 2026 09:00:00 +0200
        Message-ID: <emci-update@cern.ch>
        MIME-Version: 1.0
        Content-Type: multipart/mixed; boundary="BOUND"

        --BOUND
        Content-Type: text/plain; charset=utf-8

        See attached production figures.
        --BOUND
        Content-Type: text/csv; name="production.csv"
        Content-Disposition: attachment; filename="production.csv"

        date,units
        2026-04-09,168
        --BOUND--
    """).encode()
    _write(
        mail_dir / LOCAL_ACCT / "Inbox.mbox" / INNER / "Data" / shard(101),
        _make_emlx(msg101),
    )

    # Message 200 deliberately has NO .emlx — simulates an IMAP-only message
    # without a local copy. The source must fall back to the snippet.

    # Message 300: HTML-only body, in nested [Gmail]/All Mail
    msg300 = textwrap.dedent("""\
        From: Example <noreply@example.com>
        To: Paris Moschovakos <paris.moschovakos@cern.ch>
        Subject: All-mail archived note
        Date: Sun, 03 May 2026 12:00:00 +0200
        Message-ID: <archived@example.com>
        Content-Type: text/html; charset=utf-8

        <html><body><p>Hello <b>Paris</b>.</p><script>noise()</script><p>Bye.</p></body></html>
    """).encode()
    nested = mail_dir / IMAP_ACCT / "[Gmail].mbox" / "All Mail.mbox" / INNER / "Data" / shard(300)
    _write(nested, _make_emlx(msg300))


@pytest.fixture
def mail_fixture(tmp_path: Path) -> Path:
    """Materialise a complete fake Mail V10 directory tree + Envelope Index."""
    mail_dir = tmp_path / "V10"
    _build_envelope_index(mail_dir / "MailData" / "Envelope Index")
    _build_emlx_tree(mail_dir)
    return mail_dir


@pytest.fixture(autouse=True)
def no_host_launchd():
    """Doctor consults launchctl for the agents' last exit codes; unit
    tests must never read the host's real agents (the dev Mac's fts
    agent can be legitimately red). Tests exercising the check override
    this stub explicitly."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("email_mcp.doctor._agent_last_exit", lambda label: None)
        patch.setattr("email_mcp.doctor._agent_loaded", lambda label: None)
        yield


@pytest.fixture(autouse=True)
def home_guard(tmp_path_factory):
    """Pin HOME to a fresh per-test directory. Path.home() decides where
    launchd plists and log files live, so an unpinned suite reads — and
    on the wizard paths WRITES — the developer's real LaunchAgents (a
    setup test rewrote the real fts agent's plist mid-suite, 2026-08-07).
    The Library skeleton the lifecycle verbs expect is materialized up
    front."""
    home = tmp_path_factory.mktemp("home")
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    (home / "Library" / "Logs").mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(home))
        yield home


@pytest.fixture(autouse=True)
def no_host_launchctl():
    """plan._launchctl is THE launchctl seam; the suite must never drive
    the host's real launchd. The neutral stand-in succeeds with an empty
    dump: bootstraps 'work', and run-verification honestly reports
    'cannot judge' instead of reading host state. Tests exercising
    launchctl behavior override this stub explicitly."""
    import subprocess

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "email_mcp.plan._launchctl",
            lambda *args: subprocess.CompletedProcess(
                ["launchctl", *args], 0, stdout="", stderr=""))
        yield


@pytest.fixture(autouse=True)
def state_dir_guard(tmp_path_factory):
    """Pin the managed state tree (spool/plans/graph/fts/audit) to a fresh
    per-test root for EVERY test — nothing in the suite may ever resolve,
    adopt, or write ~/.email-mcp. Module fixtures that wipe every
    EMAIL_MCP_* variable re-pin this same root themselves."""
    root = tmp_path_factory.mktemp("state-root")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("EMAIL_MCP_STATE_DIR", str(root))
        yield root


@pytest.fixture(autouse=True)
def attach_dir_guard(tmp_path_factory):
    """Keep attachment copies inside the test tree. Without
    EMAIL_MCP_ATTACH_DIR, config.attach_dir() falls back to
    $TMPDIR/email-mcp, where the developer's live server writes the copies
    it serves: test_views_batch wrote the fixture's production.csv there
    (found 2026-12-07). TMPDIR is pinned to a fresh per-test directory, so
    the module fixtures that wipe every EMAIL_MCP_* variable keep the pin,
    and an inherited EMAIL_MCP_ATTACH_DIR is dropped. Child processes
    inherit the pinned TMPDIR."""
    tmp = tmp_path_factory.mktemp("tmpdir")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TMPDIR", str(tmp))
        patch.delenv("EMAIL_MCP_ATTACH_DIR", raising=False)
        yield tmp


@pytest.fixture
def audit_dir_guard(state_dir_guard) -> Path:
    """The audit leaf under the pinned state root, created through the one
    effectful door (name kept: the ledger suites address the directory).
    test_audit.py / test_audit_redteam.py shadow this fixture on purpose:
    their tests exercise emit's own adoption path on a virgin root."""
    from email_mcp import state

    return state.State.resolve().adopt().audit
