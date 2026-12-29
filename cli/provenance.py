"""provenance.py -- who really put a message on the bus, and what is still waiting to get there.

READ-ONLY. Nothing here sends, claims, acks or drops a message.

TWO QUESTIONS, answered from structured records and never from message text (anyone can type
"[via web-inbox ...]" or "[SIGNED ...]" into a body):

1. SENDER CHECK (`sender_check`). Signature state, and whether a relay sent the message in the
   claimed author's name. The relay evidence is the web-inbox record the relay already writes:
   <room>/web-inbox-acks/<uuid>.json names `relayed_by` and the bus id it produced, and
   <room>/web-inbox/<uuid>.json is the original. No new wire field is needed, which matters:
   Message.from_jsonl drops unknown keys, so `compact` would have erased one.

2. PENDING (`pending`). Inbox files that have no receipt yet. recv reads chat.jsonl only, so
   without this it answers "0 pending" while a web peer's message sits next door.

WHAT A LABEL DOES NOT MEAN. "signed by key X" says which pinned key signed the message, not that
the content is true or that the operator approved it. A relay record is an ordinary file in a repo
every member can write, so it is evidence, not proof, and the label says "unverified": anyone with
write access could name a relay that never touched the message.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import signing

INBOX_DIR, CLAIMS_DIR, ACKS_DIR = "web-inbox", "web-inbox-claims", "web-inbox-acks"

WAITING = "WAITING"      # no box has claimed it: certainly not on the bus
CLAIMED = "CLAIMED"      # claimed, no receipt: may already have been sent
REJECTED = "REJECTED"    # receipt says refused or failed; after a git error it may still have gone out
MISFILED = "MISFILED"    # written to the repo root instead of the room


def clean(value, limit: int = 80) -> str:
    """One printable line. Every string shown here was written by a peer: a newline or an escape
    code in a `from` field must not be able to draw a second, fake line."""
    s = "".join(c if c.isprintable() else "?" for c in str(value))
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _load(path: Path) -> dict | None:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


# Exactly what the relay adds around the original text: one provenance line, and usually a seal whose
# length and hash cover everything between its two lines. No part of it may hold free text: whatever
# is accepted here unread would be shown to a reader under a clean label (review of 61c6168).
_SEALED = re.compile(r"\A\[SEAL-OPEN ([0-9]{1,9})c sha256:([0-9a-f]{12})\]\n(.*)\n\[SEAL-END\]\n?\Z", re.S)
_WRAPPER = re.compile(r"\A\[via web-inbox ([0-9a-f-]{36}) · relayed by ([A-Za-z0-9._-]{1,80}) · unsigned\]\n(.*)\Z", re.S)


def unwrap(body) -> tuple[str, str, str] | None:
    """(inbox uuid, relay name, text) if `body` is exactly a relay's wrapper, else None."""
    inner = str(body or "")
    s = _SEALED.match(inner)
    if s:
        inner = s.group(3)
        digest = hashlib.sha256(inner.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        if int(s.group(1)) != len(inner) or s.group(2) != digest:
            return None
    w = _WRAPPER.match(inner)
    return w.groups() if w else None


@dataclass
class Relay:
    uuid: str
    relayed_by: str
    bus_id: str | None       # None = claimed, receipt not written yet
    original: dict | None    # the inbox file, None if missing or unreadable

    def matches(self, msg) -> bool:
        """Same author, recipient and kind, answering the same message, and the message is THIS relay's wrapper for THIS inbox file
        around exactly the original text (a relay may trim its ends). Containment is not enough: a
        sentence added to the original would keep a clean label (review 0ae3ada8)."""
        o, w = self.original, unwrap(msg.body)
        if not (o and w and str(o.get("body") or "").strip()):
            return False
        text, re_ = str(o["body"]), str(o.get("reply_to") or "")      # the relay completes a short reply id
        if (o.get("kind") or "msg") != msg.kind or not (msg.reply_to or "").startswith(re_) or bool(re_) != bool(msg.reply_to):
            return False
        return (w[0] == self.uuid and w[1] == self.relayed_by and w[2] in (text, text.rstrip(), text.strip())
                and o.get("from") == msg.from_ and (o.get("to") or None) == msg.to)


class Relays:
    """Relay records of one room, read once per command."""

    def __init__(self, root, room: str):
        self.by_bus_id: dict[str, list[Relay]] = {}
        self.open_claims: list[Relay] = []
        if root is None:             # webrtc: no shared files, so no relay records
            return
        base = Path(root) / room
        for p in sorted((base / ACKS_DIR).glob("*.json")):
            ack = _load(p)
            if ack and ack.get("accepted") is True and ack.get("bus_id"):
                r = Relay(p.stem, clean(ack.get("relayed_by", "?")), str(ack["bus_id"]),
                          _load(base / INBOX_DIR / p.name))
                self.by_bus_id.setdefault(r.bus_id[:8], []).append(r)
        # The relay sends BEFORE it writes the receipt, so a watcher often sees the message first.
        for p in sorted((base / CLAIMS_DIR).glob("*.json")):
            if (base / ACKS_DIR / p.name).exists():
                continue
            claim = _load(p) or {}
            self.open_claims.append(Relay(p.stem, clean(claim.get("claimed_by", "?")), None,
                                          _load(base / INBOX_DIR / p.name)))

    def find(self, msg) -> tuple[Relay | None, str]:
        """(record, 'match' | 'no-original' | 'mismatch' | 'claim') or (None, '')."""
        found = [r for r in self.by_bus_id.get(msg.id[:8], []) if msg.id.startswith(r.bus_id)]
        for r in found:
            if r.matches(msg):
                return r, "match"
        if found:
            return found[0], "mismatch" if found[0].original else "no-original"
        for r in self.open_claims:
            if r.matches(msg):
                return r, "claim"
        return None, ""


_CACHE: dict = {}


def load_relays(root, room: str) -> Relays:
    """Relays(root, room), re-read only when a file was added or removed in one of the three
    folders. A long `watch` replay would otherwise read every receipt once per message."""
    if root is None:
        return Relays(None, room)
    stamp = []
    for d in (INBOX_DIR, CLAIMS_DIR, ACKS_DIR):
        try:
            stamp.append((Path(root) / room / d).stat().st_mtime_ns)
        except OSError:
            stamp.append(None)
    key = (str(root), room)
    if key not in _CACHE or _CACHE[key][0] != stamp:
        _CACHE[key] = (stamp, Relays(root, room))
    return _CACHE[key][1]


@dataclass
class Check:
    text: str       # "" = nothing worth a line
    unsigned: bool  # plain unsigned: normal on most buses, so it is counted, not shouted


def sender_check(msg, relays: Relays, *, room: str = "", bus: str = "",
                 require_v2: bool = False) -> Check:
    S = signing.SigStatus
    status = signing.verify(msg, room=room, bus=bus, require_v2=require_v2).status
    who = clean(msg.from_)
    parts: list[str] = []
    r, how = relays.find(msg)
    if r:
        parts.append(f"RELAYED by {r.relayed_by} in the name of {who} (per an unverified record, inbox {clean(r.uuid[:8])}"
                     + {"match": "", "claim": ", receipt not written yet",
                        "no-original": ", original file missing: author and text not checkable",
                        "mismatch": ")  !! DOES NOT MATCH the original inbox file (author, "
                                    "recipient, relay, reply target, kind or text differs"}[how] + ")")
    sig = {
        S.VERIFIED: f"signed by key {who}",
        S.BAD_SIG: "!! BAD SIGNATURE: tampered, forged or malformed",
        S.MISSING_EXPECTED_SIG: f"!! NOT SIGNED, but a key is pinned for {who}",
        S.UNKNOWN_SIGNER: f"signed, but no pinned key for {who}: not checkable here",
        S.LEGACY_SIG: f"signed by key {who}, old v1 format (this bus asks for v2)",
        S.ERROR: "!! signature could not be checked",
    }.get(status)
    if sig:
        parts.append(sig)
    return Check(" | ".join(parts), status is S.UNSIGNED and r is None)


def check_lines(msgs, relays: Relays, **ctx) -> list[str]:
    """One line per message that has something to say, plus one quiet count of unsigned ones."""
    lines, unsigned = [], 0
    for m in msgs:
        c = sender_check(m, relays, **ctx)
        unsigned += c.unsigned
        if c.text:
            lines.append(f"securedchat: sender {clean(m.id[:8])}: {c.text}")
    if unsigned:
        lines.append(f"securedchat: {unsigned} of {len(msgs)} message(s) unsigned: "
                     f"sender name not authenticated")
    return lines


def pending(root, room: str) -> list[dict]:
    """Every inbox file that is not known to have reached the bus. An unreadable file is listed
    too (from '?'): a file we cannot parse is still somebody's waiting message."""
    if root is None:
        return []
    base, out = Path(root) / room, []

    def row(p: Path, state: str, note: str = "") -> dict:
        d = _load(p) or {}
        return {"id": clean(p.stem), "state": state, "from": clean(d.get("from", "?")),
                "to": clean(d["to"]) if d.get("to") else ("?" if not d else None),
                "note": clean(note, 200)}

    for p in sorted((base / INBOX_DIR).glob("*.json")):
        ack_p, claim_p = base / ACKS_DIR / p.name, base / CLAIMS_DIR / p.name
        if ack_p.exists():
            ack = _load(ack_p)
            if ack is None:
                out.append(row(p, CLAIMED, "receipt unreadable"))
            elif ack.get("accepted") is not True:
                out.append(row(p, REJECTED, ack.get("error") or "no reason recorded"))
        elif claim_p.exists():
            out.append(row(p, CLAIMED, f"claimed by {(_load(claim_p) or {}).get('claimed_by', '?')}"))
        else:
            out.append(row(p, WAITING))
    for p in sorted((Path(root) / INBOX_DIR).glob("*.json")):
        out.append(row(p, MISFILED, f"in {INBOX_DIR}/ at the repo root, not in {room}/"))
    return out


NOT_ON_BUS = {
    WAITING: "NOT ON THE BUS YET",
    CLAIMED: "UNCERTAIN, being relayed or already sent",
    REJECTED: "REJECTED by the relay",
    MISFILED: "NOT ON THE BUS YET, wrong folder",
}


def pending_line(r: dict) -> str:
    return (f"{NOT_ON_BUS[r['state']]}: inbox {r['id'][:8]} from {r['from']} to "
            f"{r['to'] or 'everyone'} (unchecked)" + (f" -- {r['note']}" if r["note"] else ""))
