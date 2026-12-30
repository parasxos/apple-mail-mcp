"""Apple Mail source.

Reads the Envelope Index SQLite database in immutable mode and resolves
message bodies from `.emlx` files on demand. No writes. No network.

Designed to be safe against the Mail.app version drift documented in the
plan: every column we read is verified via PRAGMA at startup, and missing
columns degrade gracefully (None values) rather than raise.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import functools
import hashlib
import html
import html.parser
import json
import os
import re
import sqlite3
import threading
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from ..domain.mail import mailbox
from ..config import (
    attach_dir,
    fts_enabled,
    fts_inline_batch,
    fts_inline_budget,
    fts_max_hits,
    mail_dir,
    max_body_bytes,
)
from ..log import get_logger
from ..fts_reporting import coverage_report
from ..mime_parts import walk_parts
from .apple_mail_paths import (
    account_label,
    find_emlx_path,
    mailbox_data_dir,
    mailbox_name,
)
from .base import (
    AttachmentBlob,
    AttachmentRef,
    Email,
    EmailRef,
    EmailSource,
    Mailbox,
    SearchQuery,
)

# recipients.type values observed in Apple Mail Envelope Index.
# Apple stores type as a small int; 0/1/2 correspond to to/cc/bcc.
_RECIPIENT_TO = 0
_RECIPIENT_CC = 1
_RECIPIENT_BCC = 2


class _HTMLStripper(html.parser.HTMLParser):
    """Tiny HTML → text. No external deps."""

    def __init__(self) -> None:
        super().__init__()
        self._buf: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        if tag in ("br", "p", "div", "li", "tr"):
            self._buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._buf.append(data)

    def text(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "".join(self._buf)).strip()


def _html_to_text(s: str) -> str:
    p = _HTMLStripper()
    try:
        p.feed(s)
    except Exception:
        # Bad HTML — fall back to a regex-stripped version.
        return html.unescape(re.sub(r"<[^>]+>", "", s))
    return p.text()


def _connect_readonly(db_path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the Envelope Index read-only, honoring WAL.

    Plain `mode=ro` takes a shared lock and reads the latest committed
    snapshot via the -wal sidecar — standard SQLite concurrent-reader
    pattern, safe alongside Mail.app's writer. (Previously used
    `immutable=1`, which bypasses WAL entirely and produces "database
    disk image is malformed" whenever Mail.app has pending WAL frames.)
    """
    uri = "file:" + urllib.parse.quote(str(db_path)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    return conn


_ADDRESSES_LIKE = (
    "SELECT ROWID FROM addresses "
    "WHERE address LIKE ? ESCAPE '\\' OR comment LIKE ? ESCAPE '\\'")


def _all_of(filters: list[tuple[str, str, list]]) -> tuple[str, list]:
    """The AND of (reason, clause, params) filters, and its params."""
    return (" AND ".join(clause for _, clause, _ in filters) or "1",
            [arg for _, _, args in filters for arg in args])


_DATE = 4  # date_unix in a _base_select row

_RECIPIENTS_OF_LIST = """
    SELECT r.message, r.type, a.address, a.comment
      FROM recipients r JOIN addresses a ON a.ROWID = r.address
     WHERE r.message IN (SELECT value FROM json_each(?))
     ORDER BY r.message, r.position"""
# CROSS JOIN fixes the order: from the conversation, through indexes alone.
_RECIPIENTS_OF_CONVERSATION = """
    SELECT r.message, r.type, a.address, a.comment
      FROM messages m
      CROSS JOIN recipients r ON r.message = m.ROWID
      CROSS JOIN addresses a ON a.ROWID = r.address
     WHERE m.conversation_id = ?
     ORDER BY m.ROWID, r.position"""


class _TextMatch:
    """search()'s text match: the term in a message's subject, sender or
    snippet, or its body among the index's hits. The same test in two
    directions, for a few messages or for the whole store."""

    def __init__(self, term: str, body_hits: list[int]) -> None:
        self._like = f"%{term}%"
        self._hits = json.dumps(body_hits)

    def per_message(self, snippets: bool) -> tuple[str, str, list]:
        """Look up each message's text. Needs _BASE_FROM's joins."""
        parts = ["s.subject LIKE ? ESCAPE '\\'",
                 "a.address LIKE ? ESCAPE '\\'",
                 "a.comment LIKE ? ESCAPE '\\'"]
        if snippets:
            parts.append("EXISTS(SELECT 1 FROM summaries su WHERE "
                         "su.ROWID = m.summary AND su.summary LIKE ? ESCAPE '\\')")
        args = [self._like] * len(parts)
        parts.append("m.ROWID IN (SELECT value FROM json_each(?))")
        return "text", f"({' OR '.join(parts)})", [*args, self._hits]

    def from_text(self, snippets: bool) -> tuple[str, str, list]:
        """Find the matching texts, then their messages. Mail stores each
        distinct subject, address and snippet once, so this reads far less
        than one lookup per message."""
        parts = ["SELECT ROWID FROM messages WHERE subject IN "
                 "(SELECT ROWID FROM subjects WHERE subject LIKE ? ESCAPE '\\')",
                 f"SELECT ROWID FROM messages WHERE sender IN ({_ADDRESSES_LIKE})"]
        args = [self._like] * 3
        if snippets:
            parts.append("SELECT ROWID FROM messages WHERE summary IN "
                         "(SELECT ROWID FROM summaries WHERE summary LIKE ? ESCAPE '\\')")
            args.append(self._like)
        parts.append("SELECT value FROM json_each(?)")
        return ("text", f"m.ROWID IN ({' UNION '.join(parts)})",
                [*args, self._hits])


class _WorkerSlot:
    """One worker thread's Envelope Index connection and request stash.

    Deliberately cycle-free (two plain attributes, no back-references),
    so when the owning thread exits and its thread-local storage is
    released, the slot's refcount hits zero and ``__del__`` closes the
    connection deterministically — no wait for cyclic garbage collection.
    The reverse teardown (the SOURCE released on another thread while
    this worker is alive) closes the connection cross-thread, which is
    why it is opened with ``check_same_thread=False``; the slot itself
    is reachable only through the thread-local, so no other thread can
    ever use it.
    """

    __slots__ = ("conn", "last_fts")

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn: sqlite3.Connection | None = conn
        self.last_fts: dict | None = None

    def close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None:
            conn.close()

    def __del__(self) -> None:
        self.close()


class AppleMailSource:
    """EmailSource implementation backed by ~/Library/Mail/V<N>/."""

    def __init__(self, mail_base: Path | None = None) -> None:
        self._mail_dir = mail_base or mail_dir()
        index = self._mail_dir / "MailData" / "Envelope Index"
        if not index.exists():
            raise FileNotFoundError(
                f"Envelope Index not found at {index}. "
                f"Either Mail.app isn't set up, or the process running this "
                f"server lacks Full Disk Access for ~/Library/Mail."
            )
        self._index = index
        self._local = threading.local()
        self._columns = self._probe_columns()
        self._fts_index = None  # lazy — see _fts()
        self._data_dirs: dict[str, Path] = {}  # see _emlx_path()

    # ------------------------------------------------------------------ #
    # per-worker state                                                   #
    # ------------------------------------------------------------------ #

    def _slot(self) -> "_WorkerSlot":
        """This thread's slot, opened on first use.

        Tool handlers run on anyio's worker pool, whose threads come and
        go (idle workers are pruned after 10 s; a busy pool spawns new
        ones). sqlite3 connections are bound to the thread that opened
        them, so a single cached connection breaks the first time a
        call lands on a different worker — "SQLite objects created in a
        thread can only be used in that same thread" — and keeps
        failing for as long as the pool keeps serving calls off the
        creator thread, which can persist after idle-worker pruning.
        One connection per worker
        removes the affinity problem without a lock: the file is opened
        mode=ro and SQLite serves concurrent readers natively.

        The slot, not the bare connection, lives in the thread-local: a
        sqlite3.Connection carries reference cycles, so dropping the
        thread-local reference alone would leave its file descriptor to
        the cyclic collector — a retired worker's handle could linger
        indefinitely (and pile up under a low fd limit). The slot is
        cycle-free and closes the connection in __del__ the moment the
        thread's local storage is torn down. The slot also carries the
        per-request search stash, so two workers' searches never read
        each other's index report.
        """
        slot = getattr(self._local, "slot", None)
        if slot is None:
            # check_same_thread=False ONLY so teardown may close it from
            # another thread (the source released while this worker is
            # idle); it is still private to this worker by construction.
            slot = _WorkerSlot(_connect_readonly(
                self._index, check_same_thread=False))
            self._local.slot = slot
        return slot

    @property
    def _conn(self) -> sqlite3.Connection:
        """Read-only Envelope Index connection, one per thread."""
        return self._slot().conn

    def _tuples(self, sql: str, args: tuple) -> sqlite3.Cursor:
        """Run a query whose rows are unpacked, not read by name."""
        cursor = self._conn.cursor()
        cursor.row_factory = None
        return cursor.execute(sql, args)

    @property
    def _last_fts(self) -> dict | None:
        """Stash from this thread's latest search() — per worker, since
        the application reads it right after search() on the same
        thread and a neighbouring worker's search must not overwrite it."""
        return self._slot().last_fts

    @_last_fts.setter
    def _last_fts(self, report: dict | None) -> None:
        self._slot().last_fts = report

    # ------------------------------------------------------------------ #
    # schema probing                                                     #
    # ------------------------------------------------------------------ #

    def _probe_columns(self) -> dict[str, set[str]]:
        """Return {table_name: {column_names}} for the tables we touch.

        Apple's schema drifts across macOS versions; we never SELECT * and we
        check before referencing a column.
        """
        wanted = (
            "messages",
            "subjects",
            "addresses",
            "mailboxes",
            "recipients",
            "attachments",
            "summaries",
            "conversations",
            "message_global_data",
        )
        out: dict[str, set[str]] = {}
        cur = self._conn.cursor()
        for table in wanted:
            try:
                rows = cur.execute(f"PRAGMA table_info({table})").fetchall()
            except sqlite3.DatabaseError:
                out[table] = set()
                continue
            out[table] = {r[1] for r in rows}
        return out

    def _have(self, table: str, column: str) -> bool:
        return column in self._columns.get(table, set())

    # ------------------------------------------------------------------ #
    # FTS body index hook (read-only consumer of email_mcp.fts)          #
    # ------------------------------------------------------------------ #

    def _fts(self):
        """The body index, when usable: enabled AND already built.

        Lazy + cached. NEVER creates the db or its directory — building is
        the CLI's job (python -m email_mcp.fts --build); a machine that
        never built the index must keep a zero-trace read path. While the
        index is absent the check re-runs per call (cheap: env + stat), so
        a build made mid-session is picked up without a restart.
        """
        if self._fts_index is not None:
            return self._fts_index
        if not fts_enabled():
            return None
        from .. import fts as fts_mod  # lazy — mirrors fts's own pattern

        if not fts_mod.db_path().exists():
            return None
        self._fts_index = fts_mod.FtsIndex(mail_base=self._mail_dir)
        return self._fts_index

    def fts_status(self) -> dict | None:
        """Index-health stash from the most recent search() (None before
        any). The server layer folds this into the search_emails envelope
        via getattr — sources without an index simply lack the attribute."""
        return self._last_fts

    def _fts_report(self, idx, rowids: list[int], capped: bool) -> dict:
        """The {state, indexed, missing, backlog, hits, hits_capped,
        remedy?} dict stashed per search. `rowids` rides along under its
        own key for the server's body_match check — never in the envelope.
        `hits` counts body matches before any filter; search() fills the
        three hits_* keys so every one of them is accounted for."""
        out: dict = {
            "state": "disabled",
            "indexed": 0,
            "missing": 0,
            "errors": 0,
            "partial": 0,
            "backfilled": 0,
            "backlog": 0,
            "hits": len(rowids),
            "hits_capped": capped,
            "hits_returned": 0,
            "hits_other_pages": 0,
            "hits_dropped": {},
            "rowids": rowids,
            "local_retry_exhausted": 0,
        }
        if idx is None:
            if fts_enabled():
                out["state"] = "absent"
                out["remedy"] = "python -m email_mcp.fts --build"
            out.update(coverage_report(out))
            return out
        st = idx.status()
        out["state"] = st["state"]
        if st["state"] == "error":
            out["error"] = st.get("error")
            out.update(coverage_report(st))
            return out
        out["indexed"] = st["docs"]["indexed"]
        out["missing"] = st["docs"]["missing"]
        out["errors"] = st["docs"]["error"]
        out["local_retry_exhausted"] = st["docs"].get("local_retry_exhausted", 0)
        # Bodies Mail never downloaded (headers-only partials) are a
        # coverage hole exactly like missing files — reporting only
        # `missing` let a 15k-doc gap read as full coverage (first-user
        # body-gap report, 2026-08-06). `backfilled` counts the docs the
        # Graph lane has already recovered into that coverage.
        out["partial"] = st["docs"]["partial"]
        out["backfilled"] = st["docs"].get("backfilled", 0)
        out["backlog"] = self._fts_backlog(st["last_rowid"])
        out["recovery"] = st.get("recovery", {})
        out["cleanup"] = st.get("cleanup", {})
        out.update(coverage_report({**st, "backlog": out["backlog"]}))
        if out["remedies"]:
            out["remedy"] = " ".join(item["action"] for item in out["remedies"])
        return out

    def _fts_backlog(self, hwm: int) -> int:
        """Envelope rows the crawler has not scanned yet (ROWID > hwm)."""
        deleted = "AND deleted = 0" if self._have("messages", "deleted") else ""
        row = self._conn.execute(
            f"SELECT COUNT(*) AS c FROM messages WHERE ROWID > ? {deleted}",
            (hwm,),
        ).fetchone()
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------ #
    # unified-inbox helpers                                              #
    # ------------------------------------------------------------------ #

    # URL-path tails that Mail.app treats as "Inbox" in the All Inboxes view.
    # `All%20Mail` is included because Gmail accounts in Mail.app store
    # everything in [Gmail]/All Mail and surface the Inbox-labeled subset via
    # the unified view — there is no separate IMAP folder for the label.
    _INBOX_TAILS = frozenset({"Inbox", "INBOX", "All%20Mail"})

    def _inbox_equivalent_ids(self) -> list[int]:
        """Mailbox ROWIDs that participate in the All Inboxes unified view."""
        rows = self._conn.execute(
            "SELECT ROWID, url FROM mailboxes WHERE url IS NOT NULL"
        ).fetchall()
        out: list[int] = []
        for r in rows:
            tail = r["url"].rsplit("/", 1)[-1]
            if tail in self._INBOX_TAILS:
                out.append(r["ROWID"])
        return out

    # URL-path tails of per-account Trash mailboxes: "Trash" (local accounts,
    # Gmail's [Gmail]/Trash), "Deleted%20Messages" (IMAP), "Deleted%20Items"
    # (Exchange), "Bin" (Gmail in non-US locales).
    _TRASH_TAILS = frozenset(
        {"Trash", "Deleted%20Messages", "Deleted%20Items", "Bin"}
    )

    def _trash_mailbox_ids(self) -> list[int]:
        """Mailbox ROWIDs of every account's Trash. Trashed mail keeps
        deleted=0 (that column is Apple's purge flag, not membership) and
        reappears here under a fresh ROWID — Trash membership is what marks
        a message as trashed."""
        rows = self._conn.execute(
            "SELECT ROWID, url FROM mailboxes WHERE url IS NOT NULL"
        ).fetchall()
        return [
            r["ROWID"] for r in rows
            if r["url"].rsplit("/", 1)[-1] in self._TRASH_TAILS
        ]

    def _local_archive_ids(self) -> list[int]:
        """Mailbox ROWIDs for local-only folders that Mail.app rules file
        messages into (SaneBox-style, mailing-list folders, etc.).

        A message that appears in BOTH an inbox-equivalent folder AND one
        of these local folders has been auto-filed out of the inbox view —
        Mail.app hides it from All Inboxes. We mirror that behaviour.

        Local mailboxes named Inbox/INBOX/Outbox/Drafts are NOT archives;
        they are primary stores (rare but legal — see test fixture)."""
        rows = self._conn.execute(
            "SELECT ROWID, url FROM mailboxes "
            "WHERE url IS NOT NULL AND url LIKE 'local://%'"
        ).fetchall()
        primary = {"Inbox", "INBOX", "Outbox", "Drafts", "Sent", "Trash"}
        return [
            r["ROWID"] for r in rows
            if r["url"].rsplit("/", 1)[-1] not in primary
        ]

    # ------------------------------------------------------------------ #
    # row → EmailRef                                                     #
    # ------------------------------------------------------------------ #

    def _refs(self, rows: list[tuple],
              conversation: int | None = None) -> list[EmailRef]:
        """EmailRefs for _base_select rows, whose column order this
        unpacks. `conversation` when the rows are all of one: their
        recipients are then found by it, not by a list of messages."""
        recipients: dict[int, tuple[list[str], list[str]]] = {
            row[0]: ([], []) for row in rows}
        found = (
            self._tuples(_RECIPIENTS_OF_LIST, (json.dumps(list(recipients)),))
            if conversation is None else
            self._tuples(_RECIPIENTS_OF_CONVERSATION, (conversation,)))
        for message, kind, address, name in found:
            # A message can join the conversation between the two reads.
            if kind == _RECIPIENT_BCC or message not in recipients:
                continue
            # _RECIPIENT_TO and anything else (defensive default) is a To.
            recipients[message][kind == _RECIPIENT_CC].append(
                mailbox(name, address))
        out = []
        for (rowid, subject, sender_addr, sender_name, date_unix, mbox_url,
             read, has_attachment, conversation_id, snippet) in rows:
            to_list, cc_list = recipients[rowid]
            out.append(EmailRef(
                id=str(rowid),
                subject=subject or "",
                from_addr=mailbox(sender_name, sender_addr),
                to=to_list,
                cc=cc_list,
                date=datetime.fromtimestamp(date_unix or 0, timezone.utc),
                mailbox=mailbox_name(mbox_url) if mbox_url else "",
                account=account_label(mbox_url) if mbox_url else "",
                snippet=snippet or "",
                unread=not read,
                has_attachment=bool(has_attachment),
                thread_id=str(conversation_id) if conversation_id else "",
            ))
        return out

    # ------------------------------------------------------------------ #
    # base SQL builders                                                  #
    # ------------------------------------------------------------------ #

    # The rows a read can list: a message without its subject or mailbox
    # record is not one of them.
    _BASE_FROM = """
              FROM messages m
              JOIN subjects s ON s.ROWID = m.subject
              LEFT JOIN addresses a ON a.ROWID = m.sender
              JOIN mailboxes mb ON mb.ROWID = m.mailbox
    """

    @functools.cached_property
    def _base_select(self) -> str:
        # `summary` column (linked to summaries table) gives a free snippet.
        snippet_sql = (
            "(SELECT summary FROM summaries WHERE ROWID = m.summary)"
            if self._have("messages", "summary") and self._have("summaries", "summary")
            else "''"
        )
        date_col = "date_sent" if self._have("messages", "date_sent") else "date_received"
        conv_col = "conversation_id" if self._have("messages", "conversation_id") else "0"
        return f"""
            SELECT
                m.ROWID AS rowid,
                s.subject AS subject,
                a.address AS sender_addr,
                a.comment AS sender_name,
                m.{date_col} AS date_unix,
                mb.url AS mailbox_url,
                m.read AS read,
                EXISTS(SELECT 1 FROM attachments at WHERE at.message = m.ROWID) AS has_attachment,
                m.{conv_col} AS conversation_id,
                {snippet_sql} AS snippet
        """ + self._BASE_FROM

    @functools.cached_property
    def _select_conversation(self) -> str:
        return self._base_select + " WHERE m.conversation_id = ?"

    # ------------------------------------------------------------------ #
    # EmailSource methods                                                #
    # ------------------------------------------------------------------ #

    def mailboxes(self) -> list[Mailbox]:
        # total_count is the account's server-side number; local_count is
        # the rows a read can actually serve. Gmail-style stores advertise
        # thousands for label mailboxes (INBOX, [Gmail]/Sent Mail, …)
        # whose local copies live only under [Gmail]/All Mail — both
        # numbers are true, so both are reported (field evidence,
        # 2026-08-01: the gap read as tool failure until named).
        deleted = "AND m.deleted = 0" if self._have("messages", "deleted") else ""
        rows = self._conn.execute(
            f"""
            SELECT mb.url AS url, mb.total_count AS total_count,
                   mb.unread_count AS unread_count,
                   (SELECT COUNT(*) FROM messages m
                     WHERE m.mailbox = mb.ROWID {deleted}) AS local_count
              FROM mailboxes mb
             ORDER BY mb.total_count DESC
            """
        ).fetchall()
        return [
            Mailbox(
                account=account_label(r["url"]) if r["url"] else "",
                name=mailbox_name(r["url"]) if r["url"] else "",
                path=r["url"] or "",
                total=int(r["total_count"] or 0),
                unread=int(r["unread_count"] or 0),
                local_count=int(r["local_count"] or 0),
            )
            for r in rows
            if r["url"]
        ]

    def search(self, q: SearchQuery) -> list[EmailRef]:
        # FTS body hits fold into the text match below. The inline
        # incremental pass is bounded (batch/budget) and best-effort — any
        # failure is logged and search proceeds on the index as-is.
        fts_rowids: list[int] = []
        fts_capped = False
        idx = self._fts()
        if q.query and idx is not None:
            try:
                idx.incremental(max_docs=fts_inline_batch(),
                                budget=fts_inline_budget())
            except Exception as e:
                get_logger().warning("fts: inline incremental failed: %s", e)
            cap = fts_max_hits()
            fts_rowids = idx.rowids_matching(q.query, cap)
            fts_capped = len(fts_rowids) >= cap
        report = self._fts_report(idx, fts_rowids, fts_capped)
        self._last_fts = report

        filters = self._search_filters(q)
        text = _TextMatch(_like_escape(q.query), fts_rowids) if q.query else None
        rowids = self._newest(
            [f for f in filters if f[0] not in self._PER_MESSAGE],
            [f for f in filters if f[0] in self._PER_MESSAGE],
            max(1, int(q.limit)), max(0, int(q.offset)), text)
        if fts_rowids:
            report.update(self._account_hits(
                fts_rowids, set(rowids), filters))
        return self._load(rowids)

    # ------------------------------------------------------------------ #
    # newest-first selection                                             #
    # ------------------------------------------------------------------ #

    # Filters that look something up for every message they are asked about.
    # The others read only the message's own row.
    _PER_MESSAGE = frozenset({"has_attachment", "to_addr", "archived"})
    # Filters that can leave most of the store in place. Any other can be
    # answered from an index.
    _BROAD = frozenset({"deleted", "after", "before", "trash"})
    # About how many of the newest messages are tried before the whole store.
    _WINDOW = 4000
    # Up to this many rows, looking up each message's text costs less than
    # searching every text (measured on a store of 263,000 messages).
    _FEW = 60000

    def _newest(
            self, row_filters: list[tuple[str, str, list]],
            message_filters: list[tuple[str, str, list]],
            limit: int, offset: int, text: "_TextMatch | None" = None,
    ) -> list[int]:
        """ROWIDs of one page, newest first, of the messages that pass every
        filter and the text match.

        Mail has no index on the date a listing is ordered by, and looking
        up the text of the whole store is most of a search's work. Every
        route below gives the same page. They differ in where they start,
        and the first that starts from few rows is taken: the messages a
        filter leaves, the newest messages, the recipients, the texts."""
        checks = list(message_filters)
        if text:
            checks.append(text.per_message(self._snippets))
        everything = [*row_filters, *checks]

        def page(filters: list, scan: str = "NOT INDEXED") -> list[int]:
            # NOT INDEXED leaves the store in its own order, or the ROWIDs
            # a filter lists: the planner knows no sizes, and the index it
            # would pick (on `deleted`, on a common sender) is a detour.
            where, args = _all_of(filters)
            base = self._BASE_FROM.replace("messages m", f"messages m {scan}", 1)
            return [int(r[0]) for r in self._conn.execute(
                f"SELECT m.ROWID {base} WHERE {where} "
                f"ORDER BY m.{self._date_col} DESC, m.ROWID DESC "
                "LIMIT ? OFFSET ?", [*args, limit, offset])]

        for reason, clause, args in row_filters:
            if reason in self._BROAD:
                continue
            if reason == "unread_only" and self._have("messages", "deleted"):
                clause += " AND m.deleted = 0"  # Mail's index on unread mail
            if self._few(f"SELECT 1 FROM messages m WHERE {clause}", args):
                # The plus keeps the planner off the index on `deleted`.
                return page([
                    (name, "+" + test if name == "deleted"
                     and reason != "unread_only" else test, values)
                    for name, test, values in everything], "")

        # Whatever matches since some date precedes every match before it, so
        # a page filled from there is final.
        dates = {reason: args[0] for reason, _, args in row_filters
                 if reason in ("after", "before")}
        since = self._window_start(
            max(self._WINDOW, 2 * (offset + limit)), dates.get("before"))
        if since is not None:
            window = ("window", f"m.{self._date_col} >= ?", [since])
            found = page([window, *everything])
            if len(found) == limit or dates.get("after", since - 1) >= since:
                return found
        if dates and self._few(
                "SELECT 1 FROM messages WHERE date_received >= ? "
                "AND date_received < ?",
                [dates.get("after", 0), dates.get("before", 1 << 62)]):
            return page(everything)

        to_args = next((args for reason, _, args in message_filters
                        if reason == "to_addr"), None)
        if to_args and self._few(
                "SELECT 1 FROM recipients "
                f"WHERE address IN ({_ADDRESSES_LIKE})", to_args):
            return page([
                ("to_addr", "m.ROWID IN (SELECT message FROM recipients "
                 f"WHERE address IN ({_ADDRESSES_LIKE}))", to_args),
                *(f for f in everything if f[0] != "to_addr")])
        if text:
            return page([*row_filters, *message_filters,
                         text.from_text(self._snippets)])
        return page(everything)

    def _few(self, select: str, args: list) -> bool:
        """Whether a query has at most _FEW rows. It stops counting there,
        so ask about one indexed filter: a second would be read past."""
        return self._conn.execute(
            f"SELECT COUNT(*) FROM ({select} LIMIT ?)",
            [*args, self._FEW + 1]).fetchone()[0] <= self._FEW

    def _window_start(self, size: int, before: int | None) -> int | None:
        """A date with about `size` messages between it and `before` (or
        now), None when there are fewer. Read off the received date, which
        Mail does index: it only sizes the window, the sent date decides."""
        row = self._conn.execute(
            "SELECT date_received FROM messages "
            + ("WHERE date_received < ? " if before is not None else "")
            + "ORDER BY date_received DESC LIMIT 1 OFFSET ?",
            (size,) if before is None else (before, size)).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def _load(self, rowids: list[int]) -> list[EmailRef]:
        """The listed messages' refs, in the order given."""
        rows = {row[0]: row for row in self._tuples(
            self._base_select
            + " WHERE m.ROWID IN (SELECT value FROM json_each(?))",
            (json.dumps(rowids),))}
        return self._refs([rows[rowid] for rowid in rowids if rowid in rows])

    @property
    def _date_col(self) -> str:
        return ("date_sent" if self._have("messages", "date_sent")
                else "date_received")

    @property
    def _snippets(self) -> bool:
        return (self._have("messages", "summary")
                and self._have("summaries", "summary"))

    def _mailbox_ids_like(self, pattern: str) -> str:
        """The mailboxes whose url matches, as an SQL list of ROWIDs."""
        return ",".join(str(int(r[0])) for r in self._conn.execute(
            "SELECT ROWID FROM mailboxes WHERE url LIKE ?", (pattern,)))

    def _search_filters(self, q: SearchQuery) -> list[tuple[str, str, list]]:
        """search()'s AND filters as (reason, SQL clause, params), cheapest
        first: row columns, then joined columns, then subqueries. A reason
        is the SearchQuery field the clause enforces, or `deleted` (Apple's
        purge flag) and `trash` (delete planning). search() ANDs the
        clauses; _account_hits() runs the same clauses in this order and
        names a dropped body hit by the first one it fails."""
        out: list[tuple[str, str, list]] = []
        if self._have("messages", "deleted"):
            out.append(("deleted", "m.deleted = 0", []))

        date_col = "date_sent" if self._have("messages", "date_sent") else "date_received"
        if q.after:
            out.append(("after", f"m.{date_col} >= ?",
                        [int(q.after.timestamp())]))
        if q.before:
            out.append(("before", f"m.{date_col} < ?",
                        [int(q.before.timestamp())]))

        if q.unread_only:
            out.append(("unread_only", "m.read = 0", []))

        if q.exclude_trash:
            trash_ids = self._trash_mailbox_ids()
            if trash_ids:
                out.append((
                    "trash",
                    f"m.mailbox NOT IN ({','.join('?' * len(trash_ids))})",
                    list(trash_ids),
                ))

        if q.mailbox:
            ids = self._mailbox_ids_like(f"%/{urllib.parse.quote(q.mailbox)}%")
            out.append(("mailbox", f"m.mailbox IN ({ids})", []))

        if q.account:
            ids = self._mailbox_ids_like(f"%//{q.account}/%")
            out.append(("account", f"m.mailbox IN ({ids})", []))

        if q.from_addr:
            if q.from_exact:
                out.append((
                    "from_addr",
                    "m.sender IN (SELECT ROWID FROM addresses "
                    "WHERE address = ? COLLATE NOCASE)",
                    [q.from_addr]))
            else:
                esc = _like_escape(q.from_addr)
                out.append((
                    "from_addr",
                    f"m.sender IN ({_ADDRESSES_LIKE})",
                    [f"%{esc}%", f"%{esc}%"],
                ))

        if q.has_attachment is True:
            out.append(("has_attachment",
                        "EXISTS(SELECT 1 FROM attachments at2 WHERE at2.message = m.ROWID)",
                        []))
        elif q.has_attachment is False:
            out.append(("has_attachment",
                        "NOT EXISTS(SELECT 1 FROM attachments at2 WHERE at2.message = m.ROWID)",
                        []))

        if q.to_addr:
            esc = _like_escape(q.to_addr)
            out.append((
                "to_addr",
                "EXISTS(SELECT 1 FROM recipients r2 WHERE r2.message = m.ROWID "
                f"AND r2.address IN ({_ADDRESSES_LIKE}))",
                [f"%{esc}%", f"%{esc}%"],
            ))
        return out

    def _account_hits(self, rowids: list[int], page: set[int],
                      filters: list[tuple[str, str, list]]) -> dict:
        """Where every body hit went, so the counts sum to `hits`: on this
        page, on another page (it passes every filter), or dropped for one
        named reason: the first filter it fails, `incomplete_row` (Mail's
        row lacks its subject or mailbox record), `not_in_mail` (Mail no
        longer holds the row: moved or deleted since its body was indexed,
        until reconcile prunes it) or `unclassified` (the check itself
        failed; logged). A hit is never dropped for its body: results carry
        Mail's envelope fields only, and a hit's body is in the index."""
        rest = [rowid for rowid in rowids if rowid not in page]
        other_pages = 0
        dropped: Counter[str] = Counter()
        try:
            failed, present = (self._first_failed_filter(rest, filters)
                               if rest else ({}, set()))
        except sqlite3.Error as e:
            get_logger().warning("search: body-hit accounting failed: %s", e)
            dropped["unclassified"] = len(rest)
        else:
            for rowid in rest:
                if rowid not in failed:
                    dropped["incomplete_row" if rowid in present
                            else "not_in_mail"] += 1
                elif failed[rowid] < 0:
                    other_pages += 1
                else:
                    dropped[filters[failed[rowid]][0]] += 1
        order = ("not_in_mail", "incomplete_row",
                 *(reason for reason, _, _ in filters), "unclassified")
        return {
            "hits_returned": len(rowids) - len(rest),
            "hits_other_pages": other_pages,
            "hits_dropped": {reason: dropped[reason]
                             for reason in dict.fromkeys(order)
                             if dropped[reason]},
        }

    def _first_failed_filter(
            self, rowids: list[int], filters: list[tuple[str, str, list]],
    ) -> tuple[dict[int, int], set[int]]:
        """({rowid: index of the first filter it fails, -1 for none} for the
        hits a read can list, {hits whose message row exists at all}). The
        clauses run verbatim over search()'s joins, nested so each row
        stops at its first failure; NULL fails, as it does in a WHERE."""
        verdict = "-1"
        for i in range(len(filters) - 1, -1, -1):
            verdict = f"CASE WHEN ({filters[i][1]}) THEN {verdict} ELSE {i} END"
        args = [arg for _, _, clause_args in filters for arg in clause_args]
        marks = ",".join("?" * len(rowids))
        failed = {int(row[0]): int(row[1]) for row in self._conn.execute(
            f"SELECT m.ROWID, {verdict} {self._BASE_FROM} "
            f"WHERE m.ROWID IN ({marks})", args + rowids)}
        unlisted = [rowid for rowid in rowids if rowid not in failed]
        present: set[int] = set()
        if unlisted:
            present = {int(row[0]) for row in self._conn.execute(
                f"SELECT ROWID FROM messages WHERE ROWID IN "
                f"({','.join('?' * len(unlisted))})", unlisted)}
        return failed, present

    def recent(
        self,
        mailbox: str | None,
        account: str | None,
        limit: int,
    ) -> list[EmailRef]:
        limit = max(1, int(limit))
        # Scoped call → search's per-mailbox semantics, without the index
        # report only a search needs.
        if mailbox or account:
            return self._load(self._newest(self._search_filters(
                SearchQuery(mailbox=mailbox, account=account)), [], limit, 0))

        # Unscoped → return Mail.app's "All Inboxes" unified view: union of
        # native Inbox folders + Gmail All Mail, minus messages auto-filed
        # into a local archive folder by Mail.app rules (see
        # _local_archive_ids docstring).
        inbox_ids = self._inbox_equivalent_ids()
        if not inbox_ids:
            return []
        local_ids = self._local_archive_ids()
        row_filters = [
            ("mailbox", f"m.mailbox IN ({','.join('?' * len(inbox_ids))})",
             list(inbox_ids))]
        if self._have("messages", "deleted"):
            row_filters.append(("deleted", "m.deleted = 0", []))
        message_filters = []
        if local_ids and self._have("messages", "global_message_id"):
            message_filters.append((
                "archived",
                "NOT EXISTS (SELECT 1 FROM messages m2"
                " WHERE m2.global_message_id = m.global_message_id"
                f" AND m2.mailbox IN ({','.join('?' * len(local_ids))}))",
                list(local_ids)))
        return self._load(self._newest(row_filters, message_filters, limit, 0))

    def thread(self, thread_id: str) -> list[EmailRef]:
        try:
            tid = int(thread_id)
        except ValueError:
            return []
        if not self._have("messages", "conversation_id"):
            return []
        rows = self._tuples(self._select_conversation, (tid,)).fetchall()
        rows.sort(key=lambda row: (row[_DATE] or 0, row[0]))
        return self._refs(rows, tid)

    def get(self, id: str) -> Email:
        try:
            rowid = int(id)
        except ValueError as e:
            raise ValueError(f"invalid message id {id!r}") from e

        cur = self._conn.cursor()
        sql = self._base_select + " WHERE m.ROWID = ?"
        row = cur.execute(sql, (rowid,)).fetchone()
        if row is None:
            raise LookupError(f"message {rowid} not found in Envelope Index")
        ref = self._refs([row])[0]
        mailbox_url = row["mailbox_url"] or ""
        flagged = bool(
            cur.execute("SELECT flagged FROM messages WHERE ROWID = ?", (rowid,)).fetchone()[0]
        ) if self._have("messages", "flagged") else False

        try:
            emlx_path = self._emlx_path(mailbox_url, rowid)
        except FileNotFoundError:
            emlx_path = None
        partial = emlx_path is not None and emlx_path.name.endswith(".partial.emlx")

        body_text = ""
        body_html = ""
        body_source: str | None = None
        headers: dict[str, str] = {}
        attachments: list[AttachmentRef] = []

        if emlx_path is not None:
            parsed = _parse_emlx(emlx_path, max_body_bytes())
            headers = parsed["headers"]
            body_text = parsed["body_text"]
            body_html = parsed["body_html"]
            if partial:
                # The partial file declares its attachments but holds none
                # of their bytes. Mail keeps the ones it has fetched as
                # files beside it: list those, as a complete message would,
                # with the size of Mail's copy.
                fetched = _partial_attachments(emlx_path, rowid)
                attachments = [
                    AttachmentRef(
                        name=a.name,
                        mime=a.mime,
                        size=fetched[a.attachment_id][1],
                        attachment_id=a.attachment_id,
                    )
                    for a in parsed["attachments"]
                    if a.attachment_id in fetched
                ]
            else:
                attachments = parsed["attachments"]
        else:
            headers = {
                "Subject": ref.subject,
                "From": ref.from_addr,
                "Date": ref.date.isoformat(),
            }
            body_text = ref.snippet

        if emlx_path is None or partial:
            body_text = body_text or ref.snippet
            idx = self._fts()
            if idx is not None:
                try:
                    filled = idx.backfilled_text(rowid)
                except Exception:  # index trouble must not break reads
                    filled = None
                if filled:
                    body_text = filled
                    body_html = ""
                    body_source = "server_backfill"

        flags = {"read": not ref.unread, "flagged": flagged}
        return Email(
            ref=ref,
            headers=headers,
            body_text=body_text,
            body_html=body_html,
            attachments=attachments,
            flags=flags,
            body_source=body_source,
        )

    def _emlx_path(self, mailbox_url: str, rowid: int) -> Path | None:
        """The message's file. A mailbox's folder is looked up once, and
        again whenever the message is not under the remembered one."""
        known = self._data_dirs.get(mailbox_url)
        if known is not None:
            path = find_emlx_path(known, rowid)
            if path is not None:
                return path
        found = mailbox_data_dir(self._mail_dir, mailbox_url)
        self._data_dirs[mailbox_url] = found
        return find_emlx_path(found, rowid)

    def attachment(self, id: str, attachment_id: str) -> AttachmentBlob:
        try:
            rowid = int(id)
        except ValueError as e:
            raise ValueError(f"invalid message id {id!r}") from e

        cur = self._conn.cursor()
        row = cur.execute(
            "SELECT mb.url FROM messages m JOIN mailboxes mb ON mb.ROWID = m.mailbox WHERE m.ROWID = ?",
            (rowid,),
        ).fetchone()
        if row is None:
            raise LookupError(f"message {rowid} not found")
        emlx_path = self._emlx_path(row["url"] or "", rowid)
        if emlx_path is None:
            raise FileNotFoundError(f"no local .emlx for message {rowid}")

        if emlx_path.name.endswith(".partial.emlx"):
            # A partly downloaded message: the .emlx declares the attachment
            # but its bytes are in the file Mail keeps beside it. Both are
            # found by lookup, so the id never becomes part of a path.
            declared = _parse_emlx_parts(emlx_path)
            if attachment_id not in declared:
                raise LookupError(
                    f"attachment {attachment_id!r} not found in message {rowid}"
                )
            fetched = _partial_attachments(emlx_path, rowid)
            if attachment_id not in fetched:
                raise LookupError(
                    f"attachment {attachment_id!r} of message {rowid} is not "
                    "downloaded: Mail holds only part of this message, open "
                    "it in Mail to fetch the rest"
                )
            try:
                fd = os.open(fetched[attachment_id][0],
                             os.O_RDONLY | os.O_NOFOLLOW)
            except OSError as e:  # gone, or replaced, since the listing
                raise LookupError(
                    f"attachment {attachment_id!r} not found in message {rowid}"
                ) from e
            with os.fdopen(fd, "rb") as f:
                payload = f.read()
            part = {"bytes": payload,
                    "name": declared[attachment_id]["name"],
                    "mime": declared[attachment_id]["mime"]}
        else:
            parsed_parts = _parse_emlx_parts(emlx_path)
            if attachment_id not in parsed_parts:
                raise LookupError(
                    f"attachment {attachment_id!r} not found in message {rowid}"
                )
            part = parsed_parts[attachment_id]

        # Persist bytes to a stable tmp path keyed by content hash + name.
        digest = hashlib.sha1()
        digest.update(part["bytes"])
        digest.update(part["name"].encode("utf-8"))
        base = attach_dir() / f"{rowid}-{digest.hexdigest()[:12]}"
        base.mkdir(parents=True, exist_ok=True)
        # The sender's filename is display metadata (AttachmentBlob.name);
        # on disk the name is generated, so no MIME filename can name a
        # path. O_NOFOLLOW: a symlink planted at the target is refused by
        # the kernel (ELOOP) instead of written through.
        out = base / _local_name(part["name"])
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(part["bytes"])
        return AttachmentBlob(
            name=part["name"],
            mime=part["mime"],
            size=len(part["bytes"]),
            path=str(out),
        )

    # ------------------------------------------------------------------ #
    # freshness probe (used by refresh_mail to detect before/after delta) #
    # ------------------------------------------------------------------ #

    def freshness_snapshot(self) -> dict:
        """Cheap probe of the Envelope Index — newest message + total count.

        Returns a dict shaped for JSON: {total, newest_date, newest_subject,
        newest_from}. `newest_date` is an ISO-8601 string in UTC, or None
        if the DB has no messages.

        Opens a fresh read-only connection so the result reflects the
        latest committed snapshot — important after `refresh_mail` because
        Mail.app's writer commits new rows on a different connection.
        """
        index = self._mail_dir / "MailData" / "Envelope Index"
        conn = _connect_readonly(index)
        try:
            date_col = "date_sent" if self._have("messages", "date_sent") else "date_received"
            deleted = "WHERE m.deleted = 0" if self._have("messages", "deleted") else ""
            total_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM messages m {deleted}"
            ).fetchone()
            total = int(total_row["c"]) if total_row else 0
            newest = conn.execute(
                f"""
                SELECT m.{date_col} AS ts,
                       s.subject AS subject,
                       a.address AS addr,
                       a.comment AS name
                  FROM messages m
                  JOIN subjects s ON s.ROWID = m.subject
                  LEFT JOIN addresses a ON a.ROWID = m.sender
                  {deleted}
                  ORDER BY m.{date_col} DESC
                  LIMIT 1
                """
            ).fetchone()
        finally:
            conn.close()

        if newest is None or not newest["ts"]:
            return {
                "total": total,
                "newest_date": None,
                "newest_subject": None,
                "newest_from": None,
            }

        ts = datetime.fromtimestamp(int(newest["ts"]), tz=timezone.utc)
        from_addr = mailbox(newest["name"], newest["addr"])
        return {
            "total": total,
            "newest_date": ts.isoformat(),
            "newest_subject": newest["subject"] or "",
            "newest_from": from_addr,
        }

    # ------------------------------------------------------------------ #
    # triage helpers (read-only; off the EmailSource Protocol)           #
    # ------------------------------------------------------------------ #

    def triage_snapshot(self, rowids: list[int]) -> dict[int, dict]:
        """Per-message state for triage plan/verify, on a FRESH read-only
        connection (freshness_snapshot pattern — verify must see Mail's
        latest commit, not this instance's cached WAL snapshot).

        A missing rowid is simply absent from the result — that absence IS
        the "row gone" signal the move/delete verifier relies on. The
        Envelope Index is never opened writable.
        """
        if not rowids:
            return {}
        have_color = self._have("messages", "flag_color")
        have_gmid = self._have("messages", "global_message_id")
        have_mgd = self._have("message_global_data", "message_id_header")
        gmid_col = "m.global_message_id" if have_gmid else "NULL"
        color_col = "COALESCE(m.flag_color, -1)" if have_color else "-1"
        mid_join = (
            "LEFT JOIN message_global_data g ON g.ROWID = m.global_message_id"
            if (have_gmid and have_mgd) else ""
        )
        mid_col = "g.message_id_header" if (have_gmid and have_mgd) else "NULL"
        marks = ",".join("?" * len(rowids))
        index = self._mail_dir / "MailData" / "Envelope Index"
        conn = _connect_readonly(index)
        try:
            rows = conn.execute(
                f"""
                SELECT m.ROWID AS rowid, m.mailbox AS mailbox_rowid,
                       mb.url AS mailbox_url,
                       m.read AS read, m.flagged AS flagged,
                       {color_col} AS flag_color, m.deleted AS deleted,
                       {gmid_col} AS gmid, {mid_col} AS mid_header
                  FROM messages m
                  JOIN mailboxes mb ON mb.ROWID = m.mailbox
                  {mid_join}
                 WHERE m.ROWID IN ({marks})
                """,
                rowids,
            ).fetchall()
        finally:
            conn.close()
        out: dict[int, dict] = {}
        for r in rows:
            mid = (r["mid_header"] or "").strip().strip("<>")
            out[int(r["rowid"])] = {
                "mailbox_rowid": int(r["mailbox_rowid"]),
                "mailbox_url": r["mailbox_url"] or "",
                "read": int(r["read"]),
                "flagged": int(r["flagged"]),
                "flag_color": int(r["flag_color"]),
                "deleted": int(r["deleted"]),
                "gmid": int(r["gmid"]) if r["gmid"] is not None else None,
                "mid_header": mid,
            }
        return out

    def resolve_mailbox(self, account: str, name: str) -> tuple[int, str] | None:
        """(mailbox ROWID, url) for an exact decoded (account, slash-path)
        match — deliberately NOT search()'s LIKE heuristics. Fresh read-only
        connection: mailbox_create polls this for a just-created box."""
        index = self._mail_dir / "MailData" / "Envelope Index"
        conn = _connect_readonly(index)
        try:
            rows = conn.execute("SELECT ROWID, url FROM mailboxes").fetchall()
        finally:
            conn.close()
        for r in rows:
            url = r["url"] or ""
            if account_label(url) == account and mailbox_name(url) == name:
                return int(r["ROWID"]), url
        return None

    def locate_by_gmid(self, gmid: int, mailbox_rowid: int) -> int | None:
        """Move-verification outcome (b): find the reinserted row for a
        moved message in the target mailbox (fresh read-only connection)."""
        index = self._mail_dir / "MailData" / "Envelope Index"
        conn = _connect_readonly(index)
        try:
            row = conn.execute(
                "SELECT ROWID FROM messages WHERE global_message_id = ? "
                "AND mailbox = ? AND deleted = 0 LIMIT 1",
                (gmid, mailbox_rowid),
            ).fetchone()
        finally:
            conn.close()
        return int(row["ROWID"]) if row else None


# ---------------------------------------------------------------------- #
# helpers                                                                #
# ---------------------------------------------------------------------- #


def _like_escape(s: str) -> str:
    """Escape `%`, `_`, and `\\` for SQL LIKE patterns using `ESCAPE '\\'`."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _read_emlx_bytes(path: Path) -> bytes:
    """Strip Mail.app's byte-count prefix + plist suffix, return RFC 822 bytes."""
    data = path.read_bytes()
    nl = data.find(b"\n")
    if nl < 0:
        # Not an .emlx (no length prefix) — treat whole file as message.
        return data
    try:
        count = int(data[:nl].strip())
    except ValueError:
        return data
    start = nl + 1
    end = start + count
    if end > len(data):
        end = len(data)
    return data[start:end]


def _decode_part_text(part: email.message.Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, AttributeError):
        return payload.decode("utf-8", errors="replace")


class _ReadPolicy(email.policy.EmailPolicy):
    """The default policy, parsing each MIME header value once. The
    standard library parses Content-Type and its neighbours again on every
    question about a part, several times per part. The header it returns is
    immutable, so one parse serves them all."""

    def header_fetch_parse(self, name, value):
        if name.lower() in _REPEATED_HEADERS and not hasattr(value, "name"):
            return _repeated_header(name, value)
        return super().header_fetch_parse(name, value)


# The headers whose few values recur, within a message and between them.
_REPEATED_HEADERS = frozenset({
    "content-type", "content-disposition", "content-transfer-encoding",
    "mime-version"})
_READ_POLICY = _ReadPolicy()


@functools.lru_cache(maxsize=512)
def _repeated_header(name: str, value: str):
    return email.policy.default.header_fetch_parse(name, value)


# Header names the standard library parses into structure. It takes any
# other value as free text.
_STRUCTURED_HEADERS = frozenset(
    email.policy.default.header_factory.registry) - {"subject"}


# Structured values in their usual form, whose parse is known without
# running it. Anything outside these patterns goes to the parser.
_WORD = r"[A-Za-z0-9_'+=-]+"
_ADDRESS = rf"{_WORD}(?:\.{_WORD})*@{_WORD}(?:\.{_WORD})*"
_USUAL_MESSAGE_ID = re.compile(rf"<{_ADDRESS}>")
_USUAL_MAILBOX = re.compile(
    rf"""(?:(?:"([A-Za-z0-9_'+=(),.:@/-]+(?:\ [A-Za-z0-9_'+=(),.:@/-]+)*)"
            |({_WORD}(?:\ {_WORD})*))\ <({_ADDRESS})>
         |<?({_ADDRESS})>?)(?:,\s*(?=\S)|$)""", re.VERBOSE)
_USUAL_DATE = re.compile(
    r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), )?\d{1,2} "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
    r"(?:19|20)\d\d \d\d:\d\d:\d\d (?:[+-]\d{4}(?: \([A-Z]{1,5}\))?|GMT)")
_ADDRESS_HEADERS = frozenset({"from", "to", "cc", "reply-to", "sender"})


def _usual_mailboxes(value: str) -> str | None:
    """`Name <user@host>, ...` as the parser writes it back: one space
    after each comma, quotes only on the names that need them. None when
    any part has another form."""
    out, at = [], 0
    while at < len(value):
        found = _USUAL_MAILBOX.match(value, at)
        if found is None:
            return None
        quoted, name, address, bare = found.groups()
        if bare:
            if (value[found.start()] == "<") != (">" in found[0]):
                return None
            out.append(bare)
        else:
            out.append(f"{name or _quoted_if_needed(quoted)} <{address}>")
        at = found.end()
    return ", ".join(out) or None


def _quoted_if_needed(name: str) -> str:
    return name if _NAME_SPECIALS.isdisjoint(name) else f'"{name}"'


_NAME_SPECIALS = frozenset('()<>[]:;@\\,."')


def _usual_text(kind: str, value: str) -> str | None:
    """A structured header's text when its value has the usual form."""
    if kind in _ADDRESS_HEADERS:
        return _usual_mailboxes(value)
    if kind == "date" and _USUAL_DATE.fullmatch(value):
        try:
            return email.utils.format_datetime(
                email.utils.parsedate_to_datetime(value))
        except ValueError:
            return None
    if kind == "message-id" and _USUAL_MESSAGE_ID.fullmatch(value):
        return value
    return None


def _header_text(name: str, value: str) -> str:
    """str() of the parsed header, without the parse where the result is
    known: free text with no encoded word gives itself less its line breaks
    (most headers of a message, and the longest), and the usual addresses,
    dates and message ids are written as above."""
    kind = name.lower()
    if kind not in _STRUCTURED_HEADERS:
        if "=?" not in value and value.isascii():
            return value.replace("\r", "").replace("\n", "")
    elif kind not in _REPEATED_HEADERS:
        text = _usual_text(kind, value.replace("\r", "").replace("\n", ""))
        if text is not None:
            return text
    return str(_READ_POLICY.header_fetch_parse(name, value))


def _parse_emlx(path: Path, max_body: int) -> dict:
    raw = _read_emlx_bytes(path)
    msg = email.message_from_bytes(raw, policy=_READ_POLICY)

    try:
        headers = {k: _header_text(k, v) for k, v in msg.raw_items()}
    except Exception:
        # CPython's modern header parser can itself crash on hostile
        # values — measured: a truncated, never-closed Message-ID
        # ("<[54f4c5ade…", no ">") raises IndexError inside get_msg_id
        # (8 live messages, found by RC P04 2026-08-02). Rebuild
        # per-header, serving the RAW value for whatever the stdlib
        # cannot parse: a message's body must never be unreadable
        # because one header is malformed.
        headers = {}
        for k, raw_v in msg.raw_items():
            try:
                headers[k] = str(msg[k])
            except Exception:
                headers[k] = " ".join(str(raw_v).split())

    body_text_parts: list[str] = []
    body_html_parts: list[str] = []
    attachments: list[AttachmentRef] = []

    for path_id, part, att in _walk(msg):
        if att is not None:
            name, mime, payload = att
            attachments.append(
                AttachmentRef(
                    name=name,
                    mime=mime,
                    size=len(payload),
                    attachment_id=path_id,
                )
            )
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain":
            body_text_parts.append(_decode_part_text(part))
        elif ctype == "text/html":
            body_html_parts.append(_decode_part_text(part))

    body_text = "\n\n".join(s for s in body_text_parts if s)
    body_html = "\n\n".join(s for s in body_html_parts if s)
    if not body_text and body_html:
        body_text = _html_to_text(body_html)

    if max_body and len(body_text) > max_body:
        body_text = body_text[:max_body] + "\n[…body truncated…]"
    if max_body and len(body_html) > max_body:
        body_html = body_html[:max_body] + "\n<!-- body truncated -->"

    return {
        "headers": headers,
        "body_text": body_text,
        "body_html": body_html,
        "attachments": attachments,
    }


def _parse_emlx_parts(path: Path) -> dict[str, dict]:
    """Return {path_id: {bytes, name, mime}} for every attachment-like part."""
    raw = _read_emlx_bytes(path)
    msg = email.message_from_bytes(raw, policy=_READ_POLICY)
    out: dict[str, dict] = {}
    for path_id, _part, att in _walk(msg):
        if att is not None:
            name, mime, payload = att
            out[path_id] = {"bytes": payload, "name": name, "mime": mime}
    return out


def _walk(msg: email.message.Message):
    """Yield MIME leaves and decoded attachments with stable part ids."""
    n = 0
    for path_id, part, attached in walk_parts(msg):
        if not attached:
            yield path_id, part, None
            continue
        n += 1
        ctype = part.get_content_type()
        suffix = ".eml" if ctype == "message/rfc822" else ""
        name = part.get_filename() or f"attachment-{n}{suffix}"
        if ctype == "message/rfc822":
            payload = part.get_payload(0).as_bytes()
        elif part.is_multipart():
            payload = part.as_bytes()
        else:
            payload = part.get_payload(decode=True) or b""
        yield path_id or str(n), part, (name, ctype, payload)


def _partial_attachments(emlx_path: Path, rowid: int) -> dict[str, tuple[Path, int]]:
    """{part id: (file, size)} for what Mail keeps on disk of a partly
    downloaded message.

    Beside `Data/<shard>/Messages/<rowid>.partial.emlx` Mail writes each
    part it fetched to `Data/<shard>/Attachments/<rowid>/<part>/<file>`,
    where `<part>` is the MIME part number, the id a complete message uses.
    Inline images are stored there too, so the caller keeps only the parts
    the message itself declares as attachments.

    A part is listed only when its folder holds exactly one regular file,
    hidden files such as .DS_Store aside. A symlink, a second file, a
    directory (Mail stores a package such as a .key file as one) or
    anything under a symlinked folder is never served.
    """
    root = emlx_path.parent.parent / "Attachments" / str(rowid)
    out: dict[str, tuple[Path, int]] = {}
    try:
        if root.parent.is_symlink() or root.is_symlink():
            return out
        parts = list(os.scandir(root))
    except OSError:
        return out
    for part in parts:
        try:
            if not part.is_dir(follow_symlinks=False):
                continue
            entries = [entry for entry in os.scandir(part.path)
                       if not entry.name.startswith(".")]
            if len(entries) != 1 or not entries[0].is_file(follow_symlinks=False):
                continue
            size = entries[0].stat(follow_symlinks=False).st_size
        except OSError:  # removed by Mail since the listing
            continue
        out[part.name] = (Path(entries[0].path), size)
    return out


def _local_name(name: str) -> str:
    """The on-disk name for an attachment, generated from the sender's
    filename: basename only, word characters plus `.` and `-`, no leading
    dot, at most 60 characters, "attachment" when nothing survives. No
    input yields a name that resolves outside its directory."""
    base = re.sub(r"[^\w.-]+", "_", name.replace("\\", "/").rsplit("/", 1)[-1])
    return base.lstrip(".")[:60] or "attachment"
