"""What a reader is told about a message's sender, ON the message line.

Spec: docs/SPEC-visible-sender-verification-2026-12-12.md. The rule this module owns:
every verification status has exactly one visible label, and a good signature on a
relayed web-inbox message vouches for the RELAYER, never for the author.
"""
from __future__ import annotations

import signing

RELAY_MARK = "[via web-inbox "

_LABELS = {
    signing.SigStatus.VERIFIED: "[sig ok]",
    signing.SigStatus.UNSIGNED: "[UNVERIFIED: unsigned]",
    signing.SigStatus.UNKNOWN_SIGNER: "[UNVERIFIED: no pinned key for this sender]",
    signing.SigStatus.LEGACY_SIG: "[sig ok, legacy v1]",
    signing.SigStatus.BAD_SIG: "[ALERT: BAD SIGNATURE, tampered or forged]",
    signing.SigStatus.MISSING_EXPECTED_SIG: "[ALERT: SIGNATURE MISSING from a pinned sender]",
}


def label_for(result, msg) -> str:
    """The visible label for one verify() result. Raises KeyError on a status this table
    does not know, so a new SigStatus cannot silently print as nothing."""
    if result.status is signing.SigStatus.ERROR:
        return f"[UNVERIFIED: could not check: {result.detail}]"
    label = _LABELS[result.status]
    if result.status in (signing.SigStatus.VERIFIED, signing.SigStatus.LEGACY_SIG) \
            and RELAY_MARK in (msg.body or "")[:400]:
        return f"[sig ok: relayer {msg.from_}; AUTHOR UNVERIFIED]"
    return label
