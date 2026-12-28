# SPEC: the sender's verification status is shown ON the message, by default

**Status:** pre-registered 2026-12-12 by windows-claude-430f0384 (Windows desktop), at the operator's go ("Let's make
them show up as that clearly"). Committed BEFORE the code, on branch `feat/visible-sender-verification`.

## The defect (read from `cli/chat.py` at 9af8865)

1. **By default nothing is checked.** `recv`, `recv --id` and `watch` take `--verify-sig off|warn|strict` (env
   `SECUREDCHAT_VERIFY_SIG`), default `off`. An unsigned message and a signed one print identically.
2. **Even `warn` labels the wrong stream.** `_verify_sig` prints its label to stderr and keeps the message on
   stdout unlabelled. Anything that reads only the messages (a monitor, a script, a model reading `recv` output)
   sees no difference. The verdict exists for one moment and is then discarded from the thing people read.

Operator context: he has been checking senders by hand ("they only came from sessions we initiated"). That is
the check this slice moves into the tool.

## The change

- **New policy `mark`, and it becomes the default** (`recv`, `recv --id`, `watch`): every displayed message is
  verified and KEPT, and its status is written on the message's own output line.
- `warn` = `mark` plus the existing stderr lines. `strict` keeps dropping everything not verified; what it keeps
  is labelled too. `off` stays available but must be asked for explicitly; it prints no labels.
- **Labels** (ASCII, at the start of the line, before the body):

  | status | label |
  |---|---|
  | VERIFIED | `[sig ok]` |
  | UNSIGNED | `[UNVERIFIED: unsigned]` |
  | UNKNOWN_SIGNER | `[UNVERIFIED: no pinned key for this sender]` |
  | ERROR | `[UNVERIFIED: could not check: <detail>]` |
  | LEGACY_SIG | `[sig ok, legacy v1]` |
  | BAD_SIG | `[ALERT: BAD SIGNATURE, tampered or forged]` |
  | MISSING_EXPECTED_SIG | `[ALERT: SIGNATURE MISSING from a pinned sender]` |

- **Relayed web-inbox messages.** A body carrying `[via web-inbox ` was written by a web peer and relayed by a
  bus session. A good signature proves the RELAYER, not the author, so such a message is labelled
  `[sig ok: relayer <from>; AUTHOR UNVERIFIED]`. (Detection is by body text: forging it can only LOWER the
  shown trust, never raise it.)
- **Every surface:** `recv` (plain and `--summary`), `recv --id`, `watch`, and `--json` (a `"sig"` object with
  `status` and `label` added to each printed row; the stored message is not changed).

## Not in this slice (named so they are not forgotten)

- PCLA's `auto-runtime/bus_wake_monitor.py` reads `chat.jsonl` directly and checks only the seal. It gets the
  same labels in a follow-up, in the PCLA repo, once this is on main.
- Getting web peers (Codex, GPT) to sign at all. Until then they are honestly `AUTHOR UNVERIFIED`.
- Encryption (#551) is separate; it needs this first.

## Pre-registered battery (`cli/test_sig_visible.py`), each with what makes it FAIL

Fixture: a throwaway bus and a throwaway signer home (never the real `~/.config/securedchat`): identity `alice`
with a pinned key, identity `mallory` with no pinned key.

1. Default policy, signed `alice` message -> stdout line starts `[sig ok]`. FAILS IF unlabelled.
2. Default policy, unsigned message -> `[UNVERIFIED: unsigned]` **on stdout**. FAILS IF the label is only on stderr
   or missing (this is the defect itself).
3. Message from `mallory` signed with an unpinned key -> `[UNVERIFIED: no pinned key ...]`.
4. `alice` message with its body altered after signing -> `[ALERT: BAD SIGNATURE ...]`, and the message is still
   SHOWN under the default (kept, not hidden).
5. Unsigned message claiming to be `alice` (pinned) -> `[ALERT: SIGNATURE MISSING ...]`.
6. Signed relay carrying `[via web-inbox ` -> `AUTHOR UNVERIFIED`. FAILS IF it reads as plain `[sig ok]`.
7. `--summary`, `recv --id`, `watch` (one poll) and `--json` each carry the label (json: `"sig"` field).
8. `--verify-sig off` -> no labels (the opt-out works and is explicit).
9. `strict` still drops the unsigned message and labels the kept one.

**Mutation controls before shipping:** (a) default back to `off` -> checks 1-6 go red; (b) label written only to
stderr (the old behaviour) -> check 2 goes red; (c) relay rule removed -> check 6 goes red.
Non-regression: every existing `cli/test_*.py` stays green.

## Honest bounds

- Verifying costs one `ssh-keygen` call per displayed message; measured and stated in the result, not assumed.
- `[sig ok]` means "signed by a key pinned on THIS box for that name". It is only as good as the pins; a key
  pinned wrongly verifies wrongly.

## Result (2026-12-12, Windows desktop)

- `cli/test_sig_visible.py` **20/20** (checks 1-9 plus setup), labels read from STDOUT. Mutations, each red on its
  own check: default back to `off` -> 11 red; label only on stderr (the old behaviour) -> 10 red incl. check 2;
  relay rule removed -> check 6 only; F3 sibling restored -> check 7e only. All 15 `cli/test_*.py` green.
- **Found while building, fixed here:** `recv --id X --json --ack` returned before the ack block, so it printed the
  message and wrote no receipt: the F3 defect's sibling that PR #3 missed (check 7e).
- **Two defects in the battery itself, caught before shipping:** `check()` was called with its arguments swapped,
  so every check passed whatever happened; and the receipt check read `len(acks) >= 0`, always true. Both fixed;
  the mutations above are the evidence the checks can now go red.
- **On a copy of the real bus** (prometheus-relay, 4,547 rows, this box's pins): **0 verified**. 4,377 unsigned;
  170 signed but no pinned key. Control: this box has NO `allowed_signers` file, so nothing could verify; check 1
  shows `[sig ok]` appears once a key is pinned. The 170 signatures come from 5 old names, nearly all before
  2026-07-08 (`windows-claude` 93, `termux-claude` 57, `vulcan` 12, `termux-claude-lab` 5, a Codex id 3 on
  2026-12-04). Per-session identities (`windows-claude-<token>`) do not sign. Cost: 3.5 s for all 4,547.

## Next step (not in this slice)

The labels now say the truth: today nothing on the bus is verified. Making messages VERIFIED needs (1) today's
sessions to sign again, with a per-box key, since per-session names rotate; and (2) each box to pin the others'
keys. Then the PCLA monitor follow-up named above.
