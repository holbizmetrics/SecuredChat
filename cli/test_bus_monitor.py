#!/usr/bin/env python3
"""bus_monitor must survive recv timing out on the send lock.

Origin (2026-12-18, reported by the prometheus-vanilla session, reading confirmed in source by
PCLA c7522812): with --heartbeat, the heartbeat thread holds _send_lock across pull + commit +
push retries; recv waits at most 20 s for the same lock and raises TimeoutError. The watch loop
caught only KeyboardInterrupt, so the monitor died -- three times in one day on the Windows desk.

Self-contained, no pytest, no git: a fake transport whose watch() raises that TimeoutError.
"""
from __future__ import annotations

import io
import sys
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bus_monitor  # noqa: E402
from transport import Message  # noqa: E402

FAILED = []
RAN = []


def check(label, cond, detail=""):
    RAN.append(label)
    print(("PASS  " if cond else "FAIL  ") + label + ("" if cond else f"  :: {detail}"))
    if not cond:
        FAILED.append(label)


def msg(i):
    return Message(ts=float(i), id=f"m{i:04d}", from_="peer", to=None, kind="msg", body=f"b{i}")


class FakeTransport:
    """watch() yields scripted batches; an Exception instance in the script is raised there."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def watch(self, poll_seconds=5.0, since_id=None):
        self.calls.append(since_id)
        while self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            yield step


LOCK_TIMEOUT = TimeoutError("send lock .../.send.lock held by a live process for more than 20s")

# 1. a lock timeout mid-stream: the monitor keeps going and resumes AFTER the last message it emitted
t = FakeTransport([msg(1), msg(2), LOCK_TIMEOUT, msg(3)])
err = io.StringIO()
with redirect_stderr(err):
    got = list(bus_monitor.watch_resilient(t, poll=0, since="m0000", sleep=lambda s: None))
check("NEGATIVE: a recv lock timeout does not end the watch (old loop died here)",
      [m.id for m in got] == ["m0001", "m0002", "m0003"], [m.id for m in got])
check("the restarted watch resumes from the last EMITTED id, not from the start",
      t.calls == ["m0000", "m0002"], t.calls)
check("the timeout is said out loud on stderr, not swallowed",
      "BUS_WARN" in err.getvalue() and "send lock" in err.getvalue(), err.getvalue())

# 2. twin: an unrelated error still ends the monitor (we widen exactly one exception, no more)
t = FakeTransport([msg(1), ValueError("corrupt line")])
try:
    with redirect_stderr(io.StringIO()):
        list(bus_monitor.watch_resilient(t, poll=0, since=None, sleep=lambda s: None))
    raised = False
except ValueError:
    raised = True
check("twin: any OTHER exception still propagates (no blanket catch)", raised)

# 3. twin: a clean stream is untouched
t = FakeTransport([msg(1), msg(2)])
got = list(bus_monitor.watch_resilient(t, poll=0, since=None, sleep=lambda s: None))
check("twin: no timeout -> one watch call, every message once",
      [m.id for m in got] == ["m0001", "m0002"] and t.calls == [None], (t.calls, [m.id for m in got]))

print(f"RECORD: checks={len(RAN)} failed={len(FAILED)}")
sys.exit(1 if FAILED else 0)
