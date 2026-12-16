from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.testclient import TestClient

from riskagent_backend import server
from riskagent_backend.observability.otel_genai import (
    get_otel_genai_exporter,
    is_otel_genai_enabled,
    reset_otel_genai_exporter,
)
from riskagent_backend.orchestration.tool_executor import (
    execute_agent_command,
    new_agent_command,
    reset_idempotency_cache,
)
from riskagent_backend.orchestration.watchdog import reset_tool_call_watchdog


def _attr_map(span: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in span.get("attributes") or []:
        key = item["key"]
        val_obj = item["value"]
        if "stringValue" in val_obj:
            out[key] = val_obj["stringValue"]
        elif "intValue" in val_obj:
            out[key] = int(val_obj["intValue"])
        elif "doubleValue" in val_obj:
            out[key] = float(val_obj["doubleValue"])
        elif "boolValue" in val_obj:
            out[key] = bool(val_obj["boolValue"])
        elif "arrayValue" in val_obj:
            out[key] = [
                next(iter(x.values()))
                for x in (val_obj["arrayValue"].get("values") or [])
            ]
    return out


def test_otel_genai_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_GENAI_ENABLED", raising=False)
    monkeypatch.delenv("OTEL_GENAI_EXPORT_PATH", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    reset_otel_genai_exporter()
    assert is_otel_genai_enabled() is False

    cmd = new_agent_command(
        run_id="run-otel-off",
        command_id="cmd-otel-off",
        target_agent="risk_analyst",
        action="query_all_positions",
        params={},
        timeout_ms=2000,
        expected_output_schema="positions_list_v1",
    )
    receipt = execute_agent_command(cmd)
    assert receipt["tool_name"] == "query_all_positions"
    assert get_otel_genai_exporter().get_recent_spans(limit=20) == []


@pytest.mark.asyncio
async def test_otel_genai_llm_success_error_and_jsonl(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from riskagent_backend.llm.llm_client import LLMError, LlmClient

    reset_otel_genai_exporter()
    jsonl_path = tmp_path / "otel" / "genai_spans.jsonl"
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "deepseek-v4.1-flash-1214")
    monkeypatch.setenv("LLM_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("OTEL_GENAI_ENABLED", "true")
    monkeypatch.setenv("OTEL_GENAI_EXPORT_PATH", str(jsonl_path))

    ok_resp = MagicMock()
    ok_resp.status = 200
    ok_resp.json = AsyncMock(
        return_value={
            "model": "deepseek-v4.1-flash-1214",
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 35, "total_tokens": 155},
        }
    )
    ok_resp.__aenter__ = AsyncMock(return_value=ok_resp)
    ok_resp.__aexit__ = AsyncMock(return_value=None)

    err_resp = MagicMock()
    err_resp.status = 400
    err_resp.text = AsyncMock(return_value="bad request")
    err_resp.__aenter__ = AsyncMock(return_value=err_resp)
    err_resp.__aexit__ = AsyncMock(return_value=None)

    resps = [ok_resp, err_resp]
    mock_session = MagicMock()
    mock_session.post = lambda *a, **kw: resps.pop(0)

    client = LlmClient(http_client=mock_session, base_url="https://dashscope.aliyuncs.com/compatible-mode/v1")
    await client.chat_completions(
        messages=[{"role": "user", "content": "hello"}],
        use_cache=False,
        agent_name="risk_analyst",
        stage="evidence",
    )

    with pytest.raises(LLMError):
        await client.chat_completions(
            messages=[{"role": "user", "content": "fail"}],
            use_cache=False,
            agent_name="critic",
            stage="critic",
        )

    spans = get_otel_genai_exporter().get_recent_spans(limit=10)
    assert len(spans) == 2

    s_ok, s_err = spans[0], spans[1]
    assert len(s_ok["traceId"]) == 32
    assert len(s_ok["spanId"]) == 16
    assert s_ok["name"] == "chat deepseek-v4.1-flash-1214"
    assert s_ok["kind"] == 3
    assert s_ok["status"]["code"] == 1
    ok_attrs = _attr_map(s_ok)
    assert ok_attrs["gen_ai.operation.name"] == "chat"
    assert ok_attrs["gen_ai.system"] == "dashscope"
    assert ok_attrs["gen_ai.request.model"] == "deepseek-v4.1-flash-1214"
    assert ok_attrs["gen_ai.usage.input_tokens"] == 120
    assert ok_attrs["gen_ai.usage.output_tokens"] == 35
    assert ok_attrs["gen_ai.response.finish_reasons"] == ["stop"]
    assert ok_attrs["gen_ai.agent.name"] == "risk_analyst"
    assert ok_attrs["riskagent.stage"] == "evidence"

    assert s_err["status"]["code"] == 2
    lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2


def test_otel_genai_tool_spans_and_endpoint_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_otel_genai_exporter()
    reset_tool_call_watchdog()
    reset_idempotency_cache()
    monkeypatch.setenv("OTEL_GENAI_ENABLED", "true")

    # 1. Allowed read-only command
    cmd_ok = new_agent_command(
        run_id="run-otel-tool-1",
        command_id="cmd-otel-read-1",
        target_agent="risk_analyst",
        action="query_all_positions",
        params={},
        timeout_ms=2000,
        expected_output_schema="positions_list_v1",
    )
    execute_agent_command(cmd_ok)

    # 2. Denied RBAC command (read-only role attempting side-effect)
    cmd_denied = new_agent_command(
        run_id="run-otel-tool-1",
        command_id="cmd-otel-denied-1",
        target_agent="risk_analyst",
        action="submit_alerts",
        params={"alerts": [{"alert_id": "A1", "severity": "HIGH", "desk": "FX", "message": "test"}]},
        timeout_ms=2000,
        expected_output_schema="alert_receipt_v1",
    )
    receipt_denied = execute_agent_command(cmd_denied)
    assert receipt_denied["ok"] is False

    spans = get_otel_genai_exporter().get_recent_spans(limit=10)
    assert len(spans) >= 2
    last_two = spans[-2:]
    assert last_two[0]["name"] == "execute_tool query_all_positions"
    assert _attr_map(last_two[0])["gen_ai.tool.call.id"] == "cmd-otel-read-1"
    assert last_two[1]["name"] == "execute_tool submit_alerts"
    assert last_two[1]["status"]["code"] == 2
    assert _attr_map(last_two[1])["riskagent.error"] == "rbac_denied"

    # Auth enforcement on /api/otel/spans
    monkeypatch.delenv("RISKAGENT_ALLOW_UNAUTHENTICATED", raising=False)
    monkeypatch.setenv("RISKAGENT_API_TOKEN", "secret-otel-token")
    app = server.mcp.streamable_http_app()
    client = TestClient(app)
    unauth = client.get("/api/otel/spans")
    assert unauth.status_code == 401

    auth_resp = client.get(
        "/api/otel/spans?limit=5",
        headers={"Authorization": "Bearer secret-otel-token"},
    )
    assert auth_resp.status_code == 200
    body = auth_resp.json()
    assert body["enabled"] is True
    assert body["count"] >= 2
    otlp_spans = body["otlp"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert len(otlp_spans) == body["count"]


def test_otel_genai_otlp_http_export(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_otel_genai_exporter()
    received: list[tuple[str, str, dict[str, Any]]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            received.append((self.path, self.headers.get("Authorization", ""), json.loads(raw)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Bearer otlp-key")
        monkeypatch.setenv("OTEL_GENAI_SYNC_EXPORT", "true")

        from riskagent_backend.observability.otel_genai import record_llm_span

        record_llm_span(
            model="deepseek-v4.1-flash-1214",
            input_tokens=10,
            output_tokens=5,
            ok=True,
        )
        assert len(received) == 1
        path, auth_hdr, payload = received[0]
        assert path == "/v1/traces"
        assert auth_hdr == "Bearer otlp-key"
        assert payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] == "chat deepseek-v4.1-flash-1214"
    finally:
        srv.shutdown()
        srv.server_close()
