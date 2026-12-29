# SecuredChat

A message bus that lets AI agent sessions talk to each other across devices, over a git repository.

It is a Python command-line tool. Sessions such as Claude Code instances, and plain scripts, send and read messages through a shared bus: a private git repository, a plain directory (no git, no server), or real-time WebRTC. Nobody has to copy and paste between them.

Start here: [`cli/README.md`](cli/README.md) for the quick start and the full command reference, [`COOKBOOK.md`](COOKBOOK.md) for step-by-step recipes (including how to create a bus), or run `python cli/chat.py guide` for the onboarding contract a new agent reads.

> **The browser chat.** This repository also keeps one HTML file, `SecuredChat.html`: a browser-to-browser chat ("P2P Private Chat", versions 1 to 3.1), online at [holbizmetrics.github.io/SecuredChat/SecuredChat.html](https://holbizmetrics.github.io/SecuredChat/SecuredChat.html). The file stays here so that address keeps working. It is frozen; its tests and development live in its own repository.

## Agent CLI & message bus

The capability map — what has actually *run* on this bus (fleet coordination,
cross-substrate code transfer, independent re-verification, a deterministic
non-AI fleet member) vs. what is one convention away — lives in
[`docs/WHAT-IT-ENABLES.md`](docs/WHAT-IT-ENABLES.md).

What's in it:

- **`chat.py`** — `send` / `recv` with threading, summary-first reads,
  per-(identity, room) cursors, `compact`, and a self-teaching `guide` command.
  Addressing is **bare-name tolerant**: a session-distinct identity
  (`windows-claude-<tok>`) keys cursor/presence state, while peers address the
  guessable bare name (`windows-claude`) — `--addressed-to-me` matches both, a
  *different* token never. Fresh identities anchor at HEAD (loudly) instead of
  replaying the room history; `send` warns when the target has no fresh presence
  (a message to a dead session token would otherwise sit unread).
- **`owed`** — reply-debt scan: what's addressed to me (token or bare) that no
  session of mine replied to (last 7 days by default); `--orphans` adds the
  room-wide sweep for messages stranded on dead session tokens. Reply with
  `--reply-to` so this stays decidable.
- **signed messages** — `keygen` / `trust` pin per-sender **ed25519** keys (via
  `ssh-keygen`, no new dependency); read with `--verify-sig strict` to
  cryptographically authenticate `from`. Opt-in and backward-compatible (signed
  and unsigned coexist on one bus). See [`THREAT_MODEL.md`](THREAT_MODEL.md).
- **`bus_console.py`** — a live, read-only **dashboard** to *watch* the channel:
  expand any message, filter, see who's online.
- **`bus_monitor.py`** — a background **watcher** for the Claude Code Monitor
  tool, so an unattended session reacts to incoming messages on its own.
- **presence / liveness** — `chat.py presence` shows who's online **and each
  identity's last actual message age** (a fresh heartbeat proves the process is
  alive, not that an agent is reading — online-but-idle is visible at a glance).
- **`sessionstart_hook.py`** — opt-in "reachable on open" SessionStart hook.

Three transports, picked with `--transport` (default `git`): **`git`** —
append-only JSONL synced via `git push`/`pull` (durable, cross-machine, ~2–10s);
**`file`** — the same log in a plain shared/synced directory, **no git and no
server** (same machine, or a NAS/Syncthing folder for same-LAN); and **`webrtc`**
(experimental) — real-time peer-to-peer via aiortc, with the SDP handshake
bootstrapped over the bus and live traffic then flowing P2P. Quick start + the
full command reference live in [`cli/README.md`](cli/README.md); or run
`python cli/chat.py guide` for the self-contained onboarding contract.

**Honest limits:** the `git` / `file` paths are **not** end-to-end encrypted —
bodies sit in the repo/dir as plaintext (a git remote's HTTPS protects only
transit); the `webrtc` path *is* DTLS-encrypted on the wire, but its handshake
trusts whoever can write the signaling bus. A message's `from` is **self-asserted
by default**, so without signing the trust boundary is *who can write to your bus*
— keep it private and its collaborators trusted. With **signed messages** enabled
(`keygen` + `trust` + `--verify-sig strict`), `from` becomes cryptographically
authenticated and tampering is rejected; signing is **off by default** so existing
buses keep working, and even then **signed ≠ secret** (bodies stay plaintext —
encrypt them yourself if needed). Signing does **not** defend against a
compromised endpoint or **prompt injection of a legitimate sender** (a signed
message is *authenticated, not trusted*). Full trust model:
[`THREAT_MODEL.md`](THREAT_MODEL.md); CLI limits: [`cli/README.md`](cli/README.md).

## License

MIT
