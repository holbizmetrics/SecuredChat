#!/usr/bin/env python3
"""Tests for the SecuredChat CLI hardening pass.

Covers the four structural findings fixed in chat.py / transport.py:
  #1 cursor scoped per (identity, room) + legacy-global read fallback
  #2 from-vs-git-author verification (warn keeps, strict drops, unverifiable kept)
  #3 recv takes the repo lock (smoke: recv still works under the lock)
  #4 archive-aware reads + compact roundtrip (no loss) + cursor fast-path

Self-contained: builds throwaway git repos in a temp dir, no remote, no pytest.
Run:  python test_chat.py    (exit 0 = all pass, 1 = a failure)
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import chat  # noqa: E402
import signing  # noqa: E402
from transport import (  # noqa: E402
    BUS_MARKER, FileBusTransport, GitBusTransport, Message, WebRTCTransport,
)

_failures: list[str] = []
_passed = 0


def check(cond: bool, label: str) -> None:
    global _passed
    if cond:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failures.append(label)
        print(f"  FAIL  {label}")


def _git(repo: Path, *args: str, **kw: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True, **kw)


def make_bus(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@securedchat")
    _git(repo, "config", "user.name", "test")
    (repo / BUS_MARKER).write_text("test bus\n")
    _git(repo, "add", BUS_MARKER)
    _git(repo, "commit", "-q", "-m", "init bus")
    return repo


def send(t, from_: str, body: str, to: str | None = None) -> Message:
    m = Message.new(from_=from_, to=to, body=body)
    t.send(m)
    return m


def make_file_bus(root: Path, name: str) -> Path:
    """A plain (NON-git) bus directory for the file transport."""
    d = root / name
    d.mkdir(parents=True)
    (d / BUS_MARKER).write_text("test file bus\n")
    return d


# --------------------------------------------------------------------------- #
def test_cursor_scoping(root: Path) -> None:
    print("test_cursor_scoping (R1: scoped only, no blanket legacy inheritance)")
    cfg = root / "cfghome" / ".config" / "securedchat"
    # Redirect chat.py's cursor globals at module level (used by the helpers).
    chat.CONFIG_DIR = cfg
    chat.LEGACY_LAST_SEEN_FILE = cfg / "last-seen-id"
    chat.CURSOR_DIR = cfg / "cursors"

    # No cursor anywhere yet.
    check(chat._read_last_seen("windows-claude", "relay") is None, "absent scoped cursor -> None")

    # R1: a legacy global cursor is NOT blanket-inherited by _read_last_seen.
    chat.LEGACY_LAST_SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    chat.LEGACY_LAST_SEEN_FILE.write_text("legacy-id\n")
    check(chat._read_last_seen("windows-claude", "relay") is None,
          "scoped read does NOT inherit the legacy global (R1 fix)")

    # Scoped cursor reads back; different identities/rooms are independent.
    chat._write_last_seen("windows-claude", "relay", "scoped-A")
    check(chat._read_last_seen("windows-claude", "relay") == "scoped-A", "scoped cursor read back")
    chat._write_last_seen("phone-claude", "relay", "scoped-B")
    check(chat._read_last_seen("windows-claude", "relay") == "scoped-A",
          "windows cursor unaffected by phone mark-seen (no clobber)")
    check(chat._read_last_seen("phone-claude", "relay") == "scoped-B", "phone cursor independent")
    check(chat._read_last_seen("windows-claude", "other-room") is None,
          "new room -> None, NOT a stranger's legacy cursor (R1 fix)")

    # Sanitization keeps exotic names inside CURSOR_DIR.
    p = chat._cursor_file("a/b..c", "r m")
    check(chat.CURSOR_DIR in p.parents, "exotic identity/room stays under CURSOR_DIR")


def test_resolve_since_migration(root: Path) -> None:
    print("test_resolve_since_migration (R1: resolve-checked legacy adoption)")
    cfg = root / "cfghome2" / ".config" / "securedchat"
    chat.CONFIG_DIR = cfg
    chat.LEGACY_LAST_SEEN_FILE = cfg / "last-seen-id"
    chat.CURSOR_DIR = cfg / "cursors"

    repo = make_bus(root, "bus_migrate")
    t = GitBusTransport(repo, "relay", "alice")
    msgs = [send(t, "alice", f"m{i}") for i in range(3)]

    # No scoped cursor, no legacy -> None (full history).
    check(chat._resolve_since(t, "alice", "relay") is None, "no cursor + no legacy -> None")

    # A legacy id that does NOT resolve in this room is NOT inherited (R1).
    chat.LEGACY_LAST_SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    chat.LEGACY_LAST_SEEN_FILE.write_text("0" * 36 + "\n")
    check(chat._resolve_since(t, "alice", "relay") is None,
          "unresolvable legacy id is NOT inherited")

    # A legacy id that DOES resolve here is adopted + persisted scoped (migration).
    chat.LEGACY_LAST_SEEN_FILE.write_text(msgs[0].id + "\n")
    check(chat._resolve_since(t, "alice", "relay") == msgs[0].id, "resolvable legacy id adopted")
    check(chat._read_last_seen("alice", "relay") == msgs[0].id,
          "adopted legacy persisted as scoped cursor")

    # PCLA row 390: a legacy id that survives ONLY in archive/ is NOT adopted by a
    # fresh identity (it would replay the whole room since the compaction), while
    # the same mechanism still adopts an id that is in the LIVE log (the control:
    # that adoption is the migration this code exists for).
    more = [send(t, "alice", f"m{i}") for i in range(3, 6)]
    t.compact(keep_last=3)  # m0..m2 -> archive/, m3..m5 stay live
    check(t._id_resolves(msgs[0].id, include_archive=True) is True
          and t._id_resolves(msgs[0].id, include_archive=False) is False,
          "planted id really is archive-only (resolves with archive, not without)")
    chat.LEGACY_LAST_SEEN_FILE.write_text(msgs[0].id + "\n")
    check(chat._resolve_since(t, "bob", "relay") is None,
          "fresh identity + archive-only legacy id -> None (anchors at HEAD, not a replay)")
    check(chat._read_last_seen("bob", "relay") is None,
          "archive-only legacy id NOT persisted as bob's scoped cursor")
    chat.LEGACY_LAST_SEEN_FILE.write_text(more[0].id + "\n")
    check(chat._resolve_since(t, "bob", "relay") == more[0].id,
          "control: live-log legacy id is still adopted by a fresh identity")
    check(chat._read_last_seen("bob", "relay") == more[0].id,
          "control: live-log adoption persisted scoped")


def test_recv_since_and_fastpath(root: Path) -> None:
    print("test_recv_since_and_fastpath")
    repo = make_bus(root, "bus_recv")
    t = GitBusTransport(repo, "relay", "alice")
    msgs = [send(t, "alice", f"m{i}") for i in range(6)]

    got = t.recv(since_id=None)
    check([m.id for m in got] == [m.id for m in msgs], "recv(None) returns all in order")

    after2 = t.recv(since_id=msgs[2].id)  # full uuid -> fast path
    check([m.id for m in after2] == [m.id for m in msgs[3:]], "recv(full id) returns tail")

    # Short prefix (full-history path) resolves the same tail.
    after2p = t.recv(since_id=msgs[2].id[:8])
    check([m.id for m in after2p] == [m.id for m in msgs[3:]], "recv(prefix) returns tail")

    # Stale full-length cursor -> nothing (no backlog replay).
    bogus = "0" * 36
    check(t.recv(since_id=bogus) == [], "stale full-length cursor -> []")


def test_compact_roundtrip(root: Path) -> None:
    print("test_compact_roundtrip")
    repo = make_bus(root, "bus_compact")
    t = GitBusTransport(repo, "relay", "alice")
    msgs = [send(t, "alice", f"m{i}") for i in range(10)]

    n = t.compact(keep_last=3)
    check(n == 7, "compact archived 7 of 10")

    active_lines = (repo / "relay" / "chat.jsonl").read_text().splitlines()
    check(len(active_lines) == 3, "active file holds only kept tail (3)")
    check((repo / "relay" / "archive").is_dir(), "archive dir created")

    allm = t.recv(since_id=None)
    check([m.id for m in allm] == [m.id for m in msgs], "recv(None) returns all 10 after compact (no loss, in order)")

    # Cursor pointing at an ARCHIVED message still resolves (full-history path).
    after_arch = t.recv(since_id=msgs[2].id)
    check([m.id for m in after_arch] == [m.id for m in msgs[3:]],
          "archived cursor spans archive->active correctly")

    # Cursor in the active tail uses the fast path and returns the right tail.
    after_kept = t.recv(since_id=msgs[8].id)
    check([m.id for m in after_kept] == [msgs[9].id], "kept-tail cursor fast path")

    # recv --id equivalent finds an archived message.
    full = t.recv(since_id=None)
    found = [m for m in full if m.id.startswith(msgs[1].id[:8])]
    check(len(found) == 1 and found[0].body == "m1", "recv --id finds archived message")

    # Second compaction segment sorts after the first (chronological stitching).
    for i in range(10, 14):
        send(t, "alice", f"m{i}")
    t.compact(keep_last=2)
    allm2 = t.recv(since_id=None)
    check([m.body for m in allm2] == [f"m{i}" for i in range(14)],
          "two compactions preserve full chronological order")


def test_from_verification(root: Path) -> None:
    print("test_from_verification")
    repo = make_bus(root, "bus_verify")
    t = GitBusTransport(repo, "relay", "alice")

    legit = send(t, "alice", "legit")  # commit author == alice == from

    # Spoof: from=alice but committed by mallory.
    spoof = Message.new(from_="alice", to=None, body="spoofed")
    chat_file = repo / "relay" / "chat.jsonl"
    with chat_file.open("a", encoding="utf-8") as f:
        f.write(spoof.to_jsonl() + "\n")
    _git(repo, "add", "relay/chat.jsonl")
    _git(repo, "-c", "user.name=mallory", "-c", "user.email=mallory@x",
         "commit", "-q", "-m", f"chat: relay {spoof.id[:8]}")

    # Unverifiable: a line whose commit subject doesn't follow the chat pattern.
    unk = Message.new(from_="alice", to=None, body="manual")
    with chat_file.open("a", encoding="utf-8") as f:
        f.write(unk.to_jsonl() + "\n")
    _git(repo, "add", "relay/chat.jsonl")
    _git(repo, "-c", "user.name=bob", "-c", "user.email=bob@x",
         "commit", "-q", "-m", "manual edit not following pattern")

    amap = t.commit_author_map()
    check(amap.get(legit.id[:8]) == "alice", "author map: legit -> alice")
    check(amap.get(spoof.id[:8]) == "mallory", "author map: spoof -> mallory")
    check(unk.id[:8] not in amap, "author map: unverifiable absent")

    allm = t.recv(since_id=None)
    warn = chat._verify_from(t, allm, strict=False)
    check([m.id for m in warn] == [m.id for m in allm], "warn keeps all (incl spoof + unverifiable)")

    strict = chat._verify_from(t, allm, strict=True)
    ids = {m.id for m in strict}
    check(legit.id in ids and unk.id in ids and spoof.id not in ids,
          "strict drops spoof, keeps legit + unverifiable")


def test_gitattributes(root: Path) -> None:
    print("test_gitattributes (H1: merge=union driver)")
    repo = make_bus(root, "bus_ga")
    t = GitBusTransport(repo, "relay", "alice")
    send(t, "alice", "first")  # send ensures + commits .gitattributes

    ga = repo / ".gitattributes"
    text = ga.read_text(encoding="utf-8") if ga.exists() else ""
    check("chat.jsonl merge=union" in text, ".gitattributes has chat.jsonl merge=union")
    check("chat-*.jsonl merge=union" in text, ".gitattributes has chat-*.jsonl merge=union")
    tracked = _git(repo, "ls-files").stdout.split()
    check(".gitattributes" in tracked, ".gitattributes is committed/tracked")
    check(t._ensure_gitattributes() is False, "_ensure_gitattributes idempotent (no rewrite)")


def test_id_resolves_and_dedup(root: Path) -> None:
    print("test_id_resolves_and_dedup (A1 helper + read dedup)")
    repo = make_bus(root, "bus_dedup")
    t = GitBusTransport(repo, "relay", "alice")
    msgs = [send(t, "alice", f"m{i}") for i in range(4)]
    t.compact(keep_last=2)  # archive m0,m1 ; keep m2,m3

    check(t._id_resolves(msgs[0].id) is True, "_id_resolves True for archived id")
    check(t._id_resolves("0" * 36) is False, "_id_resolves False for stale id")

    # Force a duplicate: append an archived message's line back into the active
    # file (simulates a union-merge of compaction vs concurrent append).
    chat_file = repo / "relay" / "chat.jsonl"
    with chat_file.open("a", encoding="utf-8") as f:
        f.write(msgs[0].to_jsonl() + "\n")
    _git(repo, "add", "relay/chat.jsonl")
    _git(repo, "commit", "-q", "-m", "simulate dup line")

    got = t.recv(since_id=None)
    ids = [m.id for m in got]
    check(ids == [m.id for m in msgs], "duplicate line across archive+active collapses to one (dedup)")
    check(len(ids) == len(set(ids)), "no duplicate ids returned")


def test_watch_reanchor(root: Path) -> None:
    print("test_watch_reanchor (A1: watch survives a stale cursor)")
    repo = make_bus(root, "bus_watch")
    t = GitBusTransport(repo, "relay", "alice")
    for i in range(3):
        send(t, "alice", f"m{i}")

    out: "queue.Queue[Message]" = queue.Queue()

    def run():
        try:
            for m in t.watch(poll_seconds=0.2, since_id="0" * 36):  # start STALE
                out.put(m)
                return  # one emission is enough to prove re-anchor
        except Exception:
            pass

    th = threading.Thread(target=run, daemon=True)
    th.start()
    time.sleep(0.6)  # let it detect stale + re-anchor to head
    new = send(t, "bob", "after-reanchor")
    try:
        m = out.get(timeout=4)
        check(m.id == new.id, "watch re-anchored on stale cursor and emitted the new message")
    except queue.Empty:
        check(False, "watch re-anchored on stale cursor and emitted the new message (timed out)")
    th.join(timeout=1)


class MonitorReader:
    """Drain a subprocess's stdout in a thread so a test can WAIT FOR A MARKER
    instead of sleeping a fixed interval.

    WHY: test_bus_monitor used `time.sleep(1.2)` as its synchronization primitive
    before asserting MONITOR_READY had been printed. A fixed sleep is a bet on the
    machine, not a check -- on a thermally-throttled tablet 1.2s was not always
    enough for a second python interpreter to start, and the suite failed 3 runs
    out of 5 (2026-08-31) with nothing whatever wrong in bus_monitor.py.

    SAFE, and only because of the print ORDER in bus_monitor.py: the startup
    summary (STARTUP_SUMMARY / STARTUP_PENDING, ~line 183) is printed BEFORE
    MONITOR_READY (~line 194). So waiting for MONITOR_READY cannot make the
    "--startup-summary 0 suppressed it" assertion vacuous -- if a summary were
    going to appear, it already has by the time we stop waiting. If that order
    ever flips, this helper stops being sound for the negative assertion.
    """

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.lines: list[str] = []
        self._eof = threading.Event()
        self._th = threading.Thread(target=self._drain, daemon=True)
        self._th.start()

    def _drain(self) -> None:
        try:
            for line in self.proc.stdout:  # type: ignore[union-attr]
                self.lines.append(line)
        finally:
            self._eof.set()

    def wait_for(self, needle: str, timeout: float = 20.0) -> bool:
        """True once `needle` appears in the output. False on timeout, and False
        on process exit without it -- never True merely because it stopped."""
        deadline = time.monotonic() + timeout
        while True:
            if any(needle in l for l in list(self.lines)):
                return True
            if self._eof.is_set() or time.monotonic() > deadline:
                return any(needle in l for l in list(self.lines))
            time.sleep(0.05)

    def stop(self, timeout: float = 5.0) -> str:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._th.join(timeout=timeout)
        return "".join(self.lines)


def test_bus_monitor(root: Path) -> None:
    print("test_bus_monitor (Claude-session background watcher)")
    repo = make_bus(root, "bus_mon")
    t = GitBusTransport(repo, "relay", "alice")
    old = send(t, "alice", "before-monitor", to="bob")  # backlog: summary only, never a BUS_MSG

    proc = subprocess.Popen(
        [sys.executable, str(HERE / "bus_monitor.py"),
         "--bus", str(repo), "--room", "relay", "--identity", "bob", "--poll", "0.2"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    reader = MonitorReader(proc)
    try:
        started = reader.wait_for("MONITOR_READY")   # start + anchor to head
        # `own` FIRST: the monitor emits a poll batch in id order, so once we have
        # seen `new` emitted, `own` was necessarily already read and filtered. The
        # reverse order would let "own.id not in out" pass merely because own had
        # not been polled yet -- a negative assertion made vacuous by timing.
        own = send(t, "bob", "my own echo")  # from self -> must be filtered out
        new = send(t, "alice", "hello-bob", to="bob")
        reader.wait_for(new.id[:8])                  # let it poll (0.2s) and emit
    finally:
        out = reader.stop()

    bus_msg_lines = [l for l in out.splitlines() if l.startswith("BUS_MSG")]
    check(started and "MONITOR_READY" in out, "monitor emits MONITOR_READY at startup")
    check(new.id[:8] in out and "BUS_MSG" in out, "monitor emits BUS_MSG for a new addressed message")
    check(not any(old.id[:8] in l for l in bus_msg_lines),
          "monitor anchors to head (backlog never replayed as BUS_MSG)")
    check(any(l.startswith("STARTUP_PENDING") and old.id[:8] in l for l in out.splitlines()),
          "backlog addressed to me surfaces once in the bounded startup summary")
    check(own.id[:8] not in out, "monitor excludes my own messages by default")

    # --startup-summary 0 must make the pre-start message vanish entirely; this is
    # the case that fails if the summary ever stops being opt-out.
    proc0 = subprocess.Popen(
        [sys.executable, str(HERE / "bus_monitor.py"),
         "--bus", str(repo), "--room", "relay", "--identity", "bob",
         "--poll", "0.2", "--startup-summary", "0"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    reader0 = MonitorReader(proc0)
    try:
        ready0 = reader0.wait_for("MONITOR_READY")
    finally:
        out0 = reader0.stop()
    check(ready0 and old.id[:8] not in out0,
          "--startup-summary 0 suppresses the backlog summary entirely")


def test_presence(root: Path) -> None:
    print("test_presence (liveness heartbeat)")
    repo = make_bus(root, "bus_presence")
    ta = GitBusTransport(repo, "relay", "alice")
    tb = GitBusTransport(repo, "relay", "bob")
    ta.announce_presence()
    tb.announce_presence()

    rows = ta.read_presence()
    idents = {r["identity"] for r in rows}
    check(idents == {"alice", "bob"}, "presence lists all announced identities")
    check(all(r["age"] < 60 for r in rows), "fresh presence has small age")

    # Re-announce alice → still exactly one alice record (overwrite, not append).
    ta.announce_presence()
    rows2 = ta.read_presence()
    check(sum(1 for r in rows2 if r["identity"] == "alice") == 1,
          "presence is one-file-per-identity (overwritten, not appended)")

    # Presence must not pollute the chat log.
    chat = repo / "relay" / "chat.jsonl"
    check((not chat.exists()) or "presence" not in chat.read_text(encoding="utf-8"),
          "presence does not pollute chat.jsonl")

    # A presence file exists per identity under presence/.
    pdir = repo / "relay" / "presence"
    check(pdir.is_dir() and (pdir / "alice.json").exists() and (pdir / "bob.json").exists(),
          "presence/<identity>.json files created")


def test_leases(root: Path) -> None:
    print("test_leases (task claim/lease coordination, git transport)")
    repo = make_bus(root, "bus_leases")
    ta = GitBusTransport(repo, "relay", "alice")
    tb = GitBusTransport(repo, "relay", "bob")

    r = ta.acquire_lease("work-1", ttl=60)
    check(r["status"] == "acquired" and r["holder"] == "alice", "first claimer acquires")

    r = tb.acquire_lease("work-1", ttl=60)
    check(r["status"] == "conflict" and r["holder"] == "alice",
          "second claimer is refused and sees the holder")

    lf = repo / "relay" / "leases" / "work-1__alice.json"
    first = json.loads(lf.read_text(encoding="utf-8"))
    time.sleep(0.02)
    r = ta.acquire_lease("work-1", ttl=60)
    second = json.loads(lf.read_text(encoding="utf-8"))
    check(r["status"] == "renewed", "holder re-claim renews")
    check(second["claimed_at"] == first["claimed_at"] and second["ts"] >= first["ts"],
          "renew preserves claimed_at, advances ts")
    check(len(list((repo / "relay" / "leases").glob("work-1__*.json"))) == 1,
          "one lease file per (work-id, identity) — overwritten, not appended")

    rows = ta.read_leases()
    held = [x for x in rows if x["work_id"] == "work-1"]
    check(len(held) == 1 and held[0]["holder"] == "alice" and held[0]["alive"],
          "read_leases resolves the holder")

    r = tb.acquire_lease("work-2", ttl=60)
    check(r["status"] == "acquired" and r["holder"] == "bob", "a different work-id is independent")

    ta.acquire_lease("work-3", ttl=0.05)
    time.sleep(0.1)
    check(ta._resolve_holder("work-3") is None, "expired lease (age>ttl) frees the work-id")
    r = tb.acquire_lease("work-3", ttl=60)
    check(r["status"] == "acquired" and r["holder"] == "bob", "expired lease is reclaimable by another")

    r = ta.release_lease("work-1")
    check(r["status"] == "released", "holder can release")
    r = tb.acquire_lease("work-1", ttl=60)
    check(r["status"] == "acquired" and r["holder"] == "bob", "released lease is reclaimable")

    chatf = repo / "relay" / "chat.jsonl"
    check((not chatf.exists()) or "lease" not in chatf.read_text(encoding="utf-8"),
          "leases do not pollute chat.jsonl")


def test_leases_file(root: Path) -> None:
    print("test_leases_file (b1 leases, no git)")
    busdir = make_file_bus(root, "filebus_leases")
    ta = FileBusTransport(busdir, "relay", "alice")
    tb = FileBusTransport(busdir, "relay", "bob")
    check(ta.acquire_lease("w", ttl=60)["status"] == "acquired", "file: first claimer acquires")
    check(tb.acquire_lease("w", ttl=60)["status"] == "conflict", "file: second claimer refused")
    check(ta.release_lease("w")["status"] == "released", "file: holder releases")
    check(tb.acquire_lease("w", ttl=60)["status"] == "acquired", "file: reclaim after release")
    check(not (busdir / ".git").exists(), "file leases create no .git")


def test_delivery_ack(root: Path) -> None:
    print("test_delivery_ack (kind=ack receipts + delivered query)")
    repo = make_bus(root, "bus_ack")
    ta = GitBusTransport(repo, "relay", "alice")
    tb = GitBusTransport(repo, "relay", "bob")
    tc = GitBusTransport(repo, "relay", "carol")

    m = send(ta, "alice", "please process X")  # broadcast
    # bob + carol acknowledge: kind=ack, reply_to=m.id (what `ack` / `recv --ack` emit)
    tb.send(Message.new(from_="bob", to="alice", body="", kind="ack", reply_to=m.id))
    tc.send(Message.new(from_="carol", to="alice", body="", kind="ack", reply_to=m.id))

    allm = ta.recv(since_id=None)
    acks = [x for x in allm if x.kind == "ack" and (x.reply_to or "") == m.id]
    check({x.from_ for x in acks} == {"bob", "carol"},
          "delivered: both receipts attributed to the right message")
    one = acks[0]
    check(one.kind == "ack" and one.reply_to == m.id and one.body == "",
          "ack message shape (kind=ack, reply_to set, empty body)")

    m2 = send(ta, "alice", "second")
    acks2 = [x for x in ta.recv(since_id=None) if x.kind == "ack" and (x.reply_to or "") == m2.id]
    check(acks2 == [], "delivered: an un-acked message has no receipts")


def test_identity_validation(root: Path) -> None:
    print("test_identity_validation (R4: reject metachars in identity/room)")
    repo = make_bus(root, "bus_valid")
    ok = GitBusTransport(repo, "relay", "windows-claude")
    check(ok.identity == "windows-claude", "valid identity accepted")
    for bad in ["bad room", "a\nb", "x=y", "../escape", ""]:
        try:
            GitBusTransport(repo, "relay", bad)
            check(False, f"invalid identity {bad!r} should be rejected")
        except RuntimeError:
            check(True, f"invalid identity {bad!r} rejected")
    try:
        GitBusTransport(repo, "bad room", "alice")
        check(False, "invalid room should be rejected")
    except RuntimeError:
        check(True, "invalid room rejected")


def test_file_transport(root: Path) -> None:
    print("test_file_transport (b1: shared-dir JSONL, no git, no server)")
    busdir = make_file_bus(root, "filebus")
    ta = FileBusTransport(busdir, "relay", "alice")
    tb = FileBusTransport(busdir, "relay", "bob")

    check(not (busdir / ".git").exists(), "file transport creates no .git (truly gitless)")

    msgs = [send(ta, "alice", f"m{i}") for i in range(5)]
    got = tb.recv(since_id=None)
    check([m.id for m in got] == [m.id for m in msgs], "file recv(None) returns all in order")

    # Two identities exchange through the same directory.
    b = send(tb, "bob", "hi alice", to="alice")
    seen_by_alice = ta.recv(since_id=None)
    check(seen_by_alice[-1].id == b.id and seen_by_alice[-1].from_ == "bob",
          "second identity's message visible to the first via the shared dir")

    # Cursor semantics: full-length fast path, short prefix, stale -> [].
    after2 = tb.recv(since_id=msgs[2].id)
    check([m.id for m in after2] == [m.id for m in msgs[3:]] + [b.id], "file recv(full id) returns tail")
    after2p = tb.recv(since_id=msgs[2].id[:8])
    check([m.id for m in after2p] == [m.id for m in msgs[3:]] + [b.id], "file recv(prefix) returns tail")
    check(tb.recv(since_id="0" * 36) == [], "file stale full-length cursor -> [] (no backlog replay)")

    check(ta.last_pull_ok is True, "file transport last_pull_ok stays True (no remote to be stale against)")

    # Compact roundtrip: archive, no loss, order preserved, cursor still spans.
    n = ta.compact(keep_last=2)
    check(n == 4, "file compact archived 4 of 6")
    active_lines = (busdir / "relay" / "chat.jsonl").read_text().splitlines()
    check(len(active_lines) == 2, "file active holds only kept tail (2)")
    check((busdir / "relay" / "archive").is_dir(), "file archive dir created")
    allm = tb.recv(since_id=None)
    check([m.id for m in allm] == [m.id for m in msgs] + [b.id], "file recv(None) intact after compact (no loss)")
    after_arch = tb.recv(since_id=msgs[1].id)
    check([m.id for m in after_arch] == [m.id for m in msgs[2:]] + [b.id],
          "file archived cursor spans archive->active")

    # Presence (overwrite-per-identity, no commit, no chat pollution).
    ta.announce_presence()
    tb.announce_presence()
    rows = ta.read_presence()
    check({r["identity"] for r in rows} == {"alice", "bob"}, "file presence lists all identities")
    ta.announce_presence()
    rows2 = ta.read_presence()
    check(sum(1 for r in rows2 if r["identity"] == "alice") == 1, "file presence one-file-per-identity")

    # verify-from degrades gracefully: no commits -> empty map -> keep all.
    check(ta.commit_author_map() == {}, "file commit_author_map empty (nothing to verify)")
    kept = chat._verify_from(ta, allm, strict=True)
    check([m.id for m in kept] == [m.id for m in allm], "file verify-from strict keeps all (unverifiable)")

    # watch (shared poll loop) emits a newly appended message past the anchor.
    out: "queue.Queue[Message]" = queue.Queue()
    tw = FileBusTransport(busdir, "relay", "carol")
    anchor = allm[-1].id

    def run():
        try:
            for m in tw.watch(poll_seconds=0.2, since_id=anchor):
                out.put(m)
                return
        except Exception:
            pass

    th = threading.Thread(target=run, daemon=True)
    th.start()
    time.sleep(0.4)
    newm = send(ta, "alice", "live-after-watch")
    try:
        emitted = out.get(timeout=4)
        check(emitted.id == newm.id, "file watch emits a newly appended message")
    except queue.Empty:
        check(False, "file watch emits a newly appended message (timed out)")
    th.join(timeout=1)

    # Identity/room validation inherited from the shared base.
    for bad in ["bad room", "x=y", "../escape", ""]:
        try:
            FileBusTransport(busdir, "relay", bad)
            check(False, f"file: invalid identity {bad!r} should be rejected")
        except RuntimeError:
            check(True, f"file: invalid identity {bad!r} rejected")


def test_webrtc_signaling_guard(root: Path) -> None:
    print("test_webrtc_signaling_guard (b2: malformed SDP frames skipped; no aiortc needed)")
    import asyncio
    sigdir = make_file_bus(root, "wsig2")
    ta = WebRTCTransport(FileBusTransport(sigdir, "relay", "alice"),
                         "relay", "alice", state_dir=root / "wg")
    sb = FileBusTransport(sigdir, "relay", "bob")
    # A rogue/garbled, a well-addressed-but-malformed, then a valid answer.
    sb.send(Message.new("bob", "alice", "not json at all", kind=WebRTCTransport.SIGNAL_ANSWER))
    sb.send(Message.new("bob", "alice", json.dumps({"foo": 1}), kind=WebRTCTransport.SIGNAL_ANSWER))
    sb.send(Message.new("bob", "alice", json.dumps({"sdp": "v=0", "type": "answer"}),
                        kind=WebRTCTransport.SIGNAL_ANSWER))
    desc = asyncio.run(ta._await_signal(WebRTCTransport.SIGNAL_ANSWER, "bob", timeout=5))
    check(desc == {"sdp": "v=0", "type": "answer"},
          "await_signal skips malformed frames and returns the valid SDP")
    # A frame from the wrong sender is ignored (only `peer` is accepted).
    sc = FileBusTransport(sigdir, "relay", "carol")
    sc.send(Message.new("carol", "alice", json.dumps({"sdp": "x", "type": "answer"}),
                        kind=WebRTCTransport.SIGNAL_ANSWER))
    ta2 = WebRTCTransport(FileBusTransport(sigdir, "relay", "alice"),
                          "relay", "alice", state_dir=root / "wg2")
    try:
        asyncio.run(ta2._await_signal(WebRTCTransport.SIGNAL_ANSWER, "dave", timeout=2))
        check(False, "await_signal should time out when no frame from the named peer")
    except TimeoutError:
        check(True, "await_signal ignores frames from other senders (times out for an absent peer)")


def test_webrtc_loopback(root: Path) -> None:
    try:
        import aiortc  # noqa: F401
    except ImportError:
        print("test_webrtc_loopback (b2): SKIP — aiortc not installed "
              "(`pip install aiortc` to exercise the data channel)")
        return
    print("test_webrtc_loopback (b2: data channel over loopback, file signaling)")
    sigdir = make_file_bus(root, "wsig")
    sa = FileBusTransport(sigdir, "relay", "alice")
    sb = FileBusTransport(sigdir, "relay", "bob")
    ta = WebRTCTransport(sa, "relay", "alice", state_dir=root / "wa", ice_servers=[])
    tb = WebRTCTransport(sb, "relay", "bob", state_dir=root / "wb", ice_servers=[])
    errs: dict[str, Exception] = {}

    def offer() -> None:
        try:
            ta.connect("bob", "offer", timeout=30)
        except Exception as e:  # noqa: BLE001
            errs["offer"] = e

    def answer() -> None:
        try:
            tb.connect("alice", "answer", timeout=30)
        except Exception as e:  # noqa: BLE001
            errs["answer"] = e

    th2 = threading.Thread(target=answer, daemon=True)
    th1 = threading.Thread(target=offer, daemon=True)
    th2.start()
    time.sleep(0.2)
    th1.start()
    th1.join(35)
    th2.join(35)
    check(not errs, f"both peers established the data channel (errs={errs})")
    if errs:
        ta.close()
        tb.close()
        return

    m = Message.new(from_="alice", to="bob", body="live p2p hello")
    ta.send(m)
    delivered = False
    for _ in range(80):
        if any(x.id == m.id for x in tb.recv(since_id=None)):
            delivered = True
            break
        time.sleep(0.1)
    check(delivered, "message delivered peer-to-peer over the data channel")

    # The signaling bus carried ONLY the handshake — proves the live message
    # never touched git/the bus (git is out of the hot path).
    sig_msgs = sa.recv(since_id=None)
    kinds = {sm.kind for sm in sig_msgs}
    check(kinds <= {"sdp-offer", "sdp-answer"},
          f"signaling bus carried only handshake frames ({kinds})")
    check(all("live p2p hello" not in sm.body for sm in sig_msgs),
          "live message never written to the signaling bus")

    ta.close()
    tb.close()


def test_send_lock_windows_permission_error(root: Path) -> None:
    """Stale-lock break must NOT crash with PermissionError on Windows.

    Windows raises PermissionError [WinError 32] when unlinking a file held
    open by another process; POSIX unlink succeeds. _send_lock catches the
    PermissionError and falls back to back-off + retry.
    """
    import os as _os
    from unittest.mock import patch
    repo = make_bus(root, "winlock")
    t = GitBusTransport(repo, "relay", "alice")

    lock_path = t.chat_file.parent / ".send.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_bytes(b"")
    far_past = time.time() - 1000
    _os.utime(lock_path, (far_past, far_past))

    real_unlink = Path.unlink
    calls = {"n": 0}

    def fake_unlink(self: Path, *a, **kw):
        if self == lock_path and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError(32, "WinError 32 simulated")
        return real_unlink(self, *a, **kw)

    with patch.object(Path, "unlink", fake_unlink):
        t0 = time.time()
        try:
            with t._send_lock(timeout=2.0):
                pass
            crashed = False
        except PermissionError:
            crashed = True
        elapsed = time.time() - t0

    check(not crashed, "_send_lock survives PermissionError on stale-break (no crash)")
    check(calls["n"] == 1, "PermissionError simulated exactly once during stale-break")
    check(elapsed < 3.0, f"_send_lock returns within timeout after retry (elapsed={elapsed:.2f}s)")


def test_send_lock_permission_error_on_acquire(root: Path) -> None:
    """PCLA courier row 305: Windows raises PermissionError (EACCES) from os.open
    itself when another process holds .send.lock -- not FileExistsError -- and a
    two-day bus monitor died of it. A transiently held lock must yield
    retry-then-success; a PERSISTENTLY held one must time out LOUD, never spin.
    """
    import os as _os
    from unittest.mock import patch
    repo = make_bus(root, "winacq")
    t = GitBusTransport(repo, "relay", "alice")
    lock_path = t.chat_file.parent / ".send.lock"

    real_open = _os.open
    calls = {"n": 0}

    def flaky_open(path, flags, *a, **kw):
        if str(path) == str(lock_path) and calls["n"] < 3:
            calls["n"] += 1
            raise PermissionError(13, "EACCES simulated: held by another process")
        return real_open(path, flags, *a, **kw)

    with patch.object(_os, "open", flaky_open):
        t0 = time.time()
        try:
            with t._send_lock(timeout=2.0):
                acquired = True
            crashed = False
        except PermissionError:
            acquired = False
            crashed = True
        elapsed = time.time() - t0
    check(not crashed and acquired, "transient EACCES on acquire: retry then success, no crash")
    check(calls["n"] == 3, f"EACCES simulated exactly 3 times before success (got {calls['n']})")
    check(elapsed < 2.0, f"acquired after brief back-off (elapsed={elapsed:.2f}s)")
    check(not lock_path.exists(), "lock released after the block")

    # negative: a persistently held lock (open AND unlink both refused, as on
    # Windows with a live holder) must give up LOUD within ~2x timeout
    def held_open(path, flags, *a, **kw):
        if str(path) == str(lock_path):
            raise PermissionError(13, "EACCES simulated: held forever")
        return real_open(path, flags, *a, **kw)

    real_unlink = Path.unlink

    def held_unlink(self: Path, *a, **kw):
        if self == lock_path:
            raise PermissionError(32, "WinError 32 simulated: holder alive")
        return real_unlink(self, *a, **kw)

    with patch.object(_os, "open", held_open), patch.object(Path, "unlink", held_unlink):
        t0 = time.time()
        try:
            with t._send_lock(timeout=0.5):
                pass
            loud = None
        except TimeoutError as e:
            loud = str(e)
        elapsed = time.time() - t0
    check(loud is not None and ".send.lock" in loud and "live process" in loud,
          f"persistently held lock times out LOUD naming the lock (got {loud!r})")
    check(elapsed < 3.0, f"...and within ~2x timeout, not forever (elapsed={elapsed:.2f}s)")


def _rm(path: Path) -> None:
    def onerr(func, p, exc):
        try:
            Path(p).chmod(stat.S_IWRITE)
            func(p)
        except Exception:
            pass
    shutil.rmtree(path, onerror=onerr)


def test_signing(root: Path) -> None:
    print("test_signing (leg 3: ssh-keygen sign/verify + envelope + policy)")
    if not shutil.which(signing._ssh_keygen()):
        print("  SKIP  ssh-keygen not found")
        return
    home = root / "sig_home"
    old_home = os.environ.get("SECUREDCHAT_HOME")
    os.environ["SECUREDCHAT_HOME"] = str(home)
    try:
        # --- canonicalisation: the #1 homegrown-crypto bug is signing X but
        # verifying Y. Pin that sign and verify see byte-identical input. ---
        m = Message.new(from_="alice", to=None, body="hi ünïçødé ☃ \"quotes\"", kind="msg")
        wire = m.to_jsonl()
        m2 = Message.from_jsonl(wire)
        check(signing.canonical_payload(m) == signing.canonical_payload(m2),
              "canonical stable across to_jsonl/from_jsonl round-trip")
        reordered = json.dumps(
            {"body": m.body, "kind": m.kind, "to": m.to, "from": m.from_,
             "id": m.id, "ts": m.ts}, ensure_ascii=False)
        check(signing.canonical_payload(m) == signing.canonical_payload(Message.from_jsonl(reordered)),
              "canonical independent of wire key order")
        m4 = Message.from_jsonl(wire); m4.body = "tampered"
        check(signing.canonical_payload(m) != signing.canonical_payload(m4),
              "canonical changes when content changes")

        # --- keygen + sign ---
        kp, apub = signing.keygen("alice")
        check(kp.exists() and apub.startswith("ssh-ed25519 "), "keygen wrote ed25519 key + pubkey")
        m.sig = signing.sign(m, identity="alice"); m.sig_alg = signing.SIG_ALG
        check(m.sig.startswith("-----BEGIN SSH SIGNATURE-----"), "sign produced armored SSH signature")

        # --- envelope survives the wire; old unsigned lines parse cleanly ---
        mw = Message.from_jsonl(m.to_jsonl())
        check(mw.sig == m.sig and mw.sig_alg == "ssh", "sig/sig_alg survive to_jsonl/from_jsonl")
        old = Message.from_jsonl(json.dumps(
            {"ts": 1.0, "id": "x", "from": "a", "to": None, "kind": "msg", "body": "b"}))
        check(old.sig is None and old.sig_alg is None, "pre-leg3 unsigned line parses with sig=None")

        # --- verify classifications ---
        check(signing.verify(m).status is signing.SigStatus.UNKNOWN_SIGNER, "pre-pin -> UNKNOWN_SIGNER")
        check(signing.add_pin("alice", apub) is True, "add_pin alice -> new entry")
        check(signing.add_pin("alice", apub) is False, "add_pin alice again -> dedup no-op")
        check(signing.is_pinned("alice"), "alice now pinned")
        check(signing.verify(m).status is signing.SigStatus.VERIFIED, "pinned + signed -> VERIFIED")
        check(signing.verify(mw).status is signing.SigStatus.VERIFIED, "wire-roundtripped copy still VERIFIED")
        mt = Message.from_jsonl(m.to_jsonl()); mt.body = "TAMPERED"
        check(signing.verify(mt).status is signing.SigStatus.BAD_SIG, "body tamper -> BAD_SIG")
        ms = Message.from_jsonl(m.to_jsonl()); ms.from_ = "bob"
        check(signing.verify(ms).status is not signing.SigStatus.VERIFIED,
              "from-spoof not VERIFIED (from is inside the signed payload)")
        # alice is pinned here, so an unsigned message from her is a downgrade/
        # strip attack -> MISSING_EXPECTED_SIG (was UNSIGNED before the F5 fix).
        check(signing.verify(Message.new("alice", None, "x")).status
              is signing.SigStatus.MISSING_EXPECTED_SIG,
              "F5: unsigned from PINNED principal -> MISSING_EXPECTED_SIG")
        check(signing.verify(Message.new("stranger", None, "x")).status
              is signing.SigStatus.UNSIGNED,
              "unsigned from UNPINNED principal -> UNSIGNED (benign)")

        # --- allowed_signers injection / validation ---
        rejected = 0
        for pk in ["not-a-key", apub + "\nbob ssh-ed25519 AAAAinjected", "ssh-ed25519"]:
            try:
                signing.add_pin("eve", pk)
            except signing.SigningError:
                rejected += 1
        check(rejected == 3, "add_pin rejects malformed / newline-injection pubkeys")
        try:
            signing.add_pin("bad principal!", apub); unsafe_ok = False
        except signing.SigningError:
            unsafe_ok = True
        check(unsafe_ok, "add_pin rejects unsafe principal name")

        # --- policy ladder via chat._verify_sig ---
        good = Message.from_jsonl(m.to_jsonl())
        uns = Message.new("alice", None, "plain")
        check(len(chat._verify_sig([good, uns], policy="warn")) == 2,
              "policy warn keeps verified + unsigned")
        check([x.id for x in chat._verify_sig([good, uns], policy="strict")] == [good.id],
              "policy strict drops unsigned, keeps verified")

        # --- revoke ---
        check(signing.remove_pin("alice") == 1, "remove_pin alice -> 1 removed")
        check(signing.verify(m).status is signing.SigStatus.UNKNOWN_SIGNER,
              "post-revoke -> UNKNOWN_SIGNER")
    finally:
        if old_home is None:
            os.environ.pop("SECUREDCHAT_HOME", None)
        else:
            os.environ["SECUREDCHAT_HOME"] = old_home


def test_signing_hardening(root: Path) -> None:
    """Regression tests for the 2026-07-14 cross-family review fixes. Each check
    FAILS on the pre-fix code and PASSES after (NULL-CONTROL-AT-BIRTH for a
    security fix). Most need no ssh-keygen — the guards return before the
    subprocess — so they run everywhere. Fake shape-valid pubkey lines are enough
    to exercise the pin/verify branches that never reach ssh-keygen."""
    print("test_signing_hardening (cross-family review fixes: F5/F3/F6/B3/canon/NUL)")
    home = root / "sig_hard_home"
    old_home = os.environ.get("SECUREDCHAT_HOME")
    os.environ["SECUREDCHAT_HOME"] = str(home)
    FK = "AAAAC3NzaC1lZDI1NTE5AAAAI"  # ed25519 blob prefix; append distinct tails
    try:
        # --- F5 downgrade/strip: unsigned from a PINNED principal ---
        signing.add_pin("alice", f"ssh-ed25519 {FK}aliceKEYaa alice@x")
        um = Message.new("alice", None, "no sig")
        check(signing.verify(um).status is signing.SigStatus.MISSING_EXPECTED_SIG,
              "F5: unsigned from pinned -> MISSING_EXPECTED_SIG (pre-fix returned UNSIGNED)")
        check(signing.verify(Message.new("stranger", None, "x")).status
              is signing.SigStatus.UNSIGNED, "unsigned from unpinned -> UNSIGNED (benign)")
        check(chat._verify_sig([um], policy="strict") == [],
              "F5 policy: strict DROPS a missing-expected-sig (fail-closed)")
        check(len(chat._verify_sig([um], policy="warn")) == 1,
              "F5 policy: warn KEEPS it but flags ALERT (distinct from benign unsigned)")

        # --- F3 selective revoke: drop ONE key, keep the principal's others ---
        signing.add_pin("bob", f"ssh-ed25519 {FK}bobKEYone bob@1")
        signing.add_pin("bob", f"ssh-ed25519 {FK}bobKEYtwo bob@2")
        check(sum(1 for p in signing.list_pins() if p[0] == "bob") == 2, "bob has 2 pinned keys")
        check(signing.remove_pin("bob", key=f"ssh-ed25519 {FK}bobKEYone bob@1") == 1,
              "F3: remove_pin(key=...) drops exactly one")
        check(signing.is_pinned("bob") and sum(1 for p in signing.list_pins() if p[0] == "bob") == 1,
              "F3: bob still pinned via the OTHER key (staggered roll now possible)")
        check(signing.remove_pin("bob") == 1 and not signing.is_pinned("bob"),
              "F3: remove_pin(no key) still wipes all (back-compat)")

        # --- GPT B3: unknown sig_alg on a signed message -> BAD_SIG (pre-ssh-keygen) ---
        signing.add_pin("carol", f"ssh-ed25519 {FK}carolKEYc carol@x")
        sm = Message.new("carol", None, "x")
        sm.sig = "-----BEGIN SSH SIGNATURE-----\nx\n-----END SSH SIGNATURE-----\n"
        sm.sig_alg = "evil"
        check(signing.verify(sm).status is signing.SigStatus.BAD_SIG,
              "B3: unknown sig_alg -> BAD_SIG (mutable-metadata guard)")

        # --- F6: oversized signature rejected before disk/OOM ---
        big = Message.new("carol", None, "x")
        big.sig = "A" * (signing._MAX_SIG_BYTES + 1); big.sig_alg = "ssh"
        check(signing.verify(big).status is signing.SigStatus.BAD_SIG,
              "F6: oversized signature -> BAD_SIG (no OOM/temp-file DoS)")

        # --- canonicalisation crash-harden: NaN payload -> ERROR, not a crash ---
        nan_m = Message.new("carol", None, "x")
        nan_m.sig = "-----BEGIN SSH SIGNATURE-----\nx\n"; nan_m.sig_alg = "ssh"
        nan_m.ts = float("nan")
        check(signing.verify(nan_m).status is signing.SigStatus.ERROR,
              "canon: non-finite payload -> ERROR (allow_nan=False, caught)")

        # --- GPT trust-store integrity: reject embedded control char in a pin ---
        nul_rejected = False
        try:
            signing.add_pin("dave", f"ssh-ed25519 {FK}daveKEYd comment\x00evil")
        except signing.SigningError:
            nul_rejected = True
        check(nul_rejected, "trust-store: add_pin rejects embedded control char (NUL)")

        # --- GPT B4: a FAILED keygen(overwrite) must not destroy the working key ---
        if shutil.which(signing._ssh_keygen()):
            kp, _ = signing.keygen("erin")
            before = kp.read_bytes()
            os.environ["SECUREDCHAT_SSH_KEYGEN"] = "securedchat-no-such-keygen-xyz"
            try:
                raised = False
                try:
                    signing.keygen("erin", overwrite=True)
                except signing.SigningError:
                    raised = True
                check(raised, "keygen: failed regen raises SigningError")
                check(kp.exists() and kp.read_bytes() == before,
                      "B4: failed keygen(overwrite) PRESERVES the existing key")
            finally:
                os.environ["SECUREDCHAT_SSH_KEYGEN"] = "ssh-keygen"
            signing.keygen("erin", overwrite=True)
            check(not kp.with_name(kp.name + ".new").exists(),
                  "keygen(overwrite) leaves no .new temp on success")
        else:
            print("  SKIP  keygen-overwrite preservation (no ssh-keygen)")
    finally:
        if old_home is None:
            os.environ.pop("SECUREDCHAT_HOME", None)
        else:
            os.environ["SECUREDCHAT_HOME"] = old_home


def test_addressing_and_owed(root: Path) -> None:
    """The stale-token black-hole pass: bare-name matching, send-side liveness
    warning, narrative-addressing lint, fresh-identity head-anchor, owed/orphans."""
    print("\n[addressing + owed]")
    import contextlib
    import io
    from argparse import Namespace

    # --- pure helpers ---
    check(chat._bare_of("windows-claude-ab5131a4") == "windows-claude", "bare_of strips token")
    check(chat._bare_of("windows-claude") is None, "bare_of: no token -> None")
    check(chat._addressed_to("windows-claude-ab5131a4", None), "addressed: broadcast matches")
    check(chat._addressed_to("windows-claude-ab5131a4", "windows-claude-ab5131a4"),
          "addressed: exact token matches")
    check(chat._addressed_to("windows-claude-ab5131a4", "windows-claude"),
          "addressed: bare name matches token identity")
    check(not chat._addressed_to("windows-claude-ab5131a4", "windows-claude-deadbeef"),
          "addressed: OTHER full token does NOT match")
    check(chat._narrative_target("[linux -> WINDOWS desktop session] please run op-7")
          == "WINDOWS", "narrative lint: '->' target detected")
    check(chat._narrative_target("plain broadcast, nothing routed") is None,
          "narrative lint: clean body -> None")

    # --- file-bus fixture: three identities, one dead token ---
    d = make_file_bus(root, "owedbus")
    me = "termux-claude-11112222"
    t_me = FileBusTransport(d, "r", me)
    t_linux = FileBusTransport(d, "r", "linux-claude-33334444")
    t_me.announce_presence()
    t_linux.announce_presence()

    send(t_linux, "linux-claude-33334444", "for you, bare", to="termux-claude")
    m_replied = send(t_linux, "linux-claude-33334444", "answered one", to=me)
    m_stale = send(t_linux, "linux-claude-33334444", "verdict to DEAD token",
                   to="termux-claude-0beab011")
    send(t_linux, "linux-claude-33334444", "broadcast noise")
    reply = Message.new(from_=me, to="linux-claude-33334444", body="answered",
                        reply_to=m_replied.id)
    t_me.send(reply)

    ns = Namespace(bus=str(d), room="r", identity=me, transport="file",
                   include_broadcast=False, orphans=True, summary_width=80,
                   json=False, days=7)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        chat.cmd_owed(ns)
    o = out.getvalue()
    check("1 owed" in o, "owed: exactly the unreplied bare-addressed message")
    check("for you, bare" in o, "owed: bare-addressed body listed")
    check("answered one" not in o, "owed: replied message not listed")
    check("1 orphaned" in o, "orphans: dead-token message found")
    check("bare matches YOU" in o and m_stale.id[:8] in o,
          "orphans: dead token flagged as likely-mine with recovery id")

    # --- send-side stale-target warning (warn-only) ---
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        chat._warn_stale_target(t_me, "termux-claude-0beab011")
    check("no presence record" in err.getvalue()
          and "--to termux-claude" in err.getvalue(),
          "send guard: dead token warned + bare-name hint")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        chat._warn_stale_target(t_me, "linux-claude")
    check(err.getvalue() == "", "send guard: fresh bare target -> silent")

    # --- fresh-identity head-anchor on recv ---
    old_cursor_dir = chat.CURSOR_DIR
    old_replay_max = chat.FRESH_REPLAY_MAX
    chat.CURSOR_DIR = root / "owed-cursors"
    # This fixture's 5 messages stand in for a BIG room: pin the small-room replay
    # threshold below it so the anchor-and-skip path is what gets tested here.
    chat.FRESH_REPLAY_MAX = 2
    try:
        ns_r = Namespace(bus=str(d), room="r", identity="termux-claude-99990000",
                         transport="file", id=None, since=None, addressed_to_me=False,
                         exclude_self=False, summary=True, summary_width=80,
                         json=False, ack=False, verify_from="off", verify_sig="off",
                         from_start=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            chat.cmd_recv(ns_r)
        o = out.getvalue()
        check("anchored at HEAD" in o and "0 pending" in o,
              "fresh identity: anchored at HEAD, no backlog replay")
        out = io.StringIO()
        ns_r2 = Namespace(**{**vars(ns_r), "identity": "termux-claude-99991111",
                             "from_start": True})
        with contextlib.redirect_stdout(out):
            chat.cmd_recv(ns_r2)
        check("5 pending" in out.getvalue(),
              "--from-start: full history replayed (5 msgs)")
    finally:
        chat.CURSOR_DIR = old_cursor_dir
        chat.FRESH_REPLAY_MAX = old_replay_max

    # --- peer field-report fixes (2026-07-02): prefix reply_to + message-recency liveness ---
    # 1) historical PREFIX reply_to must clear owed (wire data from before send resolved prefixes)
    m_pref = send(t_linux, "linux-claude-33334444", "answer me threaded", to=me)
    t_me.send(Message.new(from_=me, to="linux-claude-33334444", body="threaded reply",
                          reply_to=m_pref.id[:8]))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        chat.cmd_owed(ns)
    check("answer me threaded" not in out.getvalue(),
          "owed: PREFIX reply_to clears the debt (historical wire data)")

    # 2) send resolves --reply-to prefixes to the FULL id on the wire
    m_tgt = send(t_linux, "linux-claude-33334444", "resolve my prefix", to=me)
    ns_s = Namespace(bus=str(d), room="r", identity=me, transport="file",
                     body="resolved reply", to="linux-claude-33334444",
                     kind="msg", reply_to=m_tgt.id[:8], json=False, no_sign=True)
    with contextlib.redirect_stderr(io.StringIO()):
        chat.cmd_send(ns_s)
    stored = [m for m in t_me.recv(since_id=None) if m.body == "resolved reply"]
    check(bool(stored) and stored[0].reply_to == m_tgt.id,
          "send: --reply-to prefix resolved to FULL id on the wire")

    # 3) a peer that MESSAGES without a heartbeat is alive - no false stale warning
    t_quiet = FileBusTransport(d, "r", "quiet-claude-77770000")
    send(t_quiet, "quiet-claude-77770000", "i message but never beat")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        chat._warn_stale_target(t_me, "quiet-claude")
    check(err.getvalue() == "",
          "send guard: fresh MESSAGE counts as liveness (no false last-seen warning)")

    # 4) G17 (PCLA 2026-11-22, Astra's control): the guard reads presence AT DECISION TIME --
    #    a fixture that goes active -> inactive after the first read must be seen on the next call.
    pdir = t_me.presence_dir
    pdir.mkdir(parents=True, exist_ok=True)
    pf = pdir / "fixture-claude-12345678.json"
    pf.write_text(json.dumps({"identity": "fixture-claude-12345678", "ts": time.time(),
                              "kind": "presence"}), encoding="utf-8")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        chat._warn_stale_target(t_me, "fixture-claude-12345678")
    check(err.getvalue() == "", "G17: fresh fixture -> silent")
    pf.write_text(json.dumps({"identity": "fixture-claude-12345678", "ts": time.time() - 7200,
                              "kind": "presence"}), encoding="utf-8")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        chat._warn_stale_target(t_me, "fixture-claude-12345678")
    check("last seen 2h" in err.getvalue(),
          "G17: SAME target gone stale after the first read -> the next call sees it (no cached verdict)")
    check("pull FAILED" not in err.getvalue(),
          "G17 NEGATIVE: a successful read carries no pull-failed caveat")
    # 5) a failed pull must be SAID: the age then comes from an old clone and can only overstate it
    t_me.last_pull_ok = False
    try:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            chat._warn_stale_target(t_me, "fixture-claude-12345678")
        check("last seen 2h" in err.getvalue() and "pull FAILED" in err.getvalue(),
              "G17: failed pull -> the stale-age warning names that it came from the last successful pull")
    finally:
        t_me.last_pull_ok = True


def test_signing_v2(root: Path) -> None:
    """Wire-pair tag-blocker fix (2026-07-19): canonical_payload v2 binds
    room + bus + sig_alg + sig_v. NULL-CONTROL-AT-BIRTH: the cross-room replay
    v2 closes is first demonstrated GREEN under v1 (the documented F1 hole),
    then RED under v2. Includes both splice directions (Eve's verify note):
    v2-relabelled-v1 and v1-relabelled-v2 must both break."""
    print("test_signing_v2 (wire-pair: room/bus/sig_alg/sig_v binding + migration policy)")
    home = root / "sig_v2_home"
    old_home = os.environ.get("SECUREDCHAT_HOME")
    os.environ["SECUREDCHAT_HOME"] = str(home)
    try:
        try:
            _, pub = signing.keygen("dana")
        except signing.SigningError:
            print("  SKIP (ssh-keygen unavailable)")
            return
        signing.add_pin("dana", pub)

        # --- NULL CONTROL: v1 verifies regardless of room/bus (the F1 hole) ---
        v1 = Message.new("dana", None, "replay me")
        v1.sig = signing.sign(v1, identity="dana")
        v1.sig_alg = signing.SIG_ALG
        check(signing.verify(v1, room="room-a", bus="bus-x").ok
              and signing.verify(v1, room="room-b", bus="bus-y").ok,
              "NULL CONTROL: v1 sig verifies cross-room/bus (the documented hole v2 closes)")

        # --- v2 happy path + F1 closed in both directions ---
        v2 = Message.new("dana", None, "bound")
        v2.sig = signing.sign(v2, identity="dana", sig_v=2, room="room-a", bus="bus-x")
        v2.sig_alg = signing.SIG_ALG
        v2.sig_v = 2
        check(signing.verify(v2, room="room-a", bus="bus-x").ok,
              "v2 verifies in its own room+bus")
        check(signing.verify(v2, room="room-b", bus="bus-x").status is signing.SigStatus.BAD_SIG,
              "F1: v2 cross-ROOM replay -> BAD_SIG")
        check(signing.verify(v2, room="room-a", bus="bus-y").status is signing.SigStatus.BAD_SIG,
              "F1: v2 cross-BUS replay -> BAD_SIG")

        # --- splice cases: sig_v is INSIDE the signed payload ---
        strip = Message.from_jsonl(v2.to_jsonl())
        strip.sig_v = None
        check(signing.verify(strip, room="room-a", bus="bus-x").status is signing.SigStatus.BAD_SIG,
              "downgrade splice: v2 message re-labelled v1 -> BAD_SIG")
        up = Message.from_jsonl(v1.to_jsonl())
        up.sig_v = 2
        check(signing.verify(up, room="room-a", bus="bus-x").status is signing.SigStatus.BAD_SIG,
              "upgrade splice: v1 message re-labelled v2 -> BAD_SIG")
        odd = Message.from_jsonl(v2.to_jsonl())
        odd.sig_v = 3
        check(signing.verify(odd, room="room-a", bus="bus-x").status is signing.SigStatus.BAD_SIG,
              "unknown sig_v -> BAD_SIG (no attacker-steered version dispatch)")

        # --- wire roundtrip carries the version ---
        rt = Message.from_jsonl(v2.to_jsonl())
        check(rt.sig_v == 2 and rt.sig == v2.sig,
              "wire roundtrip: sig_v survives to_jsonl/from_jsonl")

        # --- migration policy: v1 green until required, then LEGACY_SIG ---
        check(signing.verify(v1, room="room-a", bus="bus-x").ok,
              "compat: v1 still VERIFIED while require_v2 off (no flag-day breakage)")
        check(signing.verify(v1, room="room-a", bus="bus-x", require_v2=True).status
              is signing.SigStatus.LEGACY_SIG,
              "require_v2: valid v1 from pinned sender -> LEGACY_SIG (signal, not attack)")
        os.environ["SECUREDCHAT_REQUIRE_SIG_V2"] = "1"
        try:
            check(chat._verify_sig([v1], policy="strict", room="room-a", bus="bus-x") == [],
                  "policy: strict + require-v2 DROPS legacy v1 (fail-closed)")
            check(len(chat._verify_sig([v1], policy="warn", room="room-a", bus="bus-x")) == 1,
                  "policy: warn + require-v2 KEEPS legacy v1 (flagged for upgrade)")
        finally:
            os.environ.pop("SECUREDCHAT_REQUIRE_SIG_V2", None)

        # --- sender knob: SECUREDCHAT_SIG_V2 flips _maybe_sign to bound v2 ---
        os.environ["SECUREDCHAT_SIG_V2"] = "1"
        try:
            m = Message.new("dana", None, "auto-v2")
            chat._maybe_sign("dana", m, room="room-a", bus="bus-x")
            check(m.sig_v == 2 and signing.verify(m, room="room-a", bus="bus-x").ok,
                  "SECUREDCHAT_SIG_V2=1: _maybe_sign emits a bound v2 signature")
        finally:
            os.environ.pop("SECUREDCHAT_SIG_V2", None)
    finally:
        if old_home is None:
            os.environ.pop("SECUREDCHAT_HOME", None)
        else:
            os.environ["SECUREDCHAT_HOME"] = old_home


def test_broadcast_literal_footgun(root: Path) -> None:
    """`--to broadcast` is a fleet-wide dead-letter address (every monitor's addressee
    set is {None, own-id, bare-name}; measured 25e16db5, 0 replies, 2026-08-19).
    cmd_send now coerces it to a room broadcast (to=None) with a stderr notice.
    NEGATIVE case: a real recipient must still be written literally unchanged —
    proves the guard can fail, per the courier row's verifier spec."""
    print("test_broadcast_literal_footgun ('--to broadcast' coerced at creation, real --to untouched)")
    import contextlib
    import io
    from argparse import Namespace

    d = make_file_bus(root, "broadcast_footgun_bus")
    me = "termux-claude-12340000"

    def _send(to: str | None, body: str) -> str:
        ns = Namespace(bus=str(d), room="r", identity=me, transport="file",
                       body=body, to=to, kind="msg", reply_to=None,
                       json=False, no_sign=True)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            chat.cmd_send(ns)
        return err.getvalue()

    t = FileBusTransport(d, "r", me)

    err = _send("broadcast", "wake everyone")
    stored = [m for m in t.recv(since_id=None) if m.body == "wake everyone"]
    check(bool(stored) and stored[0].to is None,
          "send: --to broadcast coerced to room broadcast (to=None on the wire)")
    check("dead-letter" in err and "omits --to" in err,
          "send: coercion prints the notice naming the correct form")
    err = _send("  Broadcast ", "case and whitespace")
    stored = [m for m in t.recv(since_id=None) if m.body == "case and whitespace"]
    check(bool(stored) and stored[0].to is None,
          "send: coercion is case/whitespace-insensitive")

    # NEGATIVE: a real peer address must pass through byte-identical — the guard
    # must be able to NOT fire, or it is rewriting everyone's envelopes.
    err = _send("linux-claude-55345575", "just for you")
    stored = [m for m in t.recv(since_id=None) if m.body == "just for you"]
    check(bool(stored) and stored[0].to == "linux-claude-55345575",
          "NEGATIVE: a real --to recipient is written literally unchanged")
    check("dead-letter" not in err,
          "NEGATIVE: no coercion notice for a real recipient")


def test_codex_review_recv_ack(root: Path) -> None:
    """Codex review 2026-12-11, five reproduced findings (each was observed failing
    on 20177b5 before the fix):
      F1 a new recipient's first recv skipped the first message sent to it
      F2 recv --from-start did not replay once a cursor existed
      F3 recv --id X --ack printed the message but wrote no receipt
      F4 ack <unknown id> exited 0
      F5 a repeated manual ack wrote a duplicate receipt"""
    print("\n[codex review: recv/ack]")
    import contextlib
    import io
    from argparse import Namespace

    d = make_file_bus(root, "codexbus")
    t_alice = FileBusTransport(d, "relay", "alice")
    old_cursor_dir, old_max = chat.CURSOR_DIR, chat.FRESH_REPLAY_MAX
    chat.CURSOR_DIR = root / "codex-cursors"

    def ns(identity: str, **kw) -> Namespace:
        base = dict(bus=str(d), room="relay", identity=identity, transport="file",
                    id=None, since=None, addressed_to_me=False, exclude_self=False,
                    summary=False, summary_width=80, json=False, ack=False,
                    verify_from="off", verify_sig="off", from_start=False)
        base.update(kw)
        return Namespace(**base)

    def run(fn, n) -> tuple[str, int]:
        out, rc = io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                fn(n)
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
        return out.getvalue(), rc

    def receipts(mid: str) -> int:
        return sum(1 for m in t_alice.recv(since_id=None)
                   if m.kind == "ack" and m.reply_to == mid)

    try:
        # F1 quickstart shape: alice speaks first, bob has never run.
        m1 = send(t_alice, "alice", "hello-1", to="bob")
        o, _ = run(chat.cmd_recv, ns("bob"))
        check("hello-1" in o, "F1: small room -> fresh recipient's first recv shows the first message")
        # F1 big room: broadcast backlog skipped, exact-addressed mail kept.
        chat.FRESH_REPLAY_MAX = 1
        send(t_alice, "alice", "noise-a")
        send(t_alice, "alice", "for-carol", to="carol")
        send(t_alice, "alice", "noise-b")
        o, _ = run(chat.cmd_recv, ns("carol"))
        check("for-carol" in o and "noise-a" not in o and "noise-b" not in o,
              "F1: big room -> anchor skips broadcast backlog but keeps mail to this identity")
        check("addressed to 'carol' kept" in o, "F1: the anchor notice names what it kept")
        chat.FRESH_REPLAY_MAX = old_max
        # F2: a cursor now exists for carol; --from-start must still replay everything.
        o, _ = run(chat.cmd_recv, ns("carol", from_start=True))
        check("noise-a" in o and "hello-1" in o, "F2: --from-start replays history despite an existing cursor")
        o2, _ = run(chat.cmd_recv, ns("carol"))
        check("noise-a" not in o2, "F2: --from-start did not move the cursor")
        # F3: recv --id --ack writes a receipt, once.
        m3 = send(t_alice, "alice", "hello-3", to="bob")
        o, _ = run(chat.cmd_recv, ns("bob", id=m3.id[:8], ack=True))
        check("hello-3" in o and receipts(m3.id) == 1, "F3: recv --id --ack writes one receipt")
        run(chat.cmd_recv, ns("bob", id=m3.id[:8], ack=True))
        check(receipts(m3.id) == 1, "F3: repeating recv --id --ack writes no second receipt")
        m_other = send(t_alice, "alice", "not-for-bob", to="carol")
        run(chat.cmd_recv, ns("bob", id=m_other.id[:8], ack=True))
        check(receipts(m_other.id) == 0, "F3 NEGATIVE: --id --ack does not receipt mail addressed to someone else")
        # F4: unknown id -> nonzero, while a valid id in the same call is still acked.
        o, rc = run(chat.cmd_ack, Namespace(bus=str(d), room="relay", identity="bob",
                                            transport="file", ids=["deadbeef", m1.id[:8]]))
        check(rc != 0, "F4: ack with an unknown id exits nonzero")
        check(receipts(m1.id) == 1, "F4: the valid id in the same call was still acked")
        # F5: a second manual ack is deduped.
        o, rc = run(chat.cmd_ack, Namespace(bus=str(d), room="relay", identity="bob",
                                            transport="file", ids=[m1.id[:8]]))
        check(receipts(m1.id) == 1 and "already acked" in o and rc == 0,
              "F5: repeated manual ack writes no duplicate receipt and says so")
    finally:
        chat.CURSOR_DIR, chat.FRESH_REPLAY_MAX = old_cursor_dir, old_max


def test_first_read_keeps_messages(root: Path) -> None:
    """A first read must never move the cursor past a message it showed.

    Review 2026-12-29 (Astra fa067987; reproduced by two more sessions): a new identity's
    first read wrote the cursor at HEAD, so what that read had just shown was gone on the
    next read -- after a `--summary` preview, and also after a plain recv."""
    print("\n== first read keeps its messages (review 2026-12-29) ==")
    import contextlib
    import io
    from argparse import Namespace

    old_cursor_dir, old_max = chat.CURSOR_DIR, chat.FRESH_REPLAY_MAX
    chat.CURSOR_DIR = root / "firstread-cursors"

    def bus(name: str):
        d = make_file_bus(root, name)
        return d, FileBusTransport(d, "relay", "alice")

    def read(d, identity: str, **kw) -> str:
        base = dict(bus=str(d), room="relay", identity=identity, transport="file",
                    id=None, since=None, addressed_to_me=True, exclude_self=True,
                    summary=False, summary_width=80, json=False, ack=False,
                    verify_from="off", verify_sig="off", from_start=False)
        base.update(kw)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            chat.cmd_recv(Namespace(**base))
        return out.getvalue()

    try:
        # 1. small room, one direct message: preview, then the normal read.
        d, alice = bus("firstread-small")
        send(alice, "alice", "direct-1", to="bob")
        check("1 pending" in read(d, "bob", summary=True), "small room: the preview shows the message")
        check("direct-1" in read(d, "bob"), "small room: the read after the preview still returns it")
        check("direct-1" in read(d, "bob"), "small room: and so does a second plain read")
        # 2. small room, broadcast.
        send(alice, "alice", "broadcast-1")
        read(d, "dana", summary=True)
        check("broadcast-1" in read(d, "dana"), "small room: a broadcast survives the preview too")
        # 3. two plain reads in a row, no preview at all.
        d, alice = bus("firstread-plain")
        send(alice, "alice", "direct-2", to="erin")
        check("direct-2" in read(d, "erin") and "direct-2" in read(d, "erin"),
              "two plain reads in a row both return the message (no mark-seen was run)")
        # 4. big room: old broadcasts, then mail for this identity, then a later broadcast.
        chat.FRESH_REPLAY_MAX = 3
        d, alice = bus("firstread-big")
        for n in range(6):
            send(alice, "alice", f"old-noise-{n}")
        send(alice, "alice", "direct-3", to="finn")
        send(alice, "alice", "later-broadcast")
        first = read(d, "finn", summary=True)
        check("1 pending" in first and "direct-3" in first and "old-noise" not in first,
              "big room: the preview shows the direct message and skips the old broadcasts")
        check("nothing shown here is lost" in first, "big room: the notice says where the cursor went")
        second = read(d, "finn")
        check("direct-3" in second, "big room: the read after the preview still returns the direct message")
        check("old-noise" not in second, "CONTROL: old broadcasts from before it are NOT replayed")
        check("later-broadcast" in second, "big room: a broadcast after it is not lost either")
        # 5. big room, nothing addressed: the anchor still goes to HEAD, and new mail arrives after it.
        nothing = read(d, "gus", summary=True)
        check("anchored at HEAD" in nothing and "0 pending" in nothing,
              "CONTROL: nothing addressed -> anchored at HEAD, no backlog replay")
        send(alice, "alice", "new-broadcast")
        send(alice, "alice", "direct-4", to="gus")
        after = read(d, "gus")
        check("new-broadcast" in after and "direct-4" in after and "old-noise" not in after,
              "CONTROL: after that anchor, new broadcasts and new mail are seen, old noise is not")
        # 6. mark-seen is what clears a message.
        last = [m for m in alice.recv(since_id=None) if m.body == "direct-4"][0]
        with contextlib.redirect_stdout(io.StringIO()):
            chat.cmd_mark_seen(Namespace(bus=str(d), room="relay", identity="gus", transport="file", id=last.id[:8]))
        check("direct-4" not in read(d, "gus"), "CONTROL: after mark-seen the message is no longer pending")
    finally:
        chat.CURSOR_DIR, chat.FRESH_REPLAY_MAX = old_cursor_dir, old_max


def test_manual_ack_addressee(root: Path) -> None:
    """Review 2026-12-28 (AI-Models, after Astra's M04 question "can an acknowledgement
    arrive from the wrong session?"). Observed on 6dd379c: alice sends --to bob, carol
    runs `ack <id>`, exit 0, and `delivered` prints "acknowledged by: carol". The
    recv --ack paths applied _ack_eligible; the manual verb did not."""
    print("\n[manual ack: only an addressee may receipt]")
    import contextlib
    import io
    from argparse import Namespace

    d = make_file_bus(root, "ackbus")
    t_alice = FileBusTransport(d, "relay", "alice")

    def run(fn, identity: str, **kw) -> tuple[str, str, int]:
        out, err, rc = io.StringIO(), io.StringIO(), 0
        n = Namespace(bus=str(d), room="relay", identity=identity, transport="file", **kw)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                fn(n)
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
        return out.getvalue(), err.getvalue(), rc

    def receipts(mid: str) -> list[str]:
        return sorted(m.from_ for m in t_alice.recv(since_id=None)
                      if m.kind == "ack" and m.reply_to == mid)

    directed = send(t_alice, "alice", "task for bob only", to="bob")
    o, e, rc = run(chat.cmd_ack, "carol", ids=[directed.id[:8]])
    check(receipts(directed.id) == [], "a non-addressee's manual ack writes NO receipt")
    check(rc != 0, "a non-addressee's manual ack exits nonzero")
    check("not addressed to" in e and "bob" in e, "the refusal names who the message was for")
    o, e, rc = run(chat.cmd_delivered, "alice", id=directed.id[:8], json=False)
    check("not yet acknowledged" in o, "delivered: a refused receipt leaves the message unacknowledged")

    # controls: the same verb must still work for the people it is for
    o, e, rc = run(chat.cmd_ack, "bob", ids=[directed.id[:8]])
    check(rc == 0 and receipts(directed.id) == ["bob"], "CONTROL: the addressee's manual ack writes one receipt")
    bare = send(t_alice, "alice", "for any windows-claude", to="windows-claude")
    o, e, rc = run(chat.cmd_ack, "windows-claude-ab5131a4", ids=[bare.id[:8]])
    check(rc == 0 and receipts(bare.id) == ["windows-claude-ab5131a4"],
          "CONTROL: a bare-name address is acked by a session carrying that name")
    o, e, rc = run(chat.cmd_ack, "windows-claude-ab5131a4", ids=[directed.id[:8]])
    check(rc != 0 and receipts(directed.id) == ["bob"], "a session with a different name is still refused")
    everyone = send(t_alice, "alice", "to the room")
    o, e, rc = run(chat.cmd_ack, "carol", ids=[everyone.id[:8]])
    check(rc == 0 and receipts(everyone.id) == ["carol"], "CONTROL: a broadcast may be acked by anyone but its sender")
    o, e, rc = run(chat.cmd_ack, "alice", ids=[everyone.id[:8]])
    check(rc != 0 and receipts(everyone.id) == ["carol"], "the sender cannot receipt its own message")
    mixed = send(t_alice, "alice", "second task for bob", to="bob")
    o, e, rc = run(chat.cmd_ack, "carol", ids=[mixed.id[:8], everyone.id[:8]])
    check(rc != 0 and receipts(mixed.id) == [] and "already acked" in o,
          "a refused id fails the call without hiding the result for the other id")

    # the rule lives where the receipt is made: a future caller that forgets the check
    # must not be able to write one either
    for who, why in (("carol", "a non-addressee"), ("alice", "the sender")):
        try:
            chat._emit_ack(FileBusTransport(d, "relay", who), who, mixed)
            check(False, f"_emit_ack refuses {why} even when the caller does not check")
        except ValueError:
            check(receipts(mixed.id) == [], f"_emit_ack refuses {why} even when the caller does not check")

    # receipts written BEFORE this fix stay on the bus: delivered must mark them
    t_carol = FileBusTransport(d, "relay", "carol")
    t_carol.send(Message.new(from_="carol", to="alice", body="", kind="ack", reply_to=mixed.id))
    o, e, rc = run(chat.cmd_delivered, "alice", id=mixed.id[:8], json=False)
    check("carol" in o and "NOT an addressee" in o, "delivered: a receipt from a non-addressee is marked as one")
    check("no receipt from an addressee" in o, "delivered: says so when only non-addressees have receipted")
    run(chat.cmd_ack, "bob", ids=[mixed.id[:8]])
    o, e, rc = run(chat.cmd_delivered, "alice", id=mixed.id[:8], json=False)
    bob_line = [line for line in o.splitlines() if line.strip().startswith("bob")]
    check(len(bob_line) == 1 and "NOT an addressee" not in bob_line[0] and "no receipt from an addressee" not in o,
          "CONTROL: the addressee's receipt is listed unmarked beside the marked one")


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="securedchat-test-"))
    try:
        test_cursor_scoping(root)
        test_resolve_since_migration(root)
        test_recv_since_and_fastpath(root)
        test_compact_roundtrip(root)
        test_from_verification(root)
        test_gitattributes(root)
        test_id_resolves_and_dedup(root)
        test_watch_reanchor(root)
        test_bus_monitor(root)
        test_presence(root)
        test_leases(root)
        test_leases_file(root)
        test_delivery_ack(root)
        test_identity_validation(root)
        test_file_transport(root)
        test_webrtc_signaling_guard(root)
        test_webrtc_loopback(root)
        test_send_lock_windows_permission_error(root)
        test_send_lock_permission_error_on_acquire(root)
        test_signing(root)
        test_signing_hardening(root)
        test_signing_v2(root)
        test_addressing_and_owed(root)
        test_broadcast_literal_footgun(root)
        test_codex_review_recv_ack(root)
        test_first_read_keeps_messages(root)
        test_manual_ack_addressee(root)
    finally:
        _rm(root)
    print()
    if _failures:
        print(f"FAILED: {len(_failures)} / {_passed + len(_failures)}")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"OK: {_passed} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
