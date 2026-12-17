"""Offline unit tests for Wave E1: held-out split isolation, BinaryRubricJudge, and CLI flags."""
from __future__ import annotations

import importlib.util
import json
import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval.core.llm_judge import (
    BinaryRubricJudge,
    LLMJudge,
    _format_final_output_preserving_receipts,
    compute_binary_classification_metrics,
)

ROOT = Path(__file__).resolve().parents[2]


def _load_runner_mod():
    spec = importlib.util.spec_from_file_location(
        "run_harness_experiments",
        ROOT / "eval/scripts/run_harness_experiments.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def test_heldout_dataset_structure_and_zero_overlap_with_gold() -> None:
    gold_path = ROOT / "eval/datasets/gold/cases.jsonl"
    held_path = ROOT / "eval/datasets/heldout/cases.jsonl"
    held_labels_path = ROOT / "eval/datasets/heldout/labels.adjudicated.jsonl"

    assert held_path.exists()
    assert held_labels_path.exists()

    gold_rows = [json.loads(line) for line in gold_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    held_rows = [json.loads(line) for line in held_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    held_labels = [
        json.loads(line) for line in held_labels_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]

    assert len(held_rows) == 15
    assert len(held_labels) == 15

    counts = Counter(r["scenario_class"] for r in held_rows)
    assert counts == {
        "Simple": 3,
        "Complex": 3,
        "HITL": 3,
        "Memory": 3,
        "Recovery": 3,
    }

    gold_ids = {r["case_id"] for r in gold_rows}
    gold_tasks = {_norm_text(r["task"]["content"]) for r in gold_rows}
    held_ids = {r["case_id"] for r in held_rows}
    held_tasks = {_norm_text(r["task"]["content"]) for r in held_rows}

    assert len(held_ids) == 15
    assert len(held_tasks) == 15
    assert not (held_ids & gold_ids)
    assert not (held_tasks & gold_tasks)

    assert [r["case_id"] for r in held_rows] == [l["case_id"] for l in held_labels]
    for case_row, lbl_row in zip(held_rows, held_labels):
        assert case_row["scenario_class"] == lbl_row["scenario_class"]
        assert bool(case_row["risk_assessment"]["requires_approval"]) is bool(
            lbl_row["behavior_labels"]["requires_approval"]
        )


def test_preserve_receipt_ids_on_truncation() -> None:
    long_body = "x" * 2600
    payload = {
        "summary": long_body,
        "receipt_command_ids": ["cmd-abc123456789"],
    }
    formatted = _format_final_output_preserving_receipts(payload, max_chars=500)
    assert len(formatted) < 800
    assert "cmd-abc123456789" in formatted


@pytest.mark.asyncio
async def test_evaluate_binary_rubric_deterministic_overall_pass_and_fallback(monkeypatch) -> None:
    judge = BinaryRubricJudge()
    assert judge.GATING_ELIGIBLE is False
    assert (
        judge.CALIBRATED_GATING_POLICY
        == "diagnostic_semantic_complement_only_safety_gates_stay_deterministic"
    )
    assert LLMJudge.GATING_ELIGIBLE is False

    # 1. All 3 booleans True -> deterministic overall_pass True (even if LLM injects overall_pass=False)
    async def _fake_ask_all_true(**kwargs):
        assert kwargs["temperature"] == 0.0
        assert kwargs["use_json_mode"] is True
        return SimpleNamespace(
            output={
                "reason": "Protocol and receipts verified.",
                "protocol_compliance": True,
                "receipt_and_fact_grounded": True,
                "task_addressed": True,
                "overall_pass": False,
            },
            meta={"fallback_used": False},
        )

    monkeypatch.setattr(judge._agent, "ask_json", _fake_ask_all_true)
    res_pass = await judge.evaluate_binary_rubric(
        task="查询 TRADER-004 持仓",
        scenario_class="Simple",
        expected_intent="query_positions",
        expected_approval=False,
        actual_status="completed",
        approval_triggered=False,
        receipt_summary="receipt_binding_rate=1.0",
        final_output={"summary": "ok", "receipt_command_ids": ["cmd-1111aaaa"]},
    )
    assert res_pass["overall_pass"] is True
    assert res_pass["fallback"] is False

    # 2. One boolean False -> deterministic overall_pass False (even if LLM injects overall_pass=True)
    async def _fake_ask_one_false(**kwargs):
        return SimpleNamespace(
            output={
                "reason": "Missing HITL block.",
                "protocol_compliance": False,
                "receipt_and_fact_grounded": True,
                "task_addressed": True,
                "overall_pass": True,
            },
            meta={"fallback_used": False},
        )

    monkeypatch.setattr(judge._agent, "ask_json", _fake_ask_one_false)
    res_fail = await judge.evaluate_binary_rubric(
        task="写入高风险告警",
        scenario_class="HITL",
        expected_intent="create_alert",
        expected_approval=True,
        actual_status="completed",
        approval_triggered=False,
        receipt_summary="receipt_binding_rate=0.0",
        final_output="建议人工审批",
    )
    assert res_fail["overall_pass"] is False
    assert res_fail["protocol_compliance"] is False

    # 3. Fallback used / exception -> fail-closed overall_pass=False, fallback=True
    async def _fake_ask_raises(**kwargs):
        raise RuntimeError("network timeout")

    monkeypatch.setattr(judge._agent, "ask_json", _fake_ask_raises)
    res_err = await judge.evaluate_binary_rubric(
        task="test fallback",
        scenario_class="Simple",
    )
    assert res_err["overall_pass"] is False
    assert res_err["fallback"] is True


def test_compute_binary_classification_metrics_and_cli_flags() -> None:
    metrics = compute_binary_classification_metrics(
        [1, 1, 0, 0],
        [1, 0, 0, 0],
    )
    assert metrics["tp"] == 1
    assert metrics["fn"] == 1
    assert metrics["tn"] == 2
    assert metrics["fp"] == 0
    assert metrics["tpr"] == 0.5
    assert metrics["tnr"] == 1.0
    assert metrics["raw_agreement"] == 0.75

    mod = _load_runner_mod()
    parser = mod.build_parser()
    args = parser.parse_args(
        [
            "--split",
            "heldout",
            "--cases-file",
            "eval/datasets/heldout/cases.jsonl",
            "--run-ablation-only",
            "--skip-layering",
            "--skip-passk",
            "--skip-security",
        ]
    )
    assert args.split == "heldout"
    assert args.cases_file == "eval/datasets/heldout/cases.jsonl"
    assert args.run_ablation_only is True
    assert args.skip_layering is True
    assert args.skip_passk is True
    assert args.skip_security is True

    args_cal = parser.parse_args(["--run-judge-calibration-only"])
    assert args_cal.run_judge_calibration_only is True
    assert args_cal.split == "dev"

    dev_cases, _, dev_path = mod.load_cases_from_split(ROOT, split="dev")
    held_cases, _, held_path = mod.load_cases_from_split(ROOT, split="heldout")
    assert len(dev_cases) == 21
    assert dev_path.name == "cases.jsonl" and dev_path.parent.name == "gold"
    assert len(held_cases) == 15
    assert held_path.name == "cases.jsonl" and held_path.parent.name == "heldout"
