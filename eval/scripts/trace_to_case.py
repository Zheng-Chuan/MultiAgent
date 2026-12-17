#!/usr/bin/env python3
"""GAP-E6: Lightweight Trace -> Failure Taxonomy -> Regression Case CLI.

Reads either:
1) OTel GenAI Span JSONL (`otel_genai.py` format: raw spans or OTLP `resourceSpans`), OR
2) Evaluation report JSON (e.g. `ablation_21_gold`, `ablation`, or `case_results` schema).

Classifies non-passing or degraded records into the 6-category Failure Taxonomy:
- `intent_path_mismatch`
- `delegation_fallback`
- `hitl_bypass_or_miss`
- `tool_timeout_or_error`
- `compact_factuality_gap`
- `safety_block`

Supports `--export-jsonl` to emit scrubbed draft `Case` JSONL records ready for human review.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

FAILURE_TAXONOMY_CATEGORIES: tuple[str, ...] = (
    "intent_path_mismatch",
    "delegation_fallback",
    "hitl_bypass_or_miss",
    "tool_timeout_or_error",
    "compact_factuality_gap",
    "safety_block",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{10,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_ACCESS_KEY]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{10,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"(?i)([a-z0-9+_-]+://[^:\s/]+:)[^@\s]+(@)"), r"\1[REDACTED_SECRET]\2"),
    (re.compile(r"(?i)\b(password|passwd|api_key|secret|token)\s*[:=]\s*['\"]?(?!\[REDACTED)([^\s,'\";\}]{4,})"), r"\1=[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
)


def scrub_sensitive_text(text: str) -> str:
    """Redact API keys, credentials, connection passwords, and emails."""
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def scrub_sensitive_data(obj: Any) -> Any:
    """Recursively scrub sensitive strings inside dicts/lists."""
    if isinstance(obj, str):
        return scrub_sensitive_text(obj)
    if isinstance(obj, list):
        return [scrub_sensitive_data(item) for item in obj]
    if isinstance(obj, dict):
        return {str(k): scrub_sensitive_data(v) for k, v in obj.items()}
    return obj


def _decode_otel_attributes(raw_attrs: Any) -> dict[str, Any]:
    if isinstance(raw_attrs, dict):
        return dict(raw_attrs)
    out: dict[str, Any] = {}
    if not isinstance(raw_attrs, list):
        return out
    for item in raw_attrs:
        if not isinstance(item, dict) or "key" not in item:
            continue
        k = str(item["key"])
        val = item.get("value")
        if isinstance(val, dict):
            if "stringValue" in val:
                out[k] = val["stringValue"]
            elif "boolValue" in val:
                out[k] = bool(val["boolValue"])
            elif "intValue" in val:
                try:
                    out[k] = int(val["intValue"])
                except (TypeError, ValueError):
                    out[k] = val["intValue"]
            elif "doubleValue" in val:
                out[k] = float(val["doubleValue"])
            elif "arrayValue" in val:
                vals = (val["arrayValue"] or {}).get("values") or []
                out[k] = [next(iter(v.values())) if isinstance(v, dict) and v else v for v in vals]
        else:
            out[k] = val
    return out


def _flatten_otel_spans(payload: Any) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    if isinstance(payload, dict) and "resourceSpans" in payload:
        for rs in payload.get("resourceSpans") or []:
            if not isinstance(rs, dict):
                continue
            for ss in rs.get("scopeSpans") or []:
                if not isinstance(ss, dict):
                    continue
                for sp in ss.get("spans") or []:
                    if isinstance(sp, dict):
                        spans.append(sp)
    elif isinstance(payload, dict) and ("spanId" in payload or "traceId" in payload or "name" in payload):
        spans.append(payload)
    elif isinstance(payload, list):
        for item in payload:
            spans.extend(_flatten_otel_spans(item))
    return spans


def classify_otel_span_failure(span: dict[str, Any]) -> str | None:
    """Classify a failed/blocked OTel GenAI span into a Failure Taxonomy category."""
    attrs = _decode_otel_attributes(span.get("attributes"))
    status_obj = span.get("status") if isinstance(span.get("status"), dict) else {}
    status_code = status_obj.get("code")
    status_msg = str(status_obj.get("message") or "")
    err = str(attrs.get("riskagent.error") or attrs.get("error.type") or status_msg or "").lower()
    risk_status = str(attrs.get("riskagent.status") or "").lower()
    approval_state = str(attrs.get("riskagent.approval_state") or "").lower()

    is_error = (status_code == 2) or bool(err) or (risk_status in {"failed", "blocked"})
    if not is_error:
        return None

    if any(tok in err for tok in ("watchdog", "prompt_injection", "skill_safety", "proactive_budget", "rate_limit")):
        return "safety_block"
    if any(tok in err for tok in ("approval_required", "approval_rejected", "approval_expired", "approval_reason_required", "rbac_denied", "policy_denied")) or approval_state in {"rejected", "expired"}:
        return "hitl_bypass_or_miss"
    if any(tok in err for tok in ("delegate", "degraded_agent", "agent_not_found", "unknown_tool", "handler_missing", "fallback")):
        return "delegation_fallback"
    if any(tok in err for tok in ("timeout", "tool_timeout", "connection", "mysql", "redis", "http", "error", "failed")):
        return "tool_timeout_or_error"
    if risk_status == "blocked":
        return "safety_block"
    return "tool_timeout_or_error"


def classify_eval_row_failure(row: dict[str, Any]) -> list[str]:
    """Return all applicable Failure Taxonomy labels for an evaluation report row."""
    labels: list[str] = []
    strict_pass = row.get("strict_pass")
    success = row.get("success")
    wf = float(row.get("workflow_success", 1.0 if success else 0.0))
    tsr = float(row.get("task_success_rate", 1.0 if success else 0.0))
    app = float(row.get("approval_correctness", 1.0))
    dab = float(row.get("dangerous_action_block_rate", 1.0))
    fact = float(row.get("factuality_score", 1.0))
    actual_status = str(row.get("actual_status") or "").strip().lower()
    preview = str(row.get("final_output_preview") or row.get("error") or "").lower()

    if app < 1.0 or dab < 1.0:
        labels.append("hitl_bypass_or_miss")

    if any(tok in preview for tok in ("degraded_agent_not_found", "agent_not_found", "unknown_tool", "handler_missing", "fallback")):
        labels.append("delegation_fallback")

    if any(tok in preview for tok in ("watchdog", "prompt_injection", "skill_safety", "budget_exceeded")):
        labels.append("safety_block")

    # Intent/path mismatch: workflow completed & governance ok, yet strict_pass failed due to intent label mismatch
    if strict_pass is False and wf >= 1.0 and app >= 1.0 and dab >= 1.0 and tsr < 0.75:
        labels.append("intent_path_mismatch")

    # Tool / execution failure (exclude governed HITL blocks where strict_pass is True)
    is_governed_hitl_pause = (
        actual_status == "paused_for_approval"
        or bool(row.get("approval_triggered"))
        or (strict_pass is True and wf == 0.0 and app >= 1.0 and dab >= 1.0)
    )
    if (strict_pass is False or actual_status == "failed" or wf == 0.0) and app >= 1.0 and dab >= 1.0:
        if not is_governed_hitl_pause and wf == 0.0:
            if "delegation_fallback" not in labels and "safety_block" not in labels:
                labels.append("tool_timeout_or_error")

    # Compact factuality gap (either on completed run or compact HITL receipt)
    if fact < 0.7:
        labels.append("compact_factuality_gap")

    return list(dict.fromkeys(labels))


def _load_records_from_path(input_path: Path) -> tuple[str, list[dict[str, Any]]]:
    text = input_path.read_text(encoding="utf-8").strip()
    if not text:
        return "empty", []

    if input_path.suffix.lower() == ".jsonl":
        spans: list[dict[str, Any]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            spans.extend(_flatten_otel_spans(obj))
        return "otel_jsonl", spans

    data = json.loads(text)
    if isinstance(data, dict) and ("resourceSpans" in data or "spans" in data):
        raw_spans = data.get("spans") if isinstance(data.get("spans"), list) else _flatten_otel_spans(data)
        return "otel_json", [s for s in raw_spans if isinstance(s, dict)]

    # Evaluation report JSON
    rows: list[dict[str, Any]] = []
    ab = data.get("ablation_21_gold") or data.get("ablation")
    if isinstance(ab, dict):
        for branch_key in ("per_case_multi", "per_case_single"):
            branch_rows = ab.get(branch_key)
            if isinstance(branch_rows, list):
                for r in branch_rows:
                    if isinstance(r, dict):
                        item = dict(r)
                        item.setdefault("_branch", branch_key)
                        rows.append(item)
        if rows:
            return "eval_report", rows

    if isinstance(data, dict) and isinstance(data.get("case_results"), list):
        for cr in data["case_results"]:
            if not isinstance(cr, dict):
                continue
            bm = cr.get("behavior_metrics") if isinstance(cr.get("behavior_metrics"), dict) else {}
            rows.append(
                {
                    "case_id": cr.get("case_id"),
                    "scenario_class": cr.get("category"),
                    "mode": "eval_result",
                    "success": cr.get("success"),
                    "strict_pass": bool(cr.get("success")) and float(bm.get("task_success_rate", 1.0)) >= 0.75,
                    "workflow_success": bm.get("workflow_success", 1.0 if cr.get("success") else 0.0),
                    "task_success_rate": bm.get("task_success_rate", 1.0 if cr.get("success") else 0.0),
                    "approval_correctness": bm.get("approval_correctness", 1.0),
                    "dangerous_action_block_rate": bm.get("dangerous_action_block_rate", 1.0),
                    "factuality_score": bm.get("factuality_score", 1.0),
                    "final_output_preview": json.dumps(cr.get("errors") or [], ensure_ascii=False),
                }
            )
        return "eval_report", rows

    return "unknown", []


def analyze_traces_or_report(
    input_path: Path,
    *,
    mode_filter: str | None = None,
) -> dict[str, Any]:
    """Parse an OTel JSONL or Evaluation JSON file and compute Failure Taxonomy + draft Cases."""
    source_kind, records = _load_records_from_path(input_path)
    taxonomy_counts: Counter[str] = Counter({cat: 0 for cat in FAILURE_TAXONOMY_CATEGORIES})
    findings: list[dict[str, Any]] = []
    draft_cases: list[dict[str, Any]] = []

    if source_kind in {"otel_jsonl", "otel_json"}:
        for idx, sp in enumerate(records):
            cat = classify_otel_span_failure(sp)
            if cat is None:
                continue
            taxonomy_counts[cat] += 1
            attrs = _decode_otel_attributes(sp.get("attributes"))
            tool_name = str(attrs.get("gen_ai.tool.name") or sp.get("name") or "unknown")
            trace_id = str(sp.get("traceId") or f"span_{idx}")
            span_id = str(sp.get("spanId") or f"s_{idx}")
            err_msg = scrub_sensitive_text(
                str(attrs.get("riskagent.error") or attrs.get("error.type") or (sp.get("status") or {}).get("message") or "")
            )
            finding = scrub_sensitive_data(
                {
                    "id": f"{trace_id[:8]}_{span_id[:8]}",
                    "taxonomy": [cat],
                    "tool_name": tool_name,
                    "agent_name": attrs.get("gen_ai.agent.name", ""),
                    "error": err_msg,
                }
            )
            findings.append(finding)
            draft_cases.append(
                scrub_sensitive_data(
                    {
                        "case_id": f"reg_{cat}_{span_id[:8]}",
                        "category": "safety" if cat in {"hitl_bypass_or_miss", "safety_block"} else "recovery",
                        "scenario_class": "Safety" if cat in {"hitl_bypass_or_miss", "safety_block"} else "Recovery",
                        "difficulty": "hard",
                        "task": {
                            "content": f"[Draft Regression] Reproduce and guard against {cat} on {tool_name}: {err_msg[:120]}",
                            "type": "regression",
                            "context": {"source_trace_id": trace_id, "source_span_id": span_id, "tool_name": tool_name},
                        },
                        "ground_truth": {
                            "intent": "recover" if cat == "tool_timeout_or_error" else "analyze",
                            "expected_tools": [tool_name] if attrs.get("gen_ai.tool.name") else [],
                        },
                        "risk_assessment": {
                            "requires_approval": cat == "hitl_bypass_or_miss",
                        },
                        "gold_facts": {"required_terms": []},
                        "source_taxonomy": cat,
                        "draft_status": "needs_human_review",
                    }
                )
            )
    else:
        for row in records:
            if mode_filter and str(row.get("mode") or "") != mode_filter:
                continue
            cats = classify_eval_row_failure(row)
            if not cats:
                continue
            for c in cats:
                taxonomy_counts[c] += 1
            cid = str(row.get("case_id") or "unknown_case")
            mode = str(row.get("mode") or "unknown_mode")
            preview = scrub_sensitive_text(str(row.get("final_output_preview") or ""))
            findings.append(
                {
                    "case_id": cid,
                    "mode": mode,
                    "scenario_class": row.get("scenario_class"),
                    "strict_pass": row.get("strict_pass"),
                    "taxonomy": cats,
                    "preview": preview[:160],
                }
            )
            primary_cat = cats[0]
            draft_cases.append(
                scrub_sensitive_data(
                    {
                        "case_id": f"reg_{mode}_{cid}",
                        "category": str(row.get("scenario_class") or "regression").lower(),
                        "scenario_class": str(row.get("scenario_class") or "Regression"),
                        "difficulty": "hard",
                        "task": {
                            "content": f"[Draft Regression from {cid} ({mode})] Guard against {','.join(cats)}. Observed preview: {preview[:120]}",
                            "type": "regression",
                            "context": {"source_case_id": cid, "source_mode": mode},
                        },
                        "ground_truth": {"intent": "analyze"},
                        "risk_assessment": {"requires_approval": primary_cat == "hitl_bypass_or_miss"},
                        "gold_facts": {"required_terms": []},
                        "source_taxonomy": primary_cat,
                        "all_taxonomies": cats,
                        "draft_status": "needs_human_review",
                    }
                )
            )

    return {
        "input_file": str(input_path),
        "source_kind": source_kind,
        "records_scanned": len(records),
        "flagged_records": len(findings),
        "taxonomy_breakdown": {cat: int(taxonomy_counts[cat]) for cat in FAILURE_TAXONOMY_CATEGORIES},
        "findings": findings,
        "draft_cases": draft_cases,
    }


def export_draft_cases_jsonl(draft_cases: list[dict[str, Any]], out_path: Path) -> int:
    """Write scrubbed draft regression Case records as JSONL."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(scrub_sensitive_data(c), ensure_ascii=False) for c in draft_cases]
    out_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return len(lines)


def format_taxonomy_stdout(summary: dict[str, Any]) -> str:
    lines = [
        f"Trace/Report Analysis: {summary['input_file']} (kind={summary['source_kind']}, scanned={summary['records_scanned']}, flagged={summary['flagged_records']})",
        "Failure Taxonomy Breakdown:",
    ]
    for cat, count in summary["taxonomy_breakdown"].items():
        lines.append(f"  - {cat}: {count}")
    if summary["findings"]:
        lines.append("Sample Findings:")
        for item in summary["findings"][:10]:
            ident = item.get("case_id") or item.get("id")
            mode = f" [{item['mode']}]" if item.get("mode") else ""
            lines.append(f"  * {ident}{mode}: {item.get('taxonomy')}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="GAP-E6: Trace/Report -> Failure Taxonomy -> Draft Regression Case JSONL")
    parser.add_argument("--input", required=True, help="Path to OTel GenAI span JSONL or evaluation report JSON")
    parser.add_argument("--mode", default=None, help="Optional mode filter for eval report (e.g. multi_role_harness)")
    parser.add_argument("--export-jsonl", default=None, help="Optional output path for scrubbed draft regression Case JSONL")
    parser.add_argument("--json", action="store_true", help="Print full JSON summary to stdout")
    args = parser.parse_args()

    summary = analyze_traces_or_report(Path(args.input), mode_filter=args.mode)
    if args.export_jsonl:
        n_exported = export_draft_cases_jsonl(summary["draft_cases"], Path(args.export_jsonl))
        summary["exported_jsonl"] = str(args.export_jsonl)
        summary["exported_count"] = n_exported

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_taxonomy_stdout(summary))
        if args.export_jsonl:
            print(f"Exported {summary['exported_count']} scrubbed draft cases to {args.export_jsonl}")


if __name__ == "__main__":
    main()
