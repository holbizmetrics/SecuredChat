# Encrypted messages, version 1

**Status:** built 2027-01-01 on branch `feat/encrypted-messages`; NOT merged, not yet reviewed by another model family, pilot between two
devices not yet run. Code: `cli/envelope.py`. Tests: `cli/test_envelope.py`. Decisions and reasons:
`DESIGN-NOTE-optional-e2e-encryption-2026-11-20.md`.

## What it needs
On every machine that sends or reads encrypted messages: **`ssh-keygen` from OpenSSH 8.2 or newer** (keys and signatures; on Debian and Ubuntu the package
`openssh-client`) and **the Python package `cryptography`**. If one is missing, nothing is sent or opened, and the message says which. Tried with cryptography 40.0.2
on Python 3.10 (Windows).

## Using it
```
chat.py keygen                       # once: your signing key
chat.py trust bob "ssh-ed25519 ..."  # once per peer: their signing key, received OUTSIDE the bus
chat.py enc-keygen                   # once: your encryption key, published in the room with your signature
chat.py send "text" --to bob --encrypt
```
Reading needs no option: `recv`, `recv --id` and `watch` open what is meant for you. Lists (`--summary`) and `--json` never decrypt.
Once anything encrypted has gone between you and a peer in a room, in either direction, all later messages to that peer are encrypted too, with
or without `--reply-to` and from any machine whose copy of the bus shows it. A send that stays readable although encryption is set up says so.
`--plain` is the only way to send readable text there. **If encryption is not possible, nothing is sent.**

If a peer's key changes, sending stops and shows both fingerprints. Ask the peer outside the bus, then `enc-accept bob <new fingerprint>`.
This holds even if the new key is correctly signed: a stolen signing key must not be enough to redirect messages quietly.

## What it protects, and what not
Whoever can read the bus repository, but holds no private key of a named reader, cannot read the text, and cannot test guesses against a
checksum of it. Changing a message, or passing it on under another sender, reader, kind, thread, id, room or bus, makes it unreadable.

**What stays visible:** time, id, sender, recipient, kind, `reply_to`, signature, the readers' names and key fingerprints, the commit
history, and the length rounded up to 256 bytes.

**Limits:**
- Whoever gets a reader's private key can read every message ever encrypted to it, old ones included. There is no forward secrecy.
- Private keys lie unencrypted in the config folder, like the signing keys. On Windows, file access rights are those of the folder.
- **Losing the encryption key means its messages are gone.** There is no recovery.
- "Readable for bob" means bob's machine. If bob is a session of a hosted model, the text goes to that service as soon as it is opened.
- The sender's name is as good as the signature. Without a pinned key for the sender, the text is shown with "SENDER NOT CONFIRMED".
- The program prints a decrypted text like any other. Logs and transcripts of the reading side contain it in the clear.
- Someone who can rewrite the bus can withhold messages or key records. Deleting a record is not noticed before a first contact.
- After `compact`, old key records may be archived. Known peers are remembered locally; a NEW peer may need you to run `enc-keygen` again.
- "Encrypted before" is read from this machine's copy of the bus plus a local memory. If the copy is old and the memory empty, the first message can
  still go out readable; the confirmation then lacks the word ENCRYPTED.
- Anybody who can write to the bus can post an encrypted-looking message in your peer's name and so make your client insist on encryption. That
  can stop a message, never expose one.
- A text can imitate this program's own lines. Only lines above a message's `[sender]` line come from the program; a text that contains such
  lines is announced there.
- `connect` (live, `--transport webrtc`) does not use this format. Its texts do not go over the bus, but each side keeps them readable locally.
- Not in version 1: messages to the whole room, groups (the format allows 16 readers, the command names one), web peers, bare-name
  addressing. PCLA's `bus-send.sh` does not know encrypted messages yet: it compares the sent text with the bus and would report a difference.

## Format
The body is two lines: a fixed notice for clients that do not know the format, then `SCENC1.` + base64url (no padding) of a JSON object:

| field | content |
|---|---|
| `v` | `1` |
| `epk` | 32 bytes, the message's one-time X25519 public key |
| `readers` | list, sorted by name: `reader` (identity), `kid` (key fingerprint), `key` (48 bytes, the wrapped content key) |
| `ct` | the ciphertext |

- **Fingerprint** `kid`: first 32 hex characters of SHA-256(`"securedchat-enc1 key\0"` + public key).
- **Content key** K: 32 random bytes per message.
- **Wrapping**, per reader R: `S = X25519(one-time private, R)`; `W = HKDF-SHA256(S, salt = epk + R, info = "securedchat-enc1 wrap", 32 bytes)`;
  `key = ChaCha20-Poly1305(W, nonce 0, K)`. An all-zero S is refused by the library.
- **Plaintext:** 4 bytes length (big-endian) + UTF-8 text + zero bytes up to a multiple of 256.
- **Ciphertext:** `ChaCha20-Poly1305(K, nonce 0, plaintext, bound data)`. Bound data = `"securedchat-enc1 body\0"` + compact ASCII JSON, keys sorted, of
  `[{v, epk, readers}, {id, from, to, kind, reply_to, room, bus}]`. Room and bus are taken from where the message is READ.
- **Nonce 0** is safe here because K and every W encrypt exactly one thing. A change that encrypts twice with one of them breaks the format.
- **Order:** encrypt, then sign. The normal message signature covers the encrypted body. A reader judges the signature first; an unsigned or wrongly
  signed encrypted message is not decrypted.
- **Key record:** a signed message of kind `enckey`, body `{"identity", "public", "securedchat_enckey": 1}`. It counts only if the pinned signing key of that
  identity verifies it; the newest one counts.
