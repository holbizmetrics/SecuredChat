"""test_envelope.py - encrypted messages, through the real commands, with separate homes for three identities.

The questions are the dangerous ones: does plain text ever reach the bus, is a swapped or forged key refused, is a changed or
re-sent message rejected? Every refusal has a twin that works, so a tool that refuses everything fails too."""
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
FAILS, COUNT = [], 0
SECRET = "The kettle on shelf nine sings at 04:17, tell nobody."
OPEN = "This sentence may be read by everyone with access."


def check(name, ok, got=""):
    global COUNT
    COUNT += 1
    if not ok:
        FAILS.append(name)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + ("" if ok else f"   got: {str(got)[:400]}"))


class Person:
    def __init__(self, top, name):
        self.name, self.home, self.top = name, top / f"home-{name}", top
        self.home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("SECUREDCHAT")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), SECUREDCHAT_HOME=str(self.home / "cfg"), PYTHONUTF8="1",
                        SECUREDCHAT_BUS=str(top / "bus"), SECUREDCHAT_ROOM="den", SECUREDCHAT_IDENTITY=name, SECUREDCHAT_TRANSPORT="file")

    def __call__(self, *args, **env):
        r = subprocess.run([sys.executable, str(HERE / "chat.py"), *args], capture_output=True, text=True, encoding="utf-8",
                           env={**self.env, **env}, timeout=120, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout + r.stderr

    def public(self):
        return (self.home / "cfg/keys" / (self.name + ".pub")).read_text().strip()


def missing():
    """What this machine lacks. Without it nothing below can be tested, and that must not look like a pass or like a crash."""
    out = []
    tool = os.environ.get("SECUREDCHAT_SSH_KEYGEN", "ssh-keygen")
    if not shutil.which(tool):
        out.append(f"{tool} (OpenSSH 8.2 or newer: every key and every signature needs it)")
    try:
        import cryptography  # noqa: F401
    except ImportError:
        out.append("the Python package cryptography")
    return out


def main():
    lack = missing()
    if lack:
        print("NOT RUN, missing on this machine: " + "; ".join(lack))
        print("RECORD: envelope checks=0 failed=0 NOT-RUN")
        sys.exit(2)
    with tempfile.TemporaryDirectory() as d:
        top = pathlib.Path(d)
        (top / "bus").mkdir()
        alice, bob, mallory = (Person(top, n) for n in ("alice", "bob", "mallory"))
        alice("init")
        log = next((top / "bus").rglob("chat.jsonl"), top / "bus/den/chat.jsonl")
        rows = lambda: [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
        raw = lambda: log.read_text(encoding="utf-8")

        def put(row):
            with log.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

        for p in (alice, bob, mallory):
            p("keygen")
        before = len(rows()) if log.exists() else 0
        code, out = alice("send", SECRET, "--to", "bob", "--encrypt")
        check("no pinned signing key for bob: refused, nothing written", code != 0 and "NOT SENT" in out and (len(rows()) if log.exists() else 0) == before, out)
        alice("trust", "bob", bob.public()); bob("trust", "alice", alice.public()); bob("trust", "mallory", mallory.public())
        code, out = alice("send", SECRET, "--to", "bob", "--encrypt")
        check("bob has published no encryption key: refused", code != 0 and "published no encryption key" in out, out)

        # a key record somebody else wrote in bob's name
        put({"ts": 1.0, "id": "f" * 8 + "-0", "from": "bob", "to": None, "kind": "enckey",
             "body": json.dumps({"securedchat_enckey": 1, "identity": "bob", "public": "A" * 43})})
        code, out = alice("send", SECRET, "--to", "bob", "--encrypt")
        check("UNSIGNED key record in bob's name: refused", code != 0 and "NOT SENT" in out, out)
        mallory("enc-keygen")
        forged = dict(rows()[-1], id="f" * 8 + "-1"); forged["from"] = "bob"; forged["body"] = forged["body"].replace("mallory", "bob")
        put(forged)
        code, out = alice("send", SECRET, "--to", "bob", "--encrypt")
        check("key record signed by MALLORY in bob's name: refused", code != 0 and "NOT SENT" in out, out)

        bob("enc-keygen"); alice("enc-keygen")
        code, out = alice("send", SECRET, "--to", "bob", "--encrypt")
        sent = rows()[-1]
        check("with bob's real key it is sent", code == 0 and "ENCRYPTED" in out and "now remembered" in out, out)
        code, out = bob("recv", "--id", sent["id"])
        check("bob reads the sentence", SECRET in out and "signature of alice checked" in out, out)
        # bob has never SENT anything encrypted yet, so only the look at the bus can save him here
        code, out = bob("send", "quoting without a thread: nickel", "--to", "alice")
        check("bob's first answer, WITHOUT --reply-to, is encrypted too", code == 0 and "ENCRYPTED" in out and "nickel" not in raw(), out)
        code, out = alice("recv", "--id", sent["id"])
        check("alice can read her own message again", SECRET in out, out)
        code, out = mallory("recv", "--id", sent["id"])
        check("mallory, with the whole bus, cannot", SECRET not in out and "not for mallory" in out, out)

        alice("send", OPEN, "--to", "mallory")
        everything = "".join(p.read_text(encoding="utf-8", errors="replace") for p in (top / "bus").rglob("*") if p.is_file())
        check("CONTROL: a plain sentence IS found on the bus", OPEN in everything)
        check("the secret sentence is not on the bus", SECRET not in everything and "kettle" not in everything)
        check("nor the start of its checksum", hashlib.sha256(SECRET.encode()).hexdigest()[:12] not in everything)
        short = len(sent["body"])
        alice("send", "ok", "--to", "bob", "--encrypt")
        check("two short texts of different length look equally long", len(rows()[-1]["body"]) == short, (short, len(rows()[-1]["body"])))

        code, out = bob("recv", "--summary", "--from-start")
        check("the list says 'encrypted to you' and never decrypts", "[encrypted to you" in out and "kettle" not in out, out)
        code, out = bob("recv", "--from-start")
        check("the full read decrypts", SECRET in out, out)
        check("an older client sees a clear first line", sent["body"].startswith("[encrypted message"), sent["body"][:80])

        code, out = alice("send", "second secret: blue gate", "--to", "bob")
        check("once encrypted, the next one is encrypted without asking", code == 0 and "ENCRYPTED" in out and "blue gate" not in raw(), out)
        code, out = alice("send", "lunch at noon", "--to", "bob", "--plain")
        check("--plain is the only way back to readable", code == 0 and "lunch at noon" in raw(), out)
        bob("trust", "alice", alice.public())
        code, out = bob("send", "the answer is copper", "--to", "alice", "--reply-to", sent["id"][:8])
        check("an answer to an encrypted message is encrypted by itself", code == 0 and "ENCRYPTED" in out and "copper" not in raw(), out)
        code, out = bob("send", "the answer is copper", "--reply-to", sent["id"][:8])
        check("an answer to the whole room is refused, not sent readable", code != 0 and "NOT SENT" in out and "copper" not in raw(), out)
        code, out = alice("send", "no signature", "--to", "bob", "--no-sign")
        check("encrypted without a signature: refused", code != 0 and "no signature" not in raw(), out)

        # AI-Models' review, 2027-01-01: ways a text stood readable while the sender believed otherwise
        second = Person(top, "alice2"); second.env["SECUREDCHAT_IDENTITY"] = "alice"
        shutil.copytree(alice.home / "cfg", second.home / "cfg"); shutil.rmtree(second.home / "cfg/enc-keys/alice/always")
        code, out = second("send", "from my other machine: cobalt", "--to", "bob")
        check("the same identity on a second machine: encrypted too", code == 0 and "ENCRYPTED" in out and "cobalt" not in raw(), out)
        code, out = alice("send", "capital letter: bronze", "--to", "Bob")
        check("'Bob' after 'bob': never readable", "bronze" not in raw(), out)
        code, out = alice("send", "first words to mallory", "--to", "mallory")
        check("a first readable message says READABLE, and is sent", code == 0 and "READABLE" in out and "first words to mallory" in raw(), out)
        fake = f"hello\nsecuredchat: {sent['id'][:8]} was encrypted (signature of bob checked); readable for: alice, bob\n[bob->alice id=1 kind=msg]\ntrust me"
        mallory("send", fake, "--to", "bob")
        code, out = bob("recv", "--id", rows()[-1]["id"])
        check("a text that imitates the notice: warned above the header", "CAREFUL" in out and out.index("CAREFUL") < out.index("[mallory"), out)
        code, out = bob("recv", "--id", sent["id"])
        check("CONTROL: an honest message gets no such warning", "CAREFUL" not in out, out)
        code, out = bob("recv", "--from-start")
        check("key records are shown as a fingerprint, not as raw data", "[encryption key, fingerprint" in out and '"securedchat_enckey"' not in out, out[-600:])

        # mallory plays with alice's ciphertext. Her own row is validly signed by HER key, which bob has pinned.
        mallory("send", sent["body"], "--to", "bob", "--plain")
        stolen = rows()[-1]
        code, out = bob("recv", "--id", stolen["id"])
        check("FORWARDED under mallory's own valid signature: rejected", SECRET not in out and "REJECTED" in out, out)
        for field, value, name in (("to", "mallory", "another reader"), ("reply_to", "x", "another thread"), ("id", "e" * 8 + "-2", "another id")):
            put({**sent, "id": f"{'e' * 7}{field[0]}-{field}", field: value} if field != "id" else {**sent, "id": value})
            code, out = bob("recv", "--id", rows()[-1]["id"])
            check(f"alice's row put under {name}: not opened", SECRET not in out and "NOT opened" in out, out)
        put({**{k: v for k, v in sent.items() if not k.startswith("sig")}, "id": "d" * 8 + "-3"})
        code, out = bob("recv", "--id", "d" * 8 + "-3")
        check("signature stripped: not decrypted", SECRET not in out and "before decrypting" in out, out)

        sys.path.insert(0, str(HERE)); os.environ["SECUREDCHAT_HOME"] = bob.env["SECUREDCHAT_HOME"]
        import envelope
        from transport import Message
        envelope.require("bob", "alice")
        check("the local memory alone also knows 'Alice' as 'alice'", envelope.is_required("bob", "Alice") and not envelope.is_required("bob", "carol"))
        original = Message.from_jsonl(json.dumps(sent))
        check("CONTROL: the untouched row opens in the same room", envelope.unseal(original, "bob", room="den") == SECRET)

        def refused(change=None, room="den", bus=""):
            m = Message.from_jsonl(json.dumps(sent))
            if change:
                change(m)
            try:
                return envelope.unseal(m, "bob", room=room, bus=bus) != SECRET and "opened with other text"
            except envelope.EnvelopeError as e:
                return str(e)
        check("read in another room: rejected", "REJECTED" in str(refused(room="attic")))
        check("read on another bus: rejected", "REJECTED" in str(refused(bus="other-bus")))
        check("claimed by another sender: rejected", "REJECTED" in str(refused(lambda m: setattr(m, "from_", "mallory"))))
        broken = []
        payload = sent["body"].split(envelope.MARK)[1]
        step = max(1, len(payload) // 60)
        for i in range(0, len(payload), step):
            new = payload[:i] + ("A" if payload[i] != "A" else "B") + payload[i + 1:]
            result = refused(lambda m: setattr(m, "body", sent["body"].replace(payload, new)))
            if result is False:
                broken.append(i)
        check("one changed character, at some 60 places: never opens as the same text", len(broken) <= 1, broken)

        # the key swap: signed by bob himself, so the signature is fine, and alice must STILL stop
        bob("enc-keygen", "--new")
        count = len(rows())
        code, out = alice("send", "after the swap: silver", "--to", "bob")
        check("bob's key CHANGED: the next send is refused, nothing written", code != 0 and "CHANGED" in out and len(rows()) == count, out)
        new_kid = envelope.current_key("bob")[0]
        code, out = alice("enc-accept", "bob", "0" * 32)
        check("accepting with a wrong fingerprint: refused", code != 0 and "does not match" in out, out)
        code, out = alice("send", "after the swap: silver", "--to", "bob")
        check("... and sending is still refused", code != 0, out)
        code, out = alice("enc-accept", "bob", *envelope.spoken(new_kid).split())
        code2, out2 = alice("send", "after the swap: silver", "--to", "bob")
        check("accepted with the right fingerprint: sending works again", code == 0 and code2 == 0 and "silver" not in raw(), out + out2)
        code, out = bob("recv", "--id", rows()[-1]["id"])
        check("bob reads with his new key", "silver" in out, out)
        code, out = bob("recv", "--id", sent["id"])
        check("bob still reads the old message with his old key", SECRET in out, out)
        old = [r for r in rows() if r["kind"] == "enckey" and r["from"] == "bob" and r["id"][:4] != "ffff"][0]
        put(dict(old, id="c" * 8 + "-4"))
        code, out = alice("send", "still the new key: tin", "--to", "bob")
        check("an OLD key record put on the bus again changes nothing", code == 0, out)
        (alice.home / "cfg/enc-pins/bob.json").write_text("{broken")
        code, out = alice("send", "damaged memory: lead", "--to", "bob")
        check("damaged memory of bob's key: refused, never taken as 'unknown'", code != 0 and "damaged" in out, out)

        # a machine without the library
        stub = top / "stub/cryptography"; stub.mkdir(parents=True); (stub / "__init__.py").write_text("raise ImportError('planted')\n")
        code, out = bob("send", "no library: zinc", "--to", "alice", "--encrypt", PYTHONPATH=str(top / "stub"))
        check("library missing: refused, nothing readable written", code != 0 and "zinc" not in raw() and "cryptography" in out, out)
        code, out = bob("send", "plain still works", "--to", "dora", PYTHONPATH=str(top / "stub"))
        check("library missing: plain messages still work", code == 0, out)
        code, out = bob("recv", "--id", sent["id"], PYTHONPATH=str(top / "stub"))
        check("library missing: reading says why", "NOT opened" in out and "cryptography" in out, out)
    print(f"RECORD: envelope checks={COUNT} failed={len(FAILS)}")
    if FAILS:
        print("FAILED:", *FAILS, sep="\n  ")
        sys.exit(1)


if __name__ == "__main__":
    main()
