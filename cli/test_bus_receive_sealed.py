"""test_bus_receive_sealed.py — transfers under an integrity seal, and the closing marker.

Until 2026-12-29 a sealed binary file always failed with "sha mismatch": `encoding=` was read from the
first line of the body, where the seal stands. A base64 payload followed by the documented
`-----END FILE-----` line failed too. Every success is compared byte for byte on disk; every refusal must
name its reason and leave the staging directory empty.

Run:  python test_bus_receive_sealed.py   (pure-local, synthetic log, <1s)
"""
from __future__ import annotations

import base64
import hashlib
import json
import pathlib
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from bus_receive_files import BEGIN_MARKER, END_MARKER, receive  # noqa: E402

FAILS: list[str] = []
BINARY = bytes([137, 80, 78, 71, 13, 10, 26, 10]) + bytes(range(256)) * 3 + bytes([255, 254, 0])
TEXT = "Hello ä 😀\n".encode()
TRICKY = ("[SEAL-OPEN 5c sha256:000000000000]\n[SEAL-END]\n" + BEGIN_MARKER + END_MARKER
          + "\nencoding=base64\n[SEAL-END]\n").encode()


def check(name, condition, detail=""):
    if not condition:
        FAILS.append(name)
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def transfer(raw, binary, end=True, **wrong):
    payload = base64.b64encode(raw).decode() if binary else raw.decode()
    return (f"[FILE-TRANSFER: a/data.bin — test] sha256={wrong.get('sha') or hashlib.sha256(raw).hexdigest()} "
            f"bytes={wrong.get('size', len(raw))} encoding={'base64' if binary else 'utf-8'}\n"
            + BEGIN_MARKER + payload + ("\n" + END_MARKER if end else ""))


def seal(text):
    text = text.rstrip("\n")
    return f"[SEAL-OPEN {len(text)}c sha256:{hashlib.sha256(text.encode()).hexdigest()[:12]}]\n{text}\n[SEAL-END]"


def run(body):
    """(content on disk or None, failures, everything in staging)"""
    d = pathlib.Path(tempfile.mkdtemp(prefix="busrecv-seal-"))
    (d / "chat.jsonl").write_text(json.dumps({"id": "s1", "from": "peer", "body": body}) + "\n", encoding="utf-8")
    ok, fail = receive(d / "chat.jsonl", d / "staging")
    files = [p for p in (d / "staging").rglob("*") if p.is_file()] if (d / "staging").exists() else []
    return (files[0].read_bytes() if ok and len(files) == 1 else None), fail, files


def lands(name, body, raw):
    got, fail, _ = run(body)
    check(name, got == raw and not fail, str(fail))


def refused(name, body, reason):
    got, fail, files = run(body)
    check(name, got is None and not files and len(fail) == 1 and reason in fail[0][2], f"{fail} {files}")


def main() -> int:
    print("[arrives byte for byte]")
    for kind, raw, binary in (("text", TEXT, False), ("binary", BINARY, True), ("empty binary", b"", True),
                              ("text full of markers", TRICKY, False), ("markers as binary", TRICKY, True)):
        for end in (True, False):
            if not end and (not binary or not raw):
                continue   # sealing strips the message's last newline, so these need the closing marker, as the contract says
            body = transfer(raw, binary, end)
            tail = "with" if end else "without"
            lands(f"{kind}, plain, {tail} closing marker", body, raw)
            lands(f"{kind}, sealed, {tail} closing marker", seal(body), raw)
    lands("binary after a covering note", "Here is the picture.\n\n" + transfer(BINARY, True), BINARY)
    lands("the same, sealed", seal("Here is the picture.\n\n" + transfer(BINARY, True)), BINARY)

    print("[refused, with the reason, nothing written]")
    good = seal(transfer(BINARY, True))
    refused("seal cut off", good[:-len("\n[SEAL-END]")], "seal incomplete")
    refused("one payload character changed", good.replace("iVBOR", "iVBOS"), "hash does not match")
    refused("one character lost", good.replace("iVBOR", "iVBO"), "characters")
    refused("free text in the seal line", good.replace("[SEAL-OPEN ", "[SEAL-OPEN REVIEW ", 1), "not readable")
    refused("a space before the seal", " " + good, "not the first line")
    refused("text before the seal", "Here is the picture.\n" + good, "not the first line")
    refused("Windows line ends", good.replace("\n", "\r\n"), "not readable")
    refused("intact seal around a wrong file hash", seal(transfer(BINARY, True, sha="0" * 64)), "sha mismatch")
    refused("intact seal around a wrong length", seal(transfer(BINARY, True, size=5)), "decoded length")
    refused("intact seal around a short text", seal(transfer(TEXT, False, size=999)), "payload short")
    refused("a seal does not open the path jail", seal(transfer(TEXT, False).replace("a/data.bin", "../data.bin")),
            "path rejected")

    print("\nBATTERY: " + (f"FAILED: {FAILS}" if FAILS else "ALL GREEN."))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
