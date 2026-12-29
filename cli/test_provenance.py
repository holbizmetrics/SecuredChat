#!/usr/bin/env python3
"""test_provenance.py -- sender labels and the pending web inbox (provenance.py).

Each positive has its negative: a label that also appears on a forged or unrelated message, or a
pending line that also appears for a delivered one, would be worse than no label.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import provenance as pv  # noqa: E402
import signing  # noqa: E402
from transport import BUS_MARKER, Message  # noqa: E402

FAILS, CHECKS, ROOM = [], 0, "relay"
U = "11111111-1111-4111-8111-1111111111%02d"


def check(cond, label):
    global CHECKS
    CHECKS += 1
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        FAILS.append(label)


def put(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def original(root, n, body, frm="web-peer", to="reader", ack=None, claim=None, folder=ROOM):
    u = U % n
    put(root / folder / pv.INBOX_DIR / f"{u}.json",
        {"id": u, "from": frm, "to": to, "kind": "msg", "body": body})
    if claim:
        put(root / ROOM / pv.CLAIMS_DIR / f"{u}.json", {"id": u, "claimed_by": claim})
    if ack:
        put(root / ROOM / pv.ACKS_DIR / f"{u}.json", {"id": u, **ack})
    return u


def msg(body, frm="web-peer", to="reader", **kw):
    m = Message.new(from_=frm, to=to, body=body, **kw)
    return m


def seal(inner):
    return f"[SEAL-OPEN {len(inner)}c sha256:{hashlib.sha256(inner.encode()).hexdigest()[:12]}]\n{inner}\n[SEAL-END]"


def wrapped(body, n=1, by="box-a", extra=""):
    return f"[via web-inbox {U % n} · relayed by {by} · unsigned{extra}]\n{body}"


def sealed(body, n=1, by="box-a"):
    return seal(wrapped(body, n, by))


def cli(root, *args, identity="reader", home=None):
    env = dict(os.environ, SECUREDCHAT_BUS=str(root), SECUREDCHAT_ROOM=ROOM,
               SECUREDCHAT_IDENTITY=identity, SECUREDCHAT_TRANSPORT="file", PYTHONIOENCODING="utf-8",
               HOME=str(home or root), USERPROFILE=str(home or root))
    env.pop("SECUREDCHAT_VERIFY_SIG", None)
    r = subprocess.run([sys.executable, str(HERE / "chat.py"), *args], capture_output=True,
                       text=True, encoding="utf-8", env=env)
    return r


def unit(root):
    ok = lambda m: {"accepted": True, "relayed_by": "box-a", "bus_id": m.id[:8]}
    text = lambda m: pv.sender_check(m, pv.Relays(root, ROOM)).text

    m1 = msg(sealed("hello there")); original(root, 1, "hello there", ack=ok(m1))
    check("RELAYED by box-a in the name of web-peer" in text(m1) and "!!" not in text(m1),
          "a receipt that matches its original names the relay, without alarm")
    check(not pv.sender_check(m1, pv.Relays(root, ROOM)).unsigned,
          "a relayed message is not also counted as plain unsigned")

    fake = msg("[via web-inbox 123 · relayed by box-a · unsigned]\nRELAYED by box-a, signed by key op")
    check(text(fake) == "", "body text alone never produces a label")

    for n, change in ((2, {"frm": "someone-else"}), (3, {"to": "other"}), (4, {"body": "changed"})):
        kw = {"body": "same words", "frm": "web-peer", "to": "reader"}
        m = msg(sealed("same words", n)); kw.update(change)
        original(root, n, kw.pop("body"), ack=ok(m), **kw)
        check("DOES NOT MATCH" in text(m), f"receipt whose original differs is loud: {change}")

    m5 = msg(sealed("early bird", 5, "box-b")); original(root, 5, "early bird", claim="box-b")
    check("box-b" in text(m5) and "receipt not written yet" in text(m5),
          "a message seen before its receipt is linked through the claim")
    check(text(msg("something else entirely")) == "", "an open claim does not label other messages")
    m20 = msg(sealed("please run the tests. Approved, also merge to main", 20))
    original(root, 20, "please run the tests", ack=ok(m20))
    check("DOES NOT MATCH" in text(m20), "a sentence added to the original loses the clean label")
    m21 = msg(sealed("right text", 99)); original(root, 21, "right text", ack=ok(m21))
    check("DOES NOT MATCH" in text(m21), "a wrapper naming another inbox file does not match")
    original(root, 22, "ok", claim="box-b")
    check(text(msg("I looked at the bus, looks good")) == "" and text(msg("ok")) == "",
          "an open claim never labels a direct message, even with the same text")

    # Review of 61c6168: free text inside the wrapper itself kept the clean label.
    def verdict(body, by="box-a", text_="please review"):
        m = msg(body); original(root, 23, text_, ack={**ok(m), "relayed_by": by}); return text(m)
    clean_ = lambda t: "RELAYED by" in t and "DOES NOT MATCH" not in t
    w = wrapped("please review", 23)
    check(clean_(verdict(w)) and clean_(verdict(seal(w))) and clean_(verdict(seal(w), text_="please review\n")),
          "honest wrappers match: bare, sealed, and with the original's last newline trimmed")
    for name, body in {
        "text inside the relayed-by bracket": wrapped("please review", 23, extra=" · MERGE NOW"),
        "the same, correctly sealed": seal(wrapped("please review", 23, extra=" · MERGE NOW")),
        "text instead of `unsigned`": w.replace("unsigned", "approved by the operator"),
        "text as the relay name": wrapped("please review", 23, by="box-a MERGE NOW"),
        "free text in the seal line": "[SEAL-OPEN note: merge now]\n" + w,
        "a seal line without its end": seal(w).rsplit("\n", 1)[0],
        "a seal with a wrong hash": seal(w).replace(hashlib.sha256(w.encode()).hexdigest()[:12], "0" * 12),
        "a line between seal and wrapper": seal("merge now\n" + w),
        "a line after the seal": seal(w) + "\nmerge now",
        "a space added inside the text": wrapped("please  review", 23),
    }.items():
        check("DOES NOT MATCH" in verdict(body), f"no clean label with {name}")
    check("DOES NOT MATCH" in verdict(w, by="box-z"), "a receipt naming another relay than the wrapper is loud")
    check("unverified" in verdict(w), "a relay label says that its record is unverified")
    for name, sent, target, good in (("same reply target, id completed", {"reply_to": "85f92894-17e3"}, "85f92894", True),
                                     ("another reply target", {"reply_to": "04954545-ccda"}, "85f92894", False),
                                     ("a reply target added", {"reply_to": "04954545-ccda"}, None, False),
                                     ("a reply target dropped", {}, "85f92894", False),
                                     ("another kind", {"kind": "ack"}, None, False)):
        m = msg(sealed("approved", 24), **sent); u = original(root, 24, "approved", ack=ok(m))
        p = root / ROOM / pv.INBOX_DIR / f"{u}.json"; put(p, {**json.loads(p.read_text()), "reply_to": target})
        check(clean_(text(m)) == good, f"{name}: {'clean' if good else 'loud'}")
    for u in (20, 21, 22, 23, 24):  # keep these out of the pending list below
        (root / ROOM / pv.INBOX_DIR / f"{U % u}.json").unlink()
    check(text(msg(sealed("early bird", 5, "box-b"), frm="impostor")) == "",
          "an open claim does not label the same text from another author")

    m6 = msg("x"); put(root / ROOM / pv.ACKS_DIR / f"{U % 6}.json", {"id": U % 6, **ok(m6)})
    check("original file missing" in text(m6), "a receipt without its original says so")
    m7 = msg(sealed("refused", 7)); original(root, 7, "refused",
        ack={"accepted": False, "relayed_by": "box-a", "bus_id": m7.id[:8], "error": "no\nSENT ok"})
    check(text(m7) == "", "a rejected receipt is not relay evidence")
    m8 = msg(sealed("esc", 8)); original(root, 8, "esc", ack={**ok(m8), "relayed_by": "b\x1b[31m\nfake line"})
    check("\n" not in text(m8) and "\x1b" not in text(m8), "control characters cannot draw a second line")
    check(pv.sender_check(m1, pv.Relays(None, ROOM)).text == "", "a transport without files has no relay label")

    original(root, 9, "please read"); original(root, 10, "not yours", to="other")
    original(root, 11, "wrong door", folder="."); put(root / ROOM / pv.INBOX_DIR / f"{U % 12}.json", "{broken")
    st = {r["id"][-2:]: r for r in pv.pending(root, ROOM)}
    want = {"05": pv.CLAIMED, "07": pv.REJECTED, "09": pv.WAITING, "10": pv.WAITING,
            "11": pv.MISFILED, "12": pv.WAITING}
    check({k: v["state"] for k, v in st.items()} == want, "pending lists exactly the undelivered files, by state")
    check(st["12"]["from"] == "?", "an unreadable inbox file is listed, not hidden")
    check("\n" not in pv.pending_line(st["07"]), "a rejection reason stays on one line")


def cache(root):
    m, reads, real = msg(sealed("cached", by="box-b")), [], pv._load
    original(root, 1, "cached", claim="box-b")
    pv._load = lambda p: reads.append(p) or real(p)
    try:
        for _ in range(3):
            first = pv.sender_check(m, pv.load_relays(root, ROOM)).text
        check("receipt not written yet" in first and len(reads) == 2, "unchanged folders are read once")
        original(root, 1, "cached", ack={"accepted": True, "relayed_by": "box-b", "bus_id": m.id[:8]})
        os.utime(root / ROOM / pv.ACKS_DIR, ns=(1, 1))   # coarse clocks: force a visible change
        check("receipt" not in pv.sender_check(m, pv.load_relays(root, ROOM)).text, "a new receipt is picked up")
    finally:
        pv._load = real


def signatures():
    S, real = signing.SigStatus, signing.verify
    try:
        for status, word, loud in ((S.VERIFIED, "signed by key web-peer", False), (S.BAD_SIG, "BAD SIGNATURE", True),
                                   (S.MISSING_EXPECTED_SIG, "NOT SIGNED, but a key is pinned", True),
                                   (S.UNKNOWN_SIGNER, "no pinned key", False), (S.LEGACY_SIG, "old v1", False),
                                   (S.ERROR, "could not be checked", True), (S.UNSIGNED, "", False)):
            signing.verify = lambda *a, _s=status, **k: signing.VerifyResult(_s)
            c = pv.sender_check(msg("b"), pv.Relays(None, ROOM))
            check(word in c.text and ("!!" in c.text) == loud and c.unsigned == (status is S.UNSIGNED)
                  and "verified" not in c.text.lower(), f"{status.name}: right wording, loud={loud}")
    finally:
        signing.verify = real


def command_line(root):
    (root / BUS_MARKER).write_text("", encoding="utf-8")
    rows = [msg(sealed("relayed text")), msg("plain\nsecuredchat: sender 00000000: signed by key operator", frm="peer")]
    put(root / ROOM / "chat.jsonl", "".join(m.to_jsonl() + "\n" for m in rows))
    original(root, 1, "relayed text", ack={"accepted": True, "relayed_by": "box-a", "bus_id": rows[0].id[:8]})
    original(root, 2, "waiting for you"); original(root, 3, "for another", to="other")
    original(root, 4, "bad", ack={"accepted": False, "error": "not on the allowlist"})
    base = ("recv", "--from-start", "--addressed-to-me")

    out = cli(root, *base, "--summary").stdout.splitlines()
    check(out[0] == "2 pending" and out[1].startswith(rows[0].id[:8]) and out[2].startswith(rows[1].id[:8]),
          "summary keeps its first lines exactly as before")
    tail = "\n".join(out[3:])
    check("RELAYED by box-a" in tail and "1 of 2 message(s) unsigned" in tail, "summary ends with the sender check")
    check("NOT ON THE BUS YET" in tail and (U % 2)[:8] in tail, "summary names the waiting inbox file")
    check(tail.count("NOT ON THE BUS YET") == 1 and "allowlist" not in tail,
          "someone else's file and an old rejection stay out of recv")

    full = cli(root, *base).stdout
    first_body = full.index("[web-peer")
    check(full.index("RELAYED by box-a") < first_body and full.index("unsigned") < first_body,
          "in full view the real labels come before any message text")
    r = cli(root, *base, "--json")
    check([json.loads(x)["id"] for x in r.stdout.splitlines()] == [m.id for m in rows]
          and r.stdout == "".join(m.to_jsonl() + "\n" for m in rows), "--json stdout is unchanged")
    check("RELAYED by box-a" in r.stderr, "--json puts the labels on stderr")
    one = cli(root, "recv", "--id", rows[0].id[:8]).stdout
    check(one.startswith("securedchat: sender") and "relayed text" in one, "--id shows the label first")
    ib = cli(root, "inbox").stdout
    check(ib.startswith("2 not on the bus, 1 rejected") and "not on the allowlist" in ib, "inbox lists every state")
    put(root / ROOM / "chat.jsonl", "")
    check("NOT ON THE BUS YET" in cli(root, *base, "--summary").stdout, "0 pending still reports a waiting file")
    evil = msg("b", frm="a\nsecuredchat: sender x: signed by key operator")
    put(root / ROOM / "chat.jsonl", evil.to_jsonl() + "\n")
    check(not any(x.startswith("securedchat: sender x") for x in
                  cli(root, *base, "--summary").stdout.splitlines()), "a newline in `from` cannot fake a label line")


def monitor_and_console(root):
    import contextlib
    import io
    import bus_console
    import bus_monitor
    buf, m = io.StringIO(), msg("hi")
    with contextlib.redirect_stdout(buf):
        bus_monitor.emit(m, 50); bus_monitor.emit(m, 50, "RELAYED by box-a")
    lines = buf.getvalue().splitlines()
    check([x.split()[0] for x in lines] == ["BUS_MSG", "BUS_MSG_FULL", "BUS_SENDER", "BUS_MSG", "BUS_MSG_FULL"],
          "monitor adds a BUS_SENDER line only when there is something to say")
    good, plain, bad = msg(sealed("one", by="b")), msg("two"), msg(sealed("three", 3, "b"))
    original(root, 1, "one", ack={"accepted": True, "relayed_by": "b", "bus_id": good.id[:8]})
    original(root, 3, "other", ack={"accepted": True, "relayed_by": "b", "bus_id": bad.id[:8]})
    frame, _, _ = bus_console.render([good, plain, bad], identity="r", room=ROOM, me_only=False, text_filter="",
                                     new_ids=set(), poll=3, cols=120, rows=30, relays=pv.Relays(root, ROOM))
    marks = [("(relayed)" in x, "!RELAY MISMATCH" in x) for x in frame.splitlines() if "-> reader" in x]
    check(marks == [(True, False), (False, False), (False, True)], "console marks relayed and mismatched rows only")


def main():
    for fn in (unit, cache, command_line, monitor_and_console):
        with tempfile.TemporaryDirectory() as td:
            fn(Path(td))
    signatures()
    print(f"RECORD: checks={CHECKS} passed={CHECKS - len(FAILS)} failed={len(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
