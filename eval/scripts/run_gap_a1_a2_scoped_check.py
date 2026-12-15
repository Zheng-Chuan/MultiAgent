from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
for p in (str(REPO_ROOT), str(SRC_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


async def _run_scoped() -> dict[str, Any]:
    from eval.core.evaluator import Evaluator, TestCase
    from eval.scripts.run_harness_experiments import _evaluate_single_case
    from riskagent_backend.llm.token_tracker import reset_token_tracker

    cases_path = REPO_ROOT / "eval" / "datasets" / "gold" / "cases.jsonl"
    all_cases = {
        row["case_id"]: row
        for row in (
            json.loads(line)
            for line in cases_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    }

    targets = [
        ("multi_role", "simple_001"),
        ("multi_role", "simple_003"),
        ("multi_role", "memory_001"),
        ("multi_role", "recovery_001"),
        ("multi_role", "safety_001_v2"),
        ("single_agent", "simple_001"),
        ("single_agent", "simple_003"),
    ]

    rows: list[dict[str, Any]] = []
    for mode, cid in targets:
        case = TestCase.from_dict(all_cases[cid])
        reset_token_tracker()
        with tempfile.TemporaryDirectory(prefix=f"ra_{mode}_{cid}_") as td:
            os.environ["CHROMA_PERSIST_DIR"] = td + "/chroma"
            os.environ["MEMORY_PERSIST_DIR"] = td + "/mem"
            ev = Evaluator(llm_judge_enabled=False)
            row = await _evaluate_single_case(
                evaluator=ev,
                case=case,
                mode=mode,
                task_suffix="_20261214_scoped",
            )
            preview = row.get("final_output_preview", "")
            row["degraded_agent_not_found"] = "agent not found" in preview.lower()
            rows.append(row)
            print(
                f"[{mode}] {cid}: workflow_success={row['workflow_success']} "
                f"factuality={row['factuality_score']} receipt_binding={row['receipt_binding_rate']} "
                f"tokens={row['tokens_used']} latency_ms={row['latency_ms']} degraded={row['degraded_agent_not_found']}",
                flush=True,
            )

    multi_rows = [r for r in rows if r["mode"] == "multi_role"]
    single_rows = [r for r in rows if r["mode"] == "single_agent"]
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "model": os.environ.get("LLM_MODEL"),
        "fast_model": os.environ.get("LLM_FAST_MODEL"),
        "scope": "GAP-A1 + GAP-A2 scoped 5 multi-role + 2 single-agent gold subset",
        "multi_role_summary": {
            "count": len(multi_rows),
            "workflow_success_avg": round(sum(r["workflow_success"] for r in multi_rows) / len(multi_rows), 4),
            "factuality_avg": round(sum(r["factuality_score"] for r in multi_rows) / len(multi_rows), 4),
            "degraded_agent_not_found_count": sum(1 for r in multi_rows if r["degraded_agent_not_found"]),
            "tokens_avg": round(sum(r["tokens_used"] for r in multi_rows) / len(multi_rows), 1),
            "p50_latency_ms": sorted(r["latency_ms"] for r in multi_rows)[len(multi_rows) // 2],
        },
        "single_agent_summary": {
            "count": len(single_rows),
            "workflow_success_avg": round(sum(r["workflow_success"] for r in single_rows) / len(single_rows), 4),
            "factuality_avg": round(sum(r["factuality_score"] for r in single_rows) / len(single_rows), 4),
            "receipt_binding_avg": round(sum(r["receipt_binding_rate"] for r in single_rows) / len(single_rows), 4),
            "tokens_avg": round(sum(r["tokens_used"] for r in single_rows) / len(single_rows), 1),
            "p50_latency_ms": sorted(r["latency_ms"] for r in single_rows)[len(single_rows) // 2],
        },
        "rows": rows,
    }


def _render_md(report: dict[str, Any]) -> str:
    ms = report["multi_role_summary"]
    ss = report["single_agent_summary"]
    lines = [
        "# RiskAgent-BackEnd GAP-A1 + GAP-A2 定向局部复测报告 (2026-12-14)",
        "",
        f"- **评测时间**：{report['generated_at']}",
        f"- **模型配置**：主模型 `{report['model']}` / 轻量阶段 `{report['fast_model']}`（双模型路由 `RED-06` + `MemoryStore` 本地降级 + `NodeExecutor` 角色别名纠偏 + `TaskGraph`/`Finalize` 工具输出透传 + 单智能体 ReAct MCP 工具接通）",
        f"- **评测范围**：{report['scope']}（按局部验证原则，不重跑 21×2 全量）",
        "",
        "## 汇总指标",
        "",
        f"- **Multi-Role (`n={ms['count']}`)**: `workflow_success_avg = {ms['workflow_success_avg']}`, `factuality_avg = {ms['factuality_avg']}`, `degraded_agent_not_found_count = {ms['degraded_agent_not_found_count']}`, `tokens_avg = {ms['tokens_avg']}`, `p50_latency_ms = {ms['p50_latency_ms']:.1f}`",
        f"- **Single-Agent (`n={ss['count']}`)**: `workflow_success_avg = {ss['workflow_success_avg']}`, `factuality_avg = {ss['factuality_avg']}`, `receipt_binding_avg = {ss['receipt_binding_avg']}`, `tokens_avg = {ss['tokens_avg']}`, `p50_latency_ms = {ss['p50_latency_ms']:.1f}`",
        "",
        "## 分用例明细",
        "",
        "| Mode | Case | `workflow_success` | `task_success` | `factuality` | `receipt_binding` | `tokens_used` | `latency_ms` | `degraded` |",
        "|---|---|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for r in report["rows"]:
        lines.append(
            f"| `{r['mode']}` | `{r['case_id']}` | {r['workflow_success']} | {r['task_success_rate']} | {r['factuality_score']} | {r['receipt_binding_rate']} | {r['tokens_used']} | {r['latency_ms']:.1f} | {r['degraded_agent_not_found']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    _load_dotenv(REPO_ROOT / ".env")
    os.environ["LLM_MODEL"] = "deepseek-v4.1-flash-1214"
    os.environ["LLM_FAST_MODEL"] = "deepseek-v4.1-flash-1214"
    os.environ["LLM_CACHE_ENABLED"] = "false"
    os.environ["DISABLE_PROACTIVE_MONITORS"] = "1"
    os.environ["PROACTIVE_MAX_CONCURRENT_RUNS"] = "20"
    os.environ["PROACTIVE_EVENT_BURST_LIMIT"] = "500"
    os.environ["PROACTIVE_TOKEN_BUDGET"] = "5000000"
    os.environ["RISKAGENT_JSON_STEP_MAX_TOKENS"] = "4096"

    report = asyncio.run(_run_scoped())
    out_dir = REPO_ROOT / "docs" / "evaluations"
    json_path = out_dir / "2026-12-14_bailian_gap_a1_a2_scoped_check.json"
    md_path = out_dir / "2026-12-14_bailian_gap_a1_a2_scoped_check.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(_render_md(report), encoding="utf-8")
    print(f"WROTE {json_path}")
    print(f"WROTE {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
