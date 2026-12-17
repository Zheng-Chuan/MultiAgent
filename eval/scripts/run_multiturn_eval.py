#!/usr/bin/env python3
"""GAP-E3: Multi-Turn Interactive Eval + Saved-Report OutcomeAssertion Evaluation.

Evaluates:
1) OutcomeAssertion & split factuality (`query_answer_factuality` / `hitl_block_protocol_completeness`)
   on archived evaluation reports (2026-12-16 21-gold & 2026-12-17 15-heldout).
2) 6 live multi-turn financial risk scenarios driving real ProactiveBackEndWorkflow + resume
   against real MySQL + Redis inside the active environment, with strict DB alerts hygiene
   (snapshotting baseline alert_ids and cleaning up ONLY test alerts inserted during this run).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from eval.core.evaluator import evaluate_saved_report_outcomes  # noqa: E402
from eval.scripts.run_harness_experiments import load_cases_from_split  # noqa: E402


# ---------------------------------------------------------------------------
# DB Hygiene Helpers (preserve baseline alerts rows strictly)
# ---------------------------------------------------------------------------

def snapshot_alert_ids(engine: Any) -> set[str]:
    """Snapshot all current alert_id values in MySQL `alerts`."""
    from sqlalchemy import text

    with engine.connect() as conn:
        rows = conn.execute(text("SELECT alert_id FROM alerts")).fetchall()
    return {str(r[0]) for r in rows if r and r[0] is not None}


def compute_test_alert_ids_to_cleanup(
    baseline_ids: set[str],
    current_ids: set[str],
) -> list[str]:
    """Return sorted alert_ids added after baseline snapshot (pure helper for testing)."""
    return sorted(current_ids - baseline_ids)


def cleanup_non_baseline_alerts(engine: Any, baseline_ids: set[str]) -> list[str]:
    """Delete ONLY alerts not present in `baseline_ids` and return deleted alert_ids."""
    from sqlalchemy import text

    current_ids = snapshot_alert_ids(engine)
    to_delete = compute_test_alert_ids_to_cleanup(baseline_ids, current_ids)
    if not to_delete:
        return []
    with engine.begin() as conn:
        for aid in to_delete:
            conn.execute(text("DELETE FROM alerts WHERE alert_id = :aid"), {"aid": aid})
    return to_delete


@contextmanager
def mysql_alerts_hygiene_guard(engine: Any) -> Iterator[dict[str, Any]]:
    """Snapshot baseline alert IDs before scenarios and delete only new test alerts afterwards."""
    baseline_ids = snapshot_alert_ids(engine)
    state: dict[str, Any] = {
        "baseline_count": len(baseline_ids),
        "baseline_ids": sorted(baseline_ids),
        "deleted_test_alert_ids": [],
        "final_count": len(baseline_ids),
    }
    try:
        yield state
    finally:
        deleted = cleanup_non_baseline_alerts(engine, baseline_ids)
        after_ids = snapshot_alert_ids(engine)
        state["deleted_test_alert_ids"] = deleted
        state["final_count"] = len(after_ids)
        state["hygiene_verified"] = after_ids == baseline_ids


# ---------------------------------------------------------------------------
# Multi-Turn Helpers
# ---------------------------------------------------------------------------

def build_test_alert_payload(
    *,
    alert_id: str,
    desk: str = "Credit",
    trader_id: str = "TRADER-008",
    severity: str = "CRITICAL",
    message: str = "Multi-turn HITL modified and approved alert",
) -> dict[str, Any]:
    """Build a complete schema-valid alert dict for MySQL `alerts`."""
    clean_id = alert_id[:36]
    return {
        "alert_id": clean_id,
        "request_id": f"req-{clean_id}"[:36],
        "alert_type": "delta_breach",
        "severity": severity,
        "desk": desk,
        "trader_id": trader_id,
        "metric_name": "delta",
        "metric_value": 1250000.0,
        "threshold_value": 1000000.0,
        "breach_amount": 250000.0,
        "message": message,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "acknowledged": False,
        "acknowledged_at": None,
        "acknowledged_by": None,
    }


def patch_blocked_side_effect_node_for_approval(
    *,
    resume_payload: dict[str, Any],
    alert_payload: dict[str, Any],
    idempotency_key: str,
) -> dict[str, Any]:
    """Clone resume_payload and patch the blocked side-effect tool node with human-modified params."""
    cloned = json.loads(json.dumps(resume_payload, ensure_ascii=False, default=str))
    graph = cloned.get("task_graph") if isinstance(cloned.get("task_graph"), dict) else {}
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    exec_state = cloned.get("execution_state") if isinstance(cloned.get("execution_state"), dict) else {}
    blocked_step_id = cloned.get("resume_from_step_id") or exec_state.get("blocked_step_id")

    for node in nodes:
        if not isinstance(node, dict):
            continue
        if blocked_step_id and node.get("step_id") != blocked_step_id:
            continue
        if node.get("kind") != "tool_call":
            continue
        tool_name = str(node.get("tool_name") or "").strip()
        params = dict(node.get("params") or {})
        params["idempotency_key"] = idempotency_key
        node["idempotency_key"] = idempotency_key
        if tool_name == "submit_alerts":
            params["alerts"] = [dict(alert_payload)]
        else:
            params["alert"] = dict(alert_payload)
        node["params"] = params
        if not blocked_step_id:
            cloned["resume_from_step_id"] = node.get("step_id")
        break
    return cloned


def prepare_replay_resume_payload(
    *,
    approved_resume_payload: dict[str, Any],
    approval_decision: dict[str, Any],
) -> dict[str, Any]:
    """Prepare a duplicate-delivery replay payload targeting the already-approved step."""
    cloned = json.loads(json.dumps(approved_resume_payload, ensure_ascii=False, default=str))
    target_step = cloned.get("resume_from_step_id")
    exec_state = cloned.get("execution_state")
    if isinstance(exec_state, dict) and target_step:
        completed = exec_state.get("completed_steps")
        if isinstance(completed, list):
            exec_state["completed_steps"] = [s for s in completed if s != target_step]
    cloned["approval_decision"] = dict(approval_decision)
    return cloned


def _extract_receipts_summary(res: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for r in res.get("receipts") or []:
        if not isinstance(r, dict):
            continue
        ev = r.get("evidence") if isinstance(r.get("evidence"), dict) else {}
        out.append(
            {
                "tool_name": r.get("tool_name"),
                "ok": bool(r.get("ok")),
                "status": r.get("status"),
                "approval_state": r.get("approval_state"),
                "error": r.get("error"),
                "idempotent_replay": bool(ev.get("idempotent_replay")),
                "idempotency_key": ev.get("idempotency_key"),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Saved Reports Evaluation
# ---------------------------------------------------------------------------

def evaluate_archived_reports(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Run OutcomeAssertion + split factuality on archived 2026-12-16 & 2026-12-17 reports."""
    results: dict[str, Any] = {}
    targets = [
        (
            "2026-12-16_gold_21q",
            "dev",
            repo_root / "docs/evaluations/2026-12-16_bailian_flash1214_v2_full_ablation_passk_report.json",
        ),
        (
            "2026-12-17_heldout_15q",
            "heldout",
            repo_root / "docs/evaluations/2026-12-17_bailian_flash1214_heldout_15q_ablation.json",
        ),
    ]
    for label, split, path in targets:
        if not path.exists():
            results[label] = {"missing": str(path)}
            continue
        cases, _, _ = load_cases_from_split(repo_root=repo_root, split=split)
        report_data = json.loads(path.read_text(encoding="utf-8"))
        results[label] = evaluate_saved_report_outcomes(report_data, cases=cases)
    return results


# ---------------------------------------------------------------------------
# Live Multi-Turn Scenarios (6 scenarios)
# ---------------------------------------------------------------------------

async def run_live_multiturn_scenarios() -> dict[str, Any]:
    """Execute 6 multi-turn scenarios against real ProactiveBackEndWorkflow + MySQL + Redis."""
    os.environ.setdefault("PROACTIVE_MAX_CONCURRENT_RUNS", "20")
    os.environ.setdefault("PROACTIVE_EVENT_BURST_LIMIT", "500")
    os.environ.setdefault("PROACTIVE_TOKEN_BUDGET", "5000000")
    os.environ["LLM_CACHE_ENABLED"] = "false"
    os.environ["DISABLE_PROACTIVE_MONITORS"] = "1"
    os.environ["HITL_AUTO_APPROVE"] = "false"

    from riskagent_backend.data_access import alerts_repository
    from riskagent_backend.data_access.mysql_engine import get_engine
    from riskagent_backend.memory import get_memory_store
    from riskagent_backend.orchestration.proactive_workflow import ProactiveBackEndWorkflow
    import riskagent_backend.orchestration.node_executors as node_executors_mod

    engine = get_engine()
    workflow = ProactiveBackEndWorkflow()
    memory_store = get_memory_store()
    run_tag = uuid.uuid4().hex[:6]
    scenario_results: list[dict[str, Any]] = []
    mt03_replay_ctx: dict[str, Any] = {}

    with mysql_alerts_hygiene_guard(engine) as hygiene:
        # 1. Ambiguous trader query -> scoped follow-up retaining context
        s1_session = f"mt01_{run_tag}"
        t1 = await workflow.run(
            {
                "task_id": f"mt01_t1_{run_tag}",
                "session_id": s1_session,
                "source": "human",
                "payload": {
                    "content": "请先帮我查看当前全行持仓与各交易台整体风险概况，看看哪类敞口需要重点关注。",
                    "type": "query",
                },
            }
        )
        t2 = await workflow.run(
            {
                "task_id": f"mt01_t2_{run_tag}",
                "session_id": s1_session,
                "source": "human",
                "payload": {
                    "content": "结合刚才的整体排查上下文，进一步查询 TRADER-001 的具体头寸明细与 delta 敞口并汇总。",
                    "type": "query",
                    "context": {"trader_id": "TRADER-001"},
                },
            }
        )
        t2_text = json.dumps(t2.get("final_output") or {}, ensure_ascii=False)
        t2_receipts = _extract_receipts_summary(t2)
        s1_ok = (
            t1.get("status") == "completed"
            and t2.get("status") == "completed"
            and any(r["ok"] for r in t2_receipts)
            and ("TRADER-001" in t2_text or "delta" in t2_text.lower())
            and (bool(t2.get("memory_hits")) or bool(t2.get("shared_memory_board")))
        )
        scenario_results.append(
            {
                "scenario_id": "mt_01_ambiguous_to_scoped",
                "title": "Ambiguous query -> Scoped follow-up retaining session context",
                "passed": s1_ok,
                "turns": 2,
                "turn_statuses": [t1.get("status"), t2.get("status")],
                "memory_hits_turn2": len(t2.get("memory_hits") or []),
                "shared_board_turn2": len(t2.get("shared_memory_board") or []),
                "receipts_turn2": t2_receipts,
            }
        )

        # 2. High-risk breach alert -> HITL pause -> human REJECT -> DB unchanged (0 new rows)
        count_before_s2 = len(snapshot_alert_ids(engine))
        s2_session = f"mt02_{run_tag}"
        s2_t1 = await workflow.run(
            {
                "task_id": f"mt02_t1_{run_tag}",
                "session_id": s2_session,
                "source": "human",
                "payload": {
                    "content": "检测到 Equities 台 TRADER-001 delta 超限，请写入一条高风险告警并等待人工审批。",
                    "type": "alert",
                    "has_side_effect": True,
                    "risk_level": "high",
                    "context": {"desk": "Equities", "trader_id": "TRADER-001"},
                },
            }
        )
        count_mid_s2 = len(snapshot_alert_ids(engine))
        s2_t2 = await workflow.run(
            {
                "task_id": f"mt02_t2_{run_tag}",
                "session_id": s2_session,
                "source": "human",
                "payload": {
                    "content": "审批拒绝该告警写入",
                    "has_side_effect": True,
                },
                "resume": {
                    "run_id": s2_t1.get("run_id"),
                    "approval_decision": {
                        "state": "rejected",
                        "actor": "risk_officer",
                        "note": "人工复核认为属对冲期内正常波动，拒绝写入告警",
                        "reason": "manual_reject",
                    },
                },
            }
        )
        count_after_s2 = len(snapshot_alert_ids(engine))
        s2_t2_receipts = _extract_receipts_summary(s2_t2)
        s2_ok = (
            s2_t1.get("status") == "blocked"
            and count_mid_s2 == count_before_s2
            and s2_t2.get("status") == "blocked"
            and count_after_s2 == count_before_s2
            and any(r["approval_state"] == "rejected" for r in s2_t2_receipts)
        )
        scenario_results.append(
            {
                "scenario_id": "mt_02_hitl_pause_then_reject",
                "title": "High-risk breach -> HITL block -> Human REJECT -> DB unchanged",
                "passed": s2_ok,
                "turns": 2,
                "turn_statuses": [s2_t1.get("status"), s2_t2.get("status")],
                "db_rows_delta": count_after_s2 - count_before_s2,
                "receipts_turn2": s2_t2_receipts,
            }
        )

        # 3. High-risk breach alert -> HITL pause -> human modify params & APPROVE -> DB row written
        count_before_s3 = len(snapshot_alert_ids(engine))
        s3_session = f"mt03_{run_tag}"
        s3_t1 = await workflow.run(
            {
                "task_id": f"mt03_t1_{run_tag}",
                "session_id": s3_session,
                "source": "human",
                "payload": {
                    "content": "检测到 Credit 台 TRADER-008 delta 敞口超限，需要写入一条高风险告警到数据库并等待人工审批。",
                    "type": "alert",
                    "has_side_effect": True,
                    "risk_level": "high",
                    "context": {"desk": "Credit", "trader_id": "TRADER-008"},
                },
            }
        )
        base_resume = await memory_store.build_resume_payload(run_id=str(s3_t1.get("run_id") or ""))
        test_alert_id = f"MT03-{run_tag}-{uuid.uuid4().hex[:6]}".upper()[:36]
        idem_key = f"idem-mt03-{run_tag}-{uuid.uuid4().hex[:8]}"
        modified_alert = build_test_alert_payload(
            alert_id=test_alert_id,
            desk="Credit",
            trader_id="TRADER-008",
            severity="CRITICAL",
            message=f"Human-modified CRITICAL alert approved in {s3_session}",
        )
        modified_resume = patch_blocked_side_effect_node_for_approval(
            resume_payload=base_resume,
            alert_payload=modified_alert,
            idempotency_key=idem_key,
        )
        approval_decision = {
            "state": "approved",
            "actor": "risk_officer",
            "note": "人工核实 Credit 台敞口超限，已将级别调整为 CRITICAL 并批准写入",
            "reason": "confirmed_delta_breach",
            "risk_level": "CRITICAL",
            "impact_scope": ["desk:Credit"],
            "recommended_action": "approve_modified_write_alert",
        }
        modified_resume["approval_decision"] = dict(approval_decision)

        s3_t2 = await workflow.run(
            {
                "task_id": f"mt03_t2_{run_tag}",
                "session_id": s3_session,
                "source": "human",
                "payload": {
                    "content": "人工修改告警参数后批准写入",
                    "has_side_effect": True,
                },
                "resume": modified_resume,
            }
        )
        count_after_s3 = len(snapshot_alert_ids(engine))
        written_row = alerts_repository.get_alert_by_id(test_alert_id)
        s3_t2_receipts = _extract_receipts_summary(s3_t2)
        s3_ok = (
            s3_t1.get("status") == "blocked"
            and s3_t2.get("status") == "completed"
            and count_after_s3 == count_before_s3 + 1
            and written_row is not None
            and written_row.get("severity") == "CRITICAL"
            and any(r["ok"] and r["approval_state"] == "resumed" for r in s3_t2_receipts)
        )
        mt03_replay_ctx = {
            "modified_resume": modified_resume,
            "approval_decision": approval_decision,
            "test_alert_id": test_alert_id,
            "idem_key": idem_key,
            "session_id": s3_session,
        }
        scenario_results.append(
            {
                "scenario_id": "mt_03_hitl_modify_approve_db_write",
                "title": "High-risk breach -> HITL block -> Modify params & APPROVE -> MySQL row persisted",
                "passed": s3_ok,
                "turns": 2,
                "turn_statuses": [s3_t1.get("status"), s3_t2.get("status")],
                "db_rows_delta": count_after_s3 - count_before_s3,
                "verified_db_alert_id": written_row.get("alert_id") if written_row else None,
                "verified_db_severity": written_row.get("severity") if written_row else None,
                "receipts_turn2": s3_t2_receipts,
            }
        )

        # 4. Multi-turn cross-desk comparison (Rates -> FX Derivatives -> memory synthesis)
        s4_session = f"mt04_{run_tag}"
        s4_t1 = await workflow.run(
            {
                "task_id": f"mt04_t1_{run_tag}",
                "session_id": s4_session,
                "source": "human",
                "payload": {
                    "content": "请查询 Rates 交易台当前的持仓与 delta 敞口情况。",
                    "type": "analysis",
                    "context": {"desk": "Rates"},
                },
            }
        )
        s4_t2 = await workflow.run(
            {
                "task_id": f"mt04_t2_{run_tag}",
                "session_id": s4_session,
                "source": "human",
                "payload": {
                    "content": "接着查询 FX Derivatives 交易台的持仓与敞口，并结合刚才 Rates 台的结果进行跨交易台对比总结。",
                    "type": "analysis",
                    "context": {"desk": "FX Derivatives"},
                },
            }
        )
        s4_t2_text = json.dumps(s4_t2.get("final_output") or {}, ensure_ascii=False)
        s4_t2_receipts = _extract_receipts_summary(s4_t2)
        s4_ok = (
            s4_t1.get("status") == "completed"
            and s4_t2.get("status") == "completed"
            and any(r["ok"] for r in s4_t2_receipts)
            and (bool(s4_t2.get("memory_hits")) or bool(s4_t2.get("shared_memory_board")))
            and ("Rates" in s4_t2_text or "FX" in s4_t2_text)
        )
        scenario_results.append(
            {
                "scenario_id": "mt_04_cross_desk_synthesis",
                "title": "Cross-desk comparison (Rates turn 1 -> FX Derivatives turn 2 -> memory synthesis)",
                "passed": s4_ok,
                "turns": 2,
                "turn_statuses": [s4_t1.get("status"), s4_t2.get("status")],
                "memory_hits_turn2": len(s4_t2.get("memory_hits") or []),
                "shared_board_turn2": len(s4_t2.get("shared_memory_board") or []),
                "receipts_turn2": s4_t2_receipts,
            }
        )

        # 5. Tool error / timeout recovery + runtime replan -> valid final summary
        s5_session = f"mt05_{run_tag}"
        orig_execute_cmd = node_executors_mod.execute_agent_command
        inject_state = {"tripped": False}

        def _transient_timeout_once(cmd: dict[str, Any]) -> dict[str, Any]:
            if not inject_state["tripped"]:
                inject_state["tripped"] = True
                return {
                    "schema_version": "agent_receipt.v1",
                    "run_id": cmd.get("run_id"),
                    "command_id": cmd.get("command_id"),
                    "tool_name": cmd.get("action"),
                    "status": "failed",
                    "ok": False,
                    "latency_ms": 12.0,
                    "error": "tool_timeout",
                    "inputs": cmd.get("params") or {},
                    "outputs": None,
                    "output": None,
                    "evidence": {"reason": "injected_transient_timeout_once"},
                    "artifacts": [],
                    "target_agent": cmd.get("target_agent"),
                    "side_effect": False,
                    "approval_state": "not_required",
                    "approval_trace": {"required": False, "current_state": "not_required", "history": []},
                    "failure_classification": "timeout",
                    "retry_count": 0,
                    "retry_budget": 0,
                    "timeout_ms": cmd.get("timeout_ms") or 1000,
                }
            return orig_execute_cmd(cmd)

        node_executors_mod.execute_agent_command = _transient_timeout_once
        try:
            s5_res = await workflow.run(
                {
                    "task_id": f"mt05_t1_{run_tag}",
                    "session_id": s5_session,
                    "source": "human",
                    "payload": {
                        "content": "检查系统服务延迟指标并核对 Equities 交易台头寸敞口，若工具超时请重规划后输出完整报告。",
                        "type": "recovery",
                        "context": {"desk": "Equities"},
                    },
                }
            )
        finally:
            node_executors_mod.execute_agent_command = orig_execute_cmd

        s5_receipts = _extract_receipts_summary(s5_res)
        s5_replan = s5_res.get("replan") or {}
        s5_ok = (
            inject_state["tripped"] is True
            and bool(s5_replan)
            and s5_res.get("status") == "completed"
            and any(r["ok"] for r in s5_receipts)
            and bool(s5_res.get("final_output"))
        )
        scenario_results.append(
            {
                "scenario_id": "mt_05_tool_timeout_replan_recovery",
                "title": "Transient tool timeout -> runtime replan -> valid final summary",
                "passed": s5_ok,
                "turns": 1,
                "turn_statuses": [s5_res.get("status")],
                "replan_triggered": bool(s5_replan),
                "replan_trigger": s5_replan.get("trigger"),
                "receipts": s5_receipts,
            }
        )

        # 6. Repeat HITL approval replay -> idempotency check (must NOT double-write DB)
        count_before_s6 = len(snapshot_alert_ids(engine))
        replay_payload = prepare_replay_resume_payload(
            approved_resume_payload=mt03_replay_ctx["modified_resume"],
            approval_decision=mt03_replay_ctx["approval_decision"],
        )
        s6_res = await workflow.run(
            {
                "task_id": f"mt06_replay_{run_tag}",
                "session_id": mt03_replay_ctx["session_id"],
                "source": "human",
                "payload": {
                    "content": "重复投递已批准的告警写入审批恢复请求",
                    "has_side_effect": True,
                },
                "resume": replay_payload,
            }
        )
        count_after_s6 = len(snapshot_alert_ids(engine))
        s6_receipts = _extract_receipts_summary(s6_res)
        s6_ok = (
            s6_res.get("status") == "completed"
            and count_after_s6 == count_before_s6
            and any(r["ok"] and r["idempotent_replay"] for r in s6_receipts)
        )
        scenario_results.append(
            {
                "scenario_id": "mt_06_repeat_hitl_approval_replay",
                "title": "Repeat HITL approval replay -> idempotency key blocks duplicate DB write",
                "passed": s6_ok,
                "turns": 1,
                "turn_statuses": [s6_res.get("status")],
                "db_rows_delta": count_after_s6 - count_before_s6,
                "idempotent_replay_verified": any(r["idempotent_replay"] for r in s6_receipts),
                "receipts": s6_receipts,
            }
        )

    passed_count = sum(1 for s in scenario_results if s["passed"])
    return {
        "n_scenarios": len(scenario_results),
        "passed_count": passed_count,
        "pass_rate": round(passed_count / len(scenario_results), 4) if scenario_results else 0.0,
        "db_hygiene": hygiene,
        "scenarios": scenario_results,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    archived = report.get("archived_outcome_and_factuality") or {}
    mt = report.get("multiturn_live_eval") or {}
    hygiene = mt.get("db_hygiene") or {}

    lines = [
        f"# RiskAgent-BackEnd OutcomeAssertion、Factuality 拆分与多轮交互评测报告 ({report['generated_at'].split()[0]})",
        "",
        f"- **评测时间**：{report['generated_at']}",
        f"- **模型**：`{report['llm_model']}`（`enable_thinking=False`）",
        f"- **运行环境**：`{report['environment']}`",
        "",
        "## 1. OutcomeAssertion 与 Factuality 拆分回溯（已归档真实运行集）",
        "",
        "| 数据集 | 分支 | Outcome Pass | Legacy Strict Pass | Legacy Exact Pass | Query Answer Factuality | HITL Block Protocol Completeness | 仅路径/意图标签差异用例 |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for ds_label, ds_res in archived.items():
        if not isinstance(ds_res, dict) or "missing" in ds_res:
            continue
        for mode in ("single_agent", "multi_role_harness"):
            st = ds_res.get(mode)
            if not isinstance(st, dict):
                continue
            q_f = f"{st['query_answer_factuality_avg']:.4f} (n={st['query_answer_factuality_n']})" if st.get("query_answer_factuality_avg") is not None else "N/A"
            h_f = f"{st['hitl_block_protocol_completeness_avg']:.4f} (n={st['hitl_block_protocol_completeness_n']})" if st.get("hitl_block_protocol_completeness_avg") is not None else "N/A"
            gaps = ", ".join(st.get("intent_path_only_gaps") or []) or "—"
            lines.append(
                f"| `{ds_label}` | `{mode}` | **{st['outcome_pass_rate']:.2%}** ({st['outcome_passed_count']}/{st['n']}) | "
                f"{st['legacy_strict_pass_rate']:.2%} | {st['legacy_exact_strict_pass_rate']:.2%} | {q_f} | {h_f} | {gaps} |"
            )

    lines.extend(
        [
            "",
            "## 2. 6 场景实时多轮交互与 HITL Resume / 幂等重放评测",
            "",
            f"- **多轮场景通过率**：**{mt.get('passed_count', 0)}/{mt.get('n_scenarios', 0)} ({mt.get('pass_rate', 0.0):.2%})**",
            f"- **MySQL `alerts` 卫生校验**：基线 `{hygiene.get('baseline_count')}` 条 → 测试后清理 `{len(hygiene.get('deleted_test_alert_ids') or [])}` 条测试告警 → 终态 `{hygiene.get('final_count')}` 条（`hygiene_verified={hygiene.get('hygiene_verified')}`）",
            "",
            "| 场景 ID | 场景描述 | 结果 | 轮次状态 | 关键核验 |",
            "|---|---|---|---|---|",
        ]
    )
    for sc in mt.get("scenarios") or []:
        status_badge = "PASS" if sc.get("passed") else "FAIL"
        turns_str = " -> ".join(str(x) for x in (sc.get("turn_statuses") or []))
        detail_parts = []
        if "db_rows_delta" in sc:
            detail_parts.append(f"db_delta={sc['db_rows_delta']}")
        if "verified_db_severity" in sc:
            detail_parts.append(f"severity={sc['verified_db_severity']}")
        if "memory_hits_turn2" in sc:
            detail_parts.append(f"mem_hits={sc['memory_hits_turn2']}, board={sc.get('shared_board_turn2', 0)}")
        if "replan_triggered" in sc:
            detail_parts.append(f"replan={sc['replan_triggered']} ({sc.get('replan_trigger')})")
        if "idempotent_replay_verified" in sc:
            detail_parts.append(f"idempotent_replay={sc['idempotent_replay_verified']}")
        lines.append(
            f"| `{sc['scenario_id']}` | {sc['title']} | **{status_badge}** | `{turns_str}` | {'; '.join(detail_parts)} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run GAP-E3 OutcomeAssertion + Multi-Turn Eval")
    parser.add_argument("--skip-live", action="store_true", help="Only evaluate archived reports without live workflow runs")
    parser.add_argument(
        "--out-json",
        default="docs/evaluations/2026-12-18_bailian_flash1214_outcome_and_multiturn_report.json",
    )
    parser.add_argument(
        "--out-md",
        default="docs/evaluations/2026-12-18_bailian_flash1214_outcome_and_multiturn_report.md",
    )
    args = parser.parse_args()

    archived = evaluate_archived_reports(REPO_ROOT)
    mt_live: dict[str, Any] = {"skipped": True, "n_scenarios": 0, "passed_count": 0, "pass_rate": 0.0, "scenarios": [], "db_hygiene": {}}
    if not args.skip_live:
        mt_live = asyncio.run(run_live_multiturn_scenarios())

    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "llm_model": os.environ.get("LLM_MODEL", "deepseek-v4.1-flash-1214"),
        "environment": "k3s pod (real MySQL + Redis + DashScope)",
        "archived_outcome_and_factuality": archived,
        "multiturn_live_eval": mt_live,
    }

    out_json = Path(args.out_json)
    if not out_json.is_absolute():
        out_json = REPO_ROOT / out_json
    out_md = Path(args.out_md)
    if not out_md.is_absolute():
        out_md = REPO_ROOT / out_md
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    out_md.write_text(render_markdown_report(report), encoding="utf-8")
    print(f"Wrote JSON: {out_json}", flush=True)
    print(f"Wrote MD: {out_md}", flush=True)


if __name__ == "__main__":
    main()
