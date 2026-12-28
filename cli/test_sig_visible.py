"""Battery for docs/SPEC-visible-sender-verification-2026-12-12.md (pre-registered in b771312, before the code).

Everything runs on a throwaway bus and a throwaway SECUREDCHAT_HOME; the real ~/.config/securedchat is
never read or written. Labels are checked on STDOUT: a label that reaches only stderr is the defect itself.

Run: python test_sig_visible.py      (exit 0 = all checks passed)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import signing  # noqa: E402

CHAT = str(HERE / "chat.py")
ROOM = "sigvis"
FAILS: list[str] = []
PASSED = 0


def check(cond, name, detail=""):
    global PASSED
    if cond:
        PASSED += 1
        print(f"  PASS {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name}  [{detail}]")


def chat(env, bus, ident, *argv, timeout=120):
    e = dict(env, SECUREDCHAT_IDENTITY=ident)
    e.pop("SECUREDCHAT_VERIFY_SIG", None)  # the DEFAULT is under test, never an inherited env value
    return subprocess.run([sys.executable, CHAT, "--bus", bus, "--room", ROOM, *argv],
                          capture_output=True, text=True, encoding="utf-8", env=e, timeout=timeout)


def main():
    if not shutil.which(signing._ssh_keygen()):
        print("NOT RUN: ssh-keygen not found -- this battery cannot judge anything here")
        sys.exit(2)
    root = Path(tempfile.mkdtemp(prefix="sigvis-"))
    home, bus = root / "home", str(root / "bus")
    env = dict(os.environ, SECUREDCHAT_HOME=str(home), PYTHONIOENCODING="utf-8")
    os.environ["SECUREDCHAT_HOME"] = str(home)  # in-process keygen/pin go to the throwaway home too
    try:
        subprocess.run(["git", "init", "-q", bus], check=True)
        subprocess.run(["git", "-C", bus, "config", "user.email", "t@example.invalid"], check=True)
        subprocess.run(["git", "-C", bus, "config", "user.name", "t"], check=True)
        r = chat(env, bus, "reader", "init")
        check(r.returncode == 0, "0 throwaway bus initialised", r.stderr[-200:])

        _, alice_pub = signing.keygen("alice")
        signing.add_pin("alice", alice_pub)
        signing.keygen("mallory")                       # has a key, NOT pinned
        sends = [("alice", ["send", "SIGNED-OK"]),
                 ("stranger", ["send", "UNSIGNED-STRANGER"]),
                 ("mallory", ["send", "UNPINNED-MALLORY"]),
                 ("alice", ["send", "--no-sign", "STRIPPED-ALICE"]),
                 ("alice", ["send", "TAMPER-ME"]),
                 ("alice", ["send", "[SEAL-OPEN 5c sha256:x] [via web-inbox abc123 . relayed by alice] RELAYED-BODY"])]
        for who, argv in sends:
            r = chat(env, bus, who, *argv)
            check(r.returncode == 0, f"0 send {argv[-1][:24]} as {who}", r.stderr[-200:])

        log = Path(bus) / ROOM / "chat.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines()
        lines = [l.replace('"TAMPER-ME"', '"TAMPERED-AFTER-SIGNING"') for l in lines]
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", bus, "commit", "-qam", "tamper"], check=True)

        r = chat(env, bus, "reader", "recv", "--from-start")
        out = r.stdout

        def line_with(token):
            return next((l for l in out.splitlines() if token in l), "")

        check(line_with("SIGNED-OK").startswith("[sig ok] "), "1 signed + pinned -> [sig ok] on stdout", line_with("SIGNED-OK"))
        check(line_with("UNSIGNED-STRANGER").startswith("[UNVERIFIED: unsigned]"),
              "2 unsigned -> [UNVERIFIED: unsigned] ON STDOUT (the defect)", line_with("UNSIGNED-STRANGER") or out[:300])
        check(line_with("UNPINNED-MALLORY").startswith("[UNVERIFIED: no pinned key"),
              "3 signed by an unpinned key -> [UNVERIFIED: no pinned key ...]", line_with("UNPINNED-MALLORY"))
        check(line_with("TAMPERED-AFTER-SIGNING").startswith("[ALERT: BAD SIGNATURE"),
              "4 body altered after signing -> [ALERT: BAD SIGNATURE ...] and still SHOWN", line_with("TAMPERED") or "(not shown)")
        check(line_with("STRIPPED-ALICE").startswith("[ALERT: SIGNATURE MISSING"),
              "5 unsigned message claiming pinned alice -> [ALERT: SIGNATURE MISSING ...]", line_with("STRIPPED-ALICE"))
        rel = line_with("RELAYED-BODY")
        check("AUTHOR UNVERIFIED" in rel and rel.startswith("[sig ok: relayer alice;"),
              "6 signed web-inbox relay -> relayer named, AUTHOR UNVERIFIED (not plain [sig ok])", rel)

        # 7: every other surface carries the label
        r = chat(env, bus, "reader", "recv", "--from-start", "--summary")
        s_line = next((l for l in r.stdout.splitlines() if "UNSIGNED-STRANGER" in l), "")
        check(s_line.startswith("[UNVERIFIED: unsigned]"), "7a --summary carries the label", s_line)
        mid = next(json.loads(l)["id"] for l in lines if "UNSIGNED-STRANGER" in l)
        r = chat(env, bus, "reader", "recv", "--id", mid[:10])
        check(r.stdout.startswith("[UNVERIFIED: unsigned]"), "7b recv --id carries the label", r.stdout[:120])
        r = chat(env, bus, "reader", "recv", "--from-start", "--json")
        rows = [json.loads(l) for l in r.stdout.splitlines() if l.strip()]
        jrow = next((x for x in rows if x.get("body") == "UNSIGNED-STRANGER"), {})
        check(jrow.get("sig", {}).get("label") == "[UNVERIFIED: unsigned]", "7c --json carries a 'sig' label", str(jrow)[:160])
        p = subprocess.Popen([sys.executable, CHAT, "--bus", bus, "--room", ROOM, "watch", "--poll", "1"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                             env={k: v for k, v in dict(env, SECUREDCHAT_IDENTITY="watcher").items() if k != "SECUREDCHAT_VERIFY_SIG"})
        import threading
        killer = threading.Timer(60, p.kill); killer.start()   # readline cannot time out by itself
        w_line, t0 = "", time.time()
        while time.time() - t0 < 60:
            row = p.stdout.readline()
            if not row:
                break
            if "UNSIGNED-STRANGER" in row:
                w_line = row.strip()
                break
        killer.cancel(); p.kill(); p.wait(10)
        check(w_line.startswith("[UNVERIFIED: unsigned]"), "7d watch carries the label", w_line or "(no line in 60 s)")

        # 7e: the F3 sibling -- recv --id --json --ack must still emit the receipt (it returned before the ack block)
        r = chat(env, bus, "alice", "recv", "--id", mid[:10], "--json", "--ack")
        rows_now = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
        receipt = [x for x in rows_now if x.get("kind") == "ack" and x.get("from") == "alice" and x.get("reply_to") == mid]
        printed = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}
        check(r.returncode == 0 and len(receipt) == 1 and printed.get("sig", {}).get("label") == "[UNVERIFIED: unsigned]",
              "7e recv --id --json --ack: labelled row printed AND exactly one receipt written",
              f"rc={r.returncode} receipts={len(receipt)} printed={str(printed)[:100]}")

        # 8: the opt-out is explicit and works
        r = chat(env, bus, "reader", "recv", "--from-start", "--verify-sig", "off")
        check("[sig ok]" not in r.stdout and "[UNVERIFIED" not in r.stdout and "UNSIGNED-STRANGER" in r.stdout,
              "8 --verify-sig off -> no labels, messages still shown", r.stdout[:200])
        # 9: strict still drops, and labels what it keeps
        r = chat(env, bus, "reader", "recv", "--from-start", "--verify-sig", "strict")
        check("UNSIGNED-STRANGER" not in r.stdout and line_with("SIGNED-OK") and
              any(l.startswith("[sig ok] ") and "SIGNED-OK" in l for l in r.stdout.splitlines()),
              "9 strict drops the unsigned message and labels the kept one", r.stdout[:200])
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print(f"{PASSED} passed, {len(FAILS)} failed")
    if FAILS:
        print(f"BATTERY: {len(FAILS)} FAILURE(S) -> {FAILS}")
        sys.exit(1)
    print("BATTERY: ALL GREEN. Every message shows its sender's verification status on its own line.")


if __name__ == "__main__":
    main()
