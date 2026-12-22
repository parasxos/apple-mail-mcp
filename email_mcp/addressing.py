"""Recipient normalization, validation, and identity authorization."""
from __future__ import annotations

import re
from email.utils import formataddr, getaddresses, parseaddr

from . import codes, identities
from .domain.mail import Email
from .transports import SendError

CONTROL_RE = re.compile(r"[\r\n\x00]")


def reject_header_injection(fields: dict[str, object]) -> None:
    for name, value in fields.items():
        items = value if isinstance(value, list) else [value]
        for item in items:
            if item and CONTROL_RE.search(str(item)):
                raise SendError(
                    f"header_injection: control character (CR/LF/NUL) in "
                    f"`{name}`: {str(item)!r} — headers are single-line; "
                    "put extra recipients in to/cc/bcc, extra text in body.",
                    code=codes.HEADER_INJECTION,
                )


def validate_bare_addresses(field: str, addrs: list[str]) -> None:
    for entry in addrs:
        address = parseaddr(entry)[1].strip()
        local, separator, domain = address.partition("@")
        if (not separator or not local or not domain or "@" in domain
                or any(char.isspace() or ord(char) < 0x20 for char in address)):
            raise SendError(
                f"invalid_recipient: {entry!r} in `{field}` is not a usable "
                "address (want user@domain, optionally as 'Name <user@domain>'; "
                "a display name holding a comma must be quoted: "
                "'\"Last, First\" <user@domain>').",
                code=codes.INVALID_RECIPIENT,
            )


def split_addresses(addrs: str | list[str] | None) -> list[str]:
    if not addrs:
        return []
    if isinstance(addrs, str):
        pairs = getaddresses([addrs])
        return [formataddr(pair) if pair[0] else pair[1]
                for pair in pairs if pair[1]]
    normalized: list[str] = []
    for item in addrs:
        for name, address in getaddresses([item]):
            if address:
                normalized.append(
                    formataddr((name, address)) if name else address
                )
    return normalized


def recipient_lists(
    to: str | list[str] | None,
    cc: str | list[str] | None,
    bcc: str | list[str] | None,
) -> tuple[list[str], list[str], list[str]]:
    normalized: list[list[str]] = []
    for name, raw in (("to", to), ("cc", cc), ("bcc", bcc)):
        items = [] if not raw else ([raw] if isinstance(raw, str) else list(raw))
        for item in items:
            if CONTROL_RE.search(str(item)):
                raise SendError(
                    f"invalid_recipient: control character (CR/LF/NUL) in "
                    f"`{name}`: {str(item)!r} — addresses are single-line, "
                    "comma-separated.",
                    code=codes.INVALID_RECIPIENT,
                )
        split = split_addresses(raw)
        validate_bare_addresses(name, split)
        normalized.append(split)
    return normalized[0], normalized[1], normalized[2]


def bare_address(address: str) -> str:
    return parseaddr(address)[1].strip().lower()


def own_addresses() -> set[str]:
    """Every address I send from: one per configured identity."""
    configured, _ = identities.load()
    return {bare_address(ident.from_addr) for ident in configured.values()}


def _follow_up_to(
    original: Email, identity: identities.Identity,
) -> list[str]:
    """Who a reply to mail THIS identity wrote addresses: the people it was
    written to, as in a mail client. Empty when the reply is an ordinary
    one, answered to its Reply-To or From.

    Mail another identity of mine wrote stays ordinary: this identity may be
    answering it as a blind recipient, which the stored message does not
    show, and must not write to the outsiders on a guess."""
    me = bare_address(identity.from_addr)
    if bare_address(original.ref.from_addr) != me:
        return []
    # A mail with nobody in To was written to its Cc.
    written_to = (split_addresses(original.ref.to)
                  or split_addresses(original.ref.cc))
    own = own_addresses()
    return ([a for a in written_to if bare_address(a) not in own]
            or [a for a in written_to if bare_address(a) != me])


def reply_recipients(
    original: Email,
    identity: identities.Identity,
    *,
    reply_all: bool,
    cc: str | list[str] | None,
) -> tuple[list[str], list[str]]:
    """To and Cc of a reply to `original` sent as `identity`. The caller's
    own `cc` is kept as given; reply_all adds the original To and Cc."""
    to_list = _follow_up_to(original, identity)
    if to_list:
        left_out = own_addresses()
    else:
        to_list = split_addresses(
            original.headers.get("Reply-To") or original.ref.from_addr)
        left_out = {bare_address(identity.from_addr)}
    cc_list = split_addresses(cc)
    if reply_all:
        seen = left_out | {bare_address(a) for a in to_list + cc_list}
        for address in (split_addresses(original.ref.to)
                        + split_addresses(original.ref.cc)):
            if bare_address(address) not in seen:
                seen.add(bare_address(address))
                cc_list.append(address)
    return to_list, cc_list


def enforce_allowlist(
    recipients: list[str],
    identity: identities.Identity,
) -> None:
    if identity.allow_all:
        return
    allowed = (
        {address.strip().lower() for address in identity.allowlist}
        | {bare_address(identity.from_addr)}
    )
    blocked = sorted({
        bare_address(recipient) for recipient in recipients
        if bare_address(recipient) not in allowed
    })
    if blocked:
        raise SendError(
            f"Refusing to send as identity [{identity.name}]: recipient(s) not "
            f"on its allowlist — {', '.join(blocked)}. Sending is restricted "
            f"to {', '.join(sorted(allowed))} by this identity's declared "
            "guard (allowlist / allow_all = false) — extend the allowlist, "
            "or remove the declaration to lift it.",
            code=codes.RECIPIENT_NOT_ALLOWED,
        )
