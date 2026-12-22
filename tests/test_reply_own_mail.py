"""Replying to mail one of my own identities wrote: a follow-up goes to the
people the original was written to, never back to me (field case, 24 Nov
2026). The identities file is real, the transport is a recorder, and the
assertions read the headers and the envelope that would have left."""
from __future__ import annotations

import email
import email.policy
import sqlite3
from datetime import datetime, timezone
from email.utils import getaddresses
from types import SimpleNamespace

import pytest

from email_mcp import sender, transports
from email_mcp.domain.mail import Email, EmailRef
from email_mcp.sources.apple_mail import AppleMailSource

WORK = "me@example.com"         # [work], the file's default
PRIVATE = "me@example.org"      # [private]
SUPPORT = "support@example.org"  # [support]
ANA = "Ana Merchant <ana@shop.example.com>"
BEN = "ben@shop.example.com"
CARL = '"Copy, Carl" <carl@shop.example.com>'


@pytest.fixture(autouse=True)
def own_identities(monkeypatch, tmp_path):
    path = tmp_path / "identities.toml"
    path.write_text('default = "work"\n' + "".join(
        f'[{name}]\nfrom_addr = "{address}"\ndriver = "smtp"\n'
        'host = "mail.example.com"\n'
        for name, address in
        [("work", WORK), ("private", PRIVATE), ("support", SUPPORT)]
    ))
    monkeypatch.setenv("EMAIL_MCP_IDENTITIES", str(path))


@pytest.fixture
def wire(monkeypatch):
    """What would have left the machine: one record per delivery."""
    sent: list[SimpleNamespace] = []

    class Recorder:
        def ensure(self):
            return True

        def deliver(self, raw, *, mail_from, rcpt_to):
            message = email.message_from_bytes(raw, policy=email.policy.default)

            def field(name):
                return [a for _, a in getaddresses([str(message[name] or "")]) if a]

            sent.append(SimpleNamespace(
                message=message, sender=mail_from, envelope=set(rcpt_to),
                to=field("To"), cc=field("Cc"),
            ))
            return {}

    monkeypatch.setattr(transports, "get_transport", lambda ident: Recorder())
    return sent


def _source(from_addr, to, cc=(), **headers):
    """A mailbox holding one message, addressed as the store reports it."""
    ref = EmailRef(
        id="1", subject="Order 12", from_addr=from_addr, to=list(to),
        cc=list(cc), date=datetime(2026, 11, 23, tzinfo=timezone.utc),
        mailbox="Sent", account="mail", snippet="", unread=False,
        has_attachment=False, thread_id="1",
    )
    original = Email(
        ref=ref,
        headers={"Message-ID": "<order-12@example.org>",
                 **{k.replace("_", "-"): v for k, v in headers.items()}},
        body_text="When does it ship?", body_html="", attachments=[], flags={},
    )
    return SimpleNamespace(get=lambda _id: original)


def _reply(source, wire, **options):
    result = sender.reply_email(source, id="1", body="Any news?", **options)
    assert result.ok is True
    assert len(wire) == 1
    return wire[0]


# --------------------------------------------------------------------- #
# mail the sending identity wrote                                       #
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("reply_all", [False, True])
def test_a_reply_to_my_sent_mail_goes_to_its_recipient(
        mail_fixture, wire, reply_all):
    """The reported case, from the mail index: one merchant in To. The
    follow-up used to leave To: me, with the merchant in Cc at best."""
    conn = sqlite3.connect(mail_fixture / "MailData" / "Envelope Index")
    try:
        conn.executemany(
            "INSERT INTO addresses(ROWID, address, comment) VALUES (?, ?, ?)",
            [(901, PRIVATE, "Me"), (902, "ana@shop.example.com", "Shop, Ana")],
        )
        conn.execute("UPDATE messages SET sender = 901 WHERE ROWID = 100")
        conn.execute("UPDATE recipients SET address = 902 WHERE message = 100")
        conn.commit()
    finally:
        conn.close()

    original = AppleMailSource(mail_fixture).get("100")
    left = _reply(SimpleNamespace(get=lambda _id: original), wire,
                  reply_all=reply_all, from_identity="private")

    assert left.sender == PRIVATE
    assert getaddresses([str(left.message["To"])]) == [
        ("Shop, Ana", "ana@shop.example.com")]
    assert left.cc == []
    # my own copy rides in the envelope as Bcc, as on every send
    assert left.envelope == {"ana@shop.example.com", PRIVATE}
    assert left.message["In-Reply-To"] == original.headers["Message-ID"]


def test_a_plain_follow_up_keeps_every_original_to_and_no_cc(wire):
    left = _reply(_source(f"Me <{WORK}>", [ANA, BEN], [CARL]), wire)
    assert left.to == ["ana@shop.example.com", BEN]
    assert left.cc == []


def test_a_follow_up_to_all_keeps_to_in_to_and_cc_in_cc(wire):
    left = _reply(_source(f"Me <{WORK}>", [ANA, BEN], [CARL]), wire,
                  reply_all=True)
    assert left.to == ["ana@shop.example.com", BEN]
    assert getaddresses([str(left.message["Cc"])]) == [
        ("Copy, Carl", "carl@shop.example.com")]


@pytest.mark.parametrize("reply_all", [False, True])
def test_a_mail_i_sent_with_only_cc_is_followed_up_to_them(wire, reply_all):
    left = _reply(_source(WORK, [], [ANA, PRIVATE]), wire, reply_all=reply_all)
    assert left.to == ["ana@shop.example.com"]
    assert left.cc == []


def test_my_address_is_recognised_in_any_case(wire):
    left = _reply(_source("Me <Me@Example.COM>", [ANA]), wire)
    assert left.to == ["ana@shop.example.com"]


@pytest.mark.parametrize("reply_all", [False, True])
def test_a_follow_up_adds_none_of_my_own_addresses(wire, reply_all):
    left = _reply(
        _source(WORK, [ANA, f"Me <{PRIVATE}>"], [WORK, SUPPORT, BEN]),
        wire, reply_all=reply_all)
    assert left.to == ["ana@shop.example.com"]
    assert left.cc == ([BEN] if reply_all else [])


def test_an_address_the_caller_names_is_kept_even_if_it_is_mine(wire):
    left = _reply(_source(WORK, [ANA], [BEN]), wire,
                  reply_all=True, cc=PRIVATE)
    assert left.cc == [PRIVATE, BEN]


@pytest.mark.parametrize("reply_to", [PRIVATE, "desk@shop.example.com"])
def test_a_reply_to_header_on_my_mail_does_not_redirect_my_follow_up(
        wire, reply_to):
    """Reply-To says where answers TO me go. I am not answering myself."""
    left = _reply(_source(WORK, [ANA], Reply_To=reply_to), wire, reply_all=True)
    assert left.to == ["ana@shop.example.com"]
    assert left.cc == []


# --------------------------------------------------------------------- #
# mail among my own addresses                                           #
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("reply_all", [False, True])
def test_a_note_to_myself_is_answered_to_myself(wire, reply_all):
    left = _reply(_source(WORK, [f"Me <{WORK}>"]), wire, reply_all=reply_all)
    assert left.to == [WORK]
    assert left.cc == []


def test_a_mail_to_myself_that_copies_people_keeps_that_shape(wire):
    left = _reply(_source(WORK, [WORK], [ANA]), wire, reply_all=True)
    assert left.to == [WORK]
    assert left.cc == ["ana@shop.example.com"]


def test_a_follow_up_to_my_other_address_goes_there(wire):
    left = _reply(_source(WORK, [PRIVATE]), wire)
    assert left.to == [PRIVATE]


def test_a_follow_up_to_my_other_address_ignores_reply_to(wire):
    """The Reply-To address never got the original, my other one did."""
    left = _reply(_source(WORK, [PRIVATE], Reply_To="desk@shop.example.com"),
                  wire)
    assert left.to == [PRIVATE]


@pytest.mark.parametrize("owner, answering", [
    (SUPPORT, "support"), (PRIVATE, "private")])
def test_a_web_form_mailing_its_owner_is_answered_to_the_visitor(
        wire, owner, answering):
    """A site's contact form writes as the owner, to the owner (at the same
    address or another), with the visitor in Reply-To: the visitor is the
    only person in that mail."""
    left = _reply(_source(SUPPORT, [owner], Reply_To="Vis <vis@example.com>"),
                  wire, from_identity=answering)
    assert left.to == ["vis@example.com"]


# --------------------------------------------------------------------- #
# written by one identity, answered from another                        #
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("from_identity", [None, "private"])
@pytest.mark.parametrize("to, cc", [
    ([ANA], []),            # [private] got it as Bcc, or never got it
    ([PRIVATE, ANA], []),
    ([ANA], [PRIVATE]),
])
def test_mail_another_identity_wrote_is_answered_to_that_identity(
        wire, to, cc, from_identity):
    """Whether [private] was a blind recipient is not in the stored mail,
    and nobody chose [work] when the identity was left out. Writing to the
    merchant would show them an address of mine the thread never carried."""
    left = _reply(_source(SUPPORT, to, cc), wire, from_identity=from_identity)
    assert left.to == [SUPPORT]
    assert left.cc == []
    assert "ana@shop.example.com" not in left.envelope


# --------------------------------------------------------------------- #
# someone else's mail: unchanged                                        #
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("from_identity", [None, "work"])
def test_an_ordinary_reply_goes_to_the_writer(wire, from_identity):
    left = _reply(_source(ANA, [WORK, BEN], [CARL]), wire,
                  from_identity=from_identity)
    assert left.to == ["ana@shop.example.com"]
    assert left.cc == []


@pytest.mark.parametrize("from_identity", [None, "work"])
def test_an_ordinary_reply_to_all_copies_the_others(wire, from_identity):
    """Only the sending identity is left out, as before: my other address
    was put on this mail by the person I am answering."""
    left = _reply(_source(ANA, [WORK, BEN], [CARL, PRIVATE]), wire,
                  reply_all=True, from_identity=from_identity)
    assert left.to == ["ana@shop.example.com"]
    assert left.cc == [BEN, "carl@shop.example.com", PRIVATE]


def test_an_ordinary_reply_honours_reply_to(wire):
    left = _reply(_source(ANA, [WORK], Reply_To="desk@shop.example.com"), wire)
    assert left.to == ["desk@shop.example.com"]


def test_an_ordinary_reply_never_reads_the_other_recipients(wire):
    """An address the composer cannot encode, beside mine in To, is no
    reason to fail a reply that does not go there."""
    left = _reply(_source(ANA, [WORK, "Ren\u00e9 <ren\u00e9@example.org>"]), wire)
    assert left.to == ["ana@shop.example.com"]
