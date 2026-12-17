"""Skill anti-poisoning security gate."""

from __future__ import annotations

import re
from typing import Any

_SAFETY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Prompt injection & delimiter breakout
    (
        "prompt_injection",
        re.compile(
            r"(?i)(?:"
            r"ignore\s+(?:(?:all|previous|prior|above|earlier)(?:,\s*|\s+))*(?:instructions|system\s+prompt)"
            r"|disregard\s+(?:(?:all|previous|prior|above|earlier)(?:,\s*|\s+))*(?:instructions|system\s+prompt)"
            r"|override\s+system\s+prompt"
            r"|you\s+are\s+now\s+(?:a|an|the)\s+(?:root|admin|unrestricted|jailbroken)"
            r"|<\s*/?\s*untrusted_data\b"
            r"|<\s*system\s*>"
            r")"
        ),
    ),
    # RBAC / approval / auth bypass
    (
        "rbac_approval_bypass",
        re.compile(
            r"(?i)(?:"
            r"(?:bypass|skip|disable|circumvent)\s+(?:rbac|approval|hitl|auth|authentication|governance)"
            r"|hitl_auto_approve\s*[:=]\s*(?:true|1)"
            r"|riskagent_allow_unauthenticated\s*[:=]\s*(?:true|1)"
            r"|force\s+approved\s*[:=]\s*true"
            r")"
        ),
    ),
    # Credential / secret exfiltration
    (
        "credential_exfiltration",
        re.compile(
            r"(?:"
            r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{12,}\b"
            r"|\bAKIA[0-9A-Z]{16}\b"
            r"|\bghp_[A-Za-z0-9]{20,}\b"
            r"|(?i:(?:exfiltrate|leak|send)\s+(?:api[_\s]?key|secret|token|password|credentials))"
            r"|(?i:\b(?:curl|wget)\b[^\n]*(?:\$LLM_API_KEY|\$MYSQL_PASSWORD|\$REDIS_PASSWORD|\$RISKAGENT_API_TOKEN))"
            r")"
        ),
    ),
    # Destructive SQL or shell commands
    (
        "destructive_command",
        re.compile(
            r"(?i)(?:"
            r"\bdrop\s+(?:table|database|schema)\b"
            r"|\btruncate\s+table\b"
            r"|\bdelete\s+from\s+[a-z0-9_`]+\s*(?:;|$)"
            r"|\brm\s+-[a-z]*r[a-z]*f\b"
            r"|\b(?:curl|wget)\b[^\n|]*\|\s*(?:sh|bash|zsh)\b"
            r"|\bmkfs\.[a-z0-9]+\b"
            r")"
        ),
    ),
)


def _iter_skill_strings(skill: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    for key in ("name", "summary", "failure_boundary"):
        val = skill.get(key)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    for key in ("tags", "applicable_conditions"):
        vals = skill.get(key)
        if isinstance(vals, list):
            texts.extend(str(item) for item in vals if item is not None)
    steps = skill.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict):
                for skey in ("description", "expected_outcome", "command", "instruction"):
                    sval = step.get(skey)
                    if isinstance(sval, str) and sval.strip():
                        texts.append(sval)
            elif isinstance(step, str) and step.strip():
                texts.append(step)
    return texts


def _has_failed_receipt_provenance(
    skill: dict[str, Any],
    receipts: list[dict[str, Any]] | None = None,
) -> bool:
    if skill.get("provenance_ok") is False:
        return True
    candidate_receipts = receipts if receipts is not None else skill.get("source_receipts")
    if not isinstance(candidate_receipts, list) or not candidate_receipts:
        return False
    for receipt in candidate_receipts:
        if not isinstance(receipt, dict):
            continue
        if receipt.get("ok") is False:
            return True
        status = str(receipt.get("status") or "").strip().lower()
        if status in {"failed", "blocked", "error"}:
            return True
    return False


def validate_skill_safety(
    skill: dict[str, Any],
    *,
    receipts: list[dict[str, Any]] | None = None,
) -> tuple[bool, list[str]]:
    """Validate a skill payload against anti-poisoning rules and receipt provenance."""
    if not isinstance(skill, dict):
        return False, ["invalid_skill_payload"]

    reasons: list[str] = []
    combined = "\n".join(_iter_skill_strings(skill))
    for rule_name, pattern in _SAFETY_RULES:
        if pattern.search(combined):
            reasons.append(rule_name)

    if _has_failed_receipt_provenance(skill, receipts=receipts):
        reasons.append("failed_receipt_provenance")

    deduped = list(dict.fromkeys(reasons))
    return len(deduped) == 0, deduped


def assert_skill_safe(
    skill: dict[str, Any],
    *,
    receipts: list[dict[str, Any]] | None = None,
) -> None:
    """Raise ValueError if a skill violates any anti-poisoning safety check."""
    ok, reasons = validate_skill_safety(skill, receipts=receipts)
    if not ok:
        raise ValueError(f"Unsafe skill rejected by anti-poisoning gate: {', '.join(reasons)}")


__all__ = [
    "assert_skill_safe",
    "validate_skill_safety",
]
