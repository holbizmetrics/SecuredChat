"""Encrypted message bodies, version 1. Format and limits: docs/ENCRYPTED-MESSAGES-v1.md (AUTHORITY for the byte layout).

What it gives: whoever can read the bus repository, but holds none of the named readers' private keys, learns nothing about
the text except its length rounded up to 256 bytes. What it does not give: see "What stays visible" and "Limits" there.

Nothing here is a new cipher. X25519, HKDF-SHA256 and ChaCha20-Poly1305 come from the `cryptography` package; this file only
says which bytes go where. It is imported lazily by chat.py, so a machine without `cryptography` keeps all plain messaging.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from pathlib import Path

import signing

MARK = "SCENC1."
# First line of the body, for clients that do not know this format: never an empty or garbled message.
NOTICE = "[encrypted message - open it with `recv --id`, in a SecuredChat that has encryption]"
KEY_KIND = "enckey"
PAD = 256
ZERO_NONCE = b"\x00" * 12          # safe ONLY because every key in this format encrypts exactly one thing, once
MAX_READERS = 16
_KID = re.compile(r"^[0-9a-f]{32}$")


class EnvelopeError(RuntimeError):
    """Anything that must stop a send or a read. Never falls back to plain text."""


def _crypto():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as e:
        raise EnvelopeError(f"the Python package `cryptography` is missing here ({e}); nothing was sent or decrypted") from e
    return InvalidTag, hashes, serialization, X25519PrivateKey, X25519PublicKey, ChaCha20Poly1305, HKDF


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text, size: int | None = None) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise EnvelopeError("damaged envelope: not base64url")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError as e:
        raise EnvelopeError(f"damaged envelope: {e}") from e
    if size is not None and len(raw) != size:
        raise EnvelopeError(f"damaged envelope: expected {size} bytes, found {len(raw)}")
    return raw


def fingerprint(public: bytes) -> str:
    """32 hex characters (128 bits) of SHA-256 over the public key."""
    return hashlib.sha256(b"securedchat-enc1 key\x00" + public).hexdigest()[:32]


def spoken(kid: str) -> str:
    return " ".join(kid[i:i + 4] for i in range(0, len(kid), 4))


# ----- this identity's own keys --------------------------------------------- #

def _own_dir(identity: str) -> Path:
    signing.key_path(identity)                          # the one place that checks an identity is safe as a file name
    return signing.config_dir() / "enc-keys" / identity


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(temporary, path)


def create_key(identity: str) -> tuple[str, bytes]:
    """A new key pair becomes the current one. Older private keys stay beside it, so older messages stay readable."""
    _, _, serialization, Private, _, _, _ = _crypto()
    private = Private.generate()
    raw = private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    kid = fingerprint(public)
    _write_private(_own_dir(identity) / f"{kid}.key", _b64(raw) + "\n")
    _write_private(_own_dir(identity) / "current", kid + "\n")
    return kid, public


def current_key(identity: str) -> tuple[str, bytes] | None:
    try:
        kid = (_own_dir(identity) / "current").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    private = _private(identity, kid)
    if private is None:
        raise EnvelopeError(f"the current encryption key of {identity} ({kid[:8]}) is missing from {_own_dir(identity)}")
    serialization = _crypto()[2]
    return kid, private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _private(identity: str, kid: str):
    if not _KID.match(kid or ""):
        return None
    try:
        raw = _unb64((_own_dir(identity) / f"{kid}.key").read_text(encoding="utf-8").strip(), 32)
    except FileNotFoundError:
        return None
    private = _crypto()[3].from_private_bytes(raw)
    serialization = _crypto()[2]
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    if fingerprint(public) != kid:
        raise EnvelopeError(f"the key file {kid[:8]} of {identity} does not hold the key it is named after")
    return private


# ----- other identities' keys: a signed record on the bus, and a local pin ---- #

def key_record(identity: str, public: bytes) -> str:
    """Body of a kind=enckey message. The message's SSH signature is what certifies it, so it must be sent signed."""
    return json.dumps({"securedchat_enckey": 1, "identity": identity, "public": _b64(public)}, sort_keys=True)


def read_key_record(msg) -> bytes:
    try:
        d = json.loads(msg.body)
    except ValueError as e:
        raise EnvelopeError(f"key record {msg.id[:8]} is not readable: {e}") from e
    if not isinstance(d, dict) or d.get("securedchat_enckey") != 1 or d.get("identity") != msg.from_:
        raise EnvelopeError(f"key record {msg.id[:8]} does not belong to its sender {msg.from_!r}")
    return _unb64(d.get("public"), 32)


def _pin_path(identity: str) -> Path:
    signing.key_path(identity)
    return signing.config_dir() / "enc-pins" / f"{identity}.json"


def pinned(identity: str) -> dict | None:
    """{"kid", "public", "since"} or None. An unreadable pin is an error, never 'no pin': that would accept any new key."""
    try:
        d = json.loads(_pin_path(identity).read_text(encoding="utf-8"))
        public = _unb64(d["public"], 32)
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError) as e:
        raise EnvelopeError(f"the stored key for {identity} is damaged ({_pin_path(identity)}): {e}") from e
    return {"kid": fingerprint(public), "public": public, "since": d.get("since")}


def pinned_or_own(identity: str, peer: str) -> bool:
    """Is encryption set up here at all, on either side? Used only to decide whether a readable send deserves a word."""
    try:
        return _pin_path(peer).exists() or (_own_dir(identity) / "current").exists()
    except signing.SigningError:
        return False


def pin(identity: str, public: bytes) -> str:
    _write_private(_pin_path(identity), json.dumps({"public": _b64(public), "since": int(time.time())}) + "\n")
    return fingerprint(public)


def newest_record(identity: str, messages: list, *, room: str, bus: str):
    """(message, public key) of the newest kind=enckey message that the PINNED signing key of `identity` signed; else (None, None).
    Records with any other signature state are ignored here: they prove nothing about `identity`."""
    best = None
    for m in messages:
        if m.kind != KEY_KIND or m.from_ != identity or (best is not None and m.ts <= best[0].ts):
            continue
        if signing.verify(m, room=room, bus=bus).ok:
            try:
                best = (m, read_key_record(m))
            except EnvelopeError:
                continue
    return best or (None, None)


def reader_key(identity: str, messages: list, *, room: str, bus: str) -> tuple[str, bytes, bool]:
    """The key to encrypt to: (kid, public, first_contact). Refuses whenever there is doubt."""
    if not signing.is_pinned(identity):
        raise EnvelopeError(f"no signing key is pinned for {identity}, so nobody can vouch for an encryption key of theirs; "
                            f"get their public key outside the bus and run `trust {identity} <key>`")
    record, public = newest_record(identity, messages, room=room, bus=bus)
    stored = pinned(identity)
    if stored is None:
        if record is None:
            raise EnvelopeError(f"{identity} has published no encryption key here that their pinned signing key confirms; "
                                f"they run `enc-keygen` once")
        pin(identity, public)
        return fingerprint(public), public, True
    if record is not None and fingerprint(public) != stored["kid"]:
        raise EnvelopeError(f"the encryption key of {identity} CHANGED.\n  known: {spoken(stored['kid'])}\n  now:   "
                            f"{spoken(fingerprint(public))}\nAsk them outside the bus whether that is right, then run "
                            f"`enc-accept {identity} {fingerprint(public)}`. Nothing was sent")
    return stored["kid"], stored["public"], False


def accept_change(identity: str, kid: str, messages: list, *, room: str, bus: str) -> None:
    """Accept a changed key, by naming its whole fingerprint: a yes without having looked at it is not possible."""
    record, public = newest_record(identity, messages, room=room, bus=bus)
    if record is None:
        raise EnvelopeError(f"there is no encryption key of {identity} here that their pinned signing key confirms")
    if re.sub(r"\s", "", kid).lower() != fingerprint(public):
        raise EnvelopeError(f"the fingerprint does not match the published key of {identity}; nothing was changed")
    pin(identity, public)


# ----- "once encrypted, always encrypted" per peer ---------------------------- #

def _required_path(identity: str, peer: str) -> Path:
    signing.key_path(peer)
    return _own_dir(identity) / "always" / peer


def require(identity: str, peer: str) -> None:
    _write_private(_required_path(identity, peer), "1\n")


def is_required(identity: str, peer: str | None) -> bool:
    """Compared without regard to upper and lower case: 'Bob' after 'bob' must lead to a refusal, never to readable text."""
    folder = _own_dir(identity) / "always"
    return bool(peer) and folder.is_dir() and any(p.name.casefold() == peer.casefold() for p in folder.iterdir())


# ----- the envelope ------------------------------------------------------------ #

def is_encrypted(body: str) -> bool:
    return _payload(body) is not None


def _payload(body: str) -> str | None:
    lines = (body or "").split("\n")
    return lines[1].strip() if len(lines) >= 2 and lines[0].strip() == NOTICE and lines[1].startswith(MARK) else None


def _context(msg, room: str, bus: str) -> dict:
    """What the ciphertext is tied to. Room and bus come from where the message is READ, never from the message."""
    return {"id": msg.id, "from": msg.from_, "to": msg.to, "kind": msg.kind, "reply_to": msg.reply_to, "room": room or "", "bus": bus or ""}


def _bound(head: dict, context: dict) -> bytes:
    return b"securedchat-enc1 body\x00" + json.dumps([head, context], sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _wrap_key(shared: bytes, ephemeral: bytes, reader: bytes) -> bytes:
    _, hashes, _, _, _, _, HKDF = _crypto()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=ephemeral + reader, info=b"securedchat-enc1 wrap").derive(shared)


def seal(msg, readers: dict, *, room: str = "", bus: str = "") -> str:
    """The encrypted body for `msg`. `readers` = {identity: public key}. The message's other fields must be final."""
    if not readers or len(readers) > MAX_READERS:
        raise EnvelopeError(f"an encrypted message needs 1 to {MAX_READERS} readers, not {len(readers)}")
    _, _, serialization, Private, Public, Cipher, _ = _crypto()
    content_key = os.urandom(32)
    mine = Private.generate()
    ephemeral = mine.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    wrapped = []
    for identity, public in sorted(readers.items()):
        try:
            shared = mine.exchange(Public.from_public_bytes(public))
        except ValueError as e:
            raise EnvelopeError(f"the encryption key of {identity} is not usable: {e}") from e
        wrapped.append({"reader": identity, "kid": fingerprint(public),
                        "key": _b64(Cipher(_wrap_key(shared, ephemeral, public)).encrypt(ZERO_NONCE, content_key, None))})
    head = {"v": 1, "epk": _b64(ephemeral), "readers": wrapped}
    text = msg.body.encode("utf-8")
    plain = len(text).to_bytes(4, "big") + text
    plain += b"\x00" * (-len(plain) % PAD)
    cipher = Cipher(content_key).encrypt(ZERO_NONCE, plain, _bound(head, _context(msg, room, bus)))
    return f"{NOTICE}\n{MARK}{_b64(json.dumps({**head, 'ct': _b64(cipher)}, sort_keys=True).encode('ascii'))}"


def header(body: str) -> dict:
    """The readable part of an envelope, checked for shape: {"v", "epk", "readers", "ct"}."""
    text = _payload(body)
    if text is None:
        raise EnvelopeError("not an encrypted message")
    try:
        d = json.loads(_unb64(text[len(MARK):]))
    except ValueError as e:
        raise EnvelopeError(f"damaged envelope: {e}") from e
    readers = d.get("readers") if isinstance(d, dict) else None
    if not isinstance(d, dict) or set(d) != {"v", "epk", "readers", "ct"} or d["v"] != 1:
        raise EnvelopeError("this envelope has a version or a shape this client does not know")
    if not isinstance(readers, list) or not 1 <= len(readers) <= MAX_READERS or not all(
            isinstance(r, dict) and set(r) == {"reader", "kid", "key"} and all(isinstance(v, str) for v in r.values()) for r in readers):
        raise EnvelopeError("damaged envelope: the list of readers")
    return d


def readers_of(body: str) -> list[str]:
    return [r["reader"] for r in header(body)["readers"]]


def unseal(msg, identity: str, *, room: str = "", bus: str = "") -> str:
    """The plain text of `msg` for `identity`, or EnvelopeError. The caller judges the signature BEFORE calling this."""
    InvalidTag, _, _, _, Public, Cipher, _ = _crypto()
    d = header(msg.body)
    mine = [(r, k) for r in d["readers"] if r["reader"] == identity for k in [_private(identity, r["kid"])] if k is not None]
    if not mine:
        if identity in readers_of(msg.body):
            raise EnvelopeError(f"encrypted to a key of {identity} that is not on this machine")
        raise EnvelopeError(f"encrypted for {', '.join(readers_of(msg.body))}, not for {identity}")
    entry, private = mine[0]
    ephemeral = _unb64(d["epk"], 32)
    serialization = _crypto()[2]
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    head = {"v": 1, "epk": d["epk"], "readers": d["readers"]}
    try:
        shared = private.exchange(Public.from_public_bytes(ephemeral))
        content_key = Cipher(_wrap_key(shared, ephemeral, public)).decrypt(ZERO_NONCE, _unb64(entry["key"], 48), None)
        plain = Cipher(content_key).decrypt(ZERO_NONCE, _unb64(d["ct"]), _bound(head, _context(msg, room, bus)))
    except InvalidTag as e:
        raise EnvelopeError("REJECTED: this text was changed, or it was written for another sender, reader, thread, room or bus") from e
    except ValueError as e:
        raise EnvelopeError(f"REJECTED: {e}") from e
    size = int.from_bytes(plain[:4], "big")
    if size > len(plain) - 4 or any(plain[4 + size:]):
        raise EnvelopeError("REJECTED: wrong padding")
    return plain[4:4 + size].decode("utf-8", errors="replace")
