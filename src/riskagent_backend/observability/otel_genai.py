"""Lightweight OpenTelemetry GenAI Semantic Conventions Span Exporter (GAP-D1).

Zero-external-dependency OTLP/HTTP JSON & JSONL exporter aligned with OpenTelemetry
GenAI semantic conventions (`chat <model>` and `execute_tool <tool_name>` spans).
Disabled unless `OTEL_GENAI_ENABLED=true` or `OTEL_GENAI_EXPORT_PATH` /
`OTEL_EXPORTER_OTLP_ENDPOINT` is configured.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.request
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from riskagent_backend.observability.tracing import get_current_span_id, get_current_trace_id

_TRUTHY = {"1", "true", "yes", "on"}
_SCOPE_NAME = "riskagent_backend.otel_genai"
_SCOPE_VERSION = "1.0.0"

_EXPORTER_LOCK = threading.Lock()
_EXPORTER_INSTANCE: Optional["OtelGenAiExporter"] = None


def is_otel_genai_enabled() -> bool:
    """Return True if GenAI OTel span export is enabled by env configuration."""
    flag = os.getenv("OTEL_GENAI_ENABLED", "").strip().lower()
    if flag in _TRUTHY:
        return True
    if os.getenv("OTEL_GENAI_EXPORT_PATH", "").strip():
        return True
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return True
    return False


def _is_hex(value: str, expected_len: int) -> bool:
    if len(value) != expected_len:
        return False
    try:
        int(value, 16)
        return True
    except ValueError:
        return False


def _normalize_trace_id(raw: Optional[str]) -> str:
    candidate = str(raw or "").strip().replace("-", "").lower()
    if _is_hex(candidate, 32) and candidate != "0" * 32:
        return candidate
    if candidate:
        return hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:32]
    return uuid.uuid4().hex


def _normalize_span_id(raw: Optional[str]) -> str:
    candidate = str(raw or "").strip().replace("-", "").lower()
    if len(candidate) >= 16:
        head = candidate[:16]
        if _is_hex(head, 16) and head != "0" * 16:
            return head
    if candidate:
        return hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:16]
    return uuid.uuid4().hex[:16]


def _encode_any_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_encode_any_value(item) for item in value]}}
    return {"stringValue": str(value)}


def _encode_attributes(attrs: Mapping[str, Any]) -> list[dict[str, Any]]:
    encoded: list[dict[str, Any]] = []
    for k, v in attrs.items():
        if v is None:
            continue
        if isinstance(v, str) and not v:
            continue
        encoded.append({"key": str(k), "value": _encode_any_value(v)})
    return encoded


def _parse_otlp_headers(raw_headers: str) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    for part in str(raw_headers or "").split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k_clean = k.strip()
        v_clean = v.strip()
        if k_clean and v_clean:
            headers[k_clean] = v_clean
    return headers


def to_otlp_payload(
    spans: Sequence[Mapping[str, Any]],
    *,
    service_name: Optional[str] = None,
) -> dict[str, Any]:
    """Wrap OTel span dicts into an OTLP/HTTP JSON ExportTraceServiceRequest payload."""
    svc = (service_name or os.getenv("OTEL_SERVICE_NAME", "") or "riskagent-backend").strip()
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": _encode_attributes(
                        {
                            "service.name": svc,
                            "service.namespace": "riskagent",
                        }
                    )
                },
                "scopeSpans": [
                    {
                        "scope": {"name": _SCOPE_NAME, "version": _SCOPE_VERSION},
                        "spans": [dict(s) for s in spans],
                    }
                ],
            }
        ]
    }


def _detect_gen_ai_system(model: str, base_url: str = "") -> str:
    lowered_model = str(model or "").lower()
    lowered_url = str(base_url or "").lower()
    if "dashscope" in lowered_url:
        return "dashscope"
    if "deepseek" in lowered_model or "deepseek" in lowered_url:
        return "deepseek"
    return "openai"


class OtelGenAiExporter:
    """Thread-safe bounded in-memory, JSONL, and OTLP/HTTP GenAI span exporter."""

    def __init__(self, *, max_spans: int = 500, sync_otlp: Optional[bool] = None) -> None:
        self._spans: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_spans)))
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._sync_otlp = sync_otlp

    def record_span(self, span: dict[str, Any]) -> None:
        with self._lock:
            self._spans.append(span)

        export_path = os.getenv("OTEL_GENAI_EXPORT_PATH", "").strip()
        if export_path:
            try:
                p = Path(export_path)
                with self._file_lock:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    with p.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(span, ensure_ascii=False) + "\n")
            except Exception:
                pass

        otlp_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        if otlp_endpoint:
            payload = to_otlp_payload([span])
            raw_headers = os.getenv("OTEL_EXPORTER_OTLP_HEADERS", "")
            sync_flag = (
                self._sync_otlp
                if self._sync_otlp is not None
                else (os.getenv("OTEL_GENAI_SYNC_EXPORT", "").strip().lower() in _TRUTHY)
            )
            if sync_flag:
                self._post_otlp(otlp_endpoint, raw_headers, payload)
            else:
                t = threading.Thread(
                    target=self._post_otlp,
                    args=(otlp_endpoint, raw_headers, payload),
                    daemon=True,
                )
                t.start()

    @staticmethod
    def _post_otlp(endpoint: str, raw_headers: str, payload: dict[str, Any]) -> None:
        url = endpoint.rstrip("/")
        if not url.endswith("/v1/traces"):
            url = f"{url}/v1/traces"
        headers = _parse_otlp_headers(raw_headers)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=2.0):
                pass
        except Exception:
            pass

    def get_recent_spans(self, limit: int = 50) -> list[dict[str, Any]]:
        n = max(1, min(500, int(limit)))
        with self._lock:
            items = list(self._spans)
        return items[-n:]

    def clear(self) -> None:
        with self._lock:
            self._spans.clear()


def get_otel_genai_exporter() -> OtelGenAiExporter:
    """Return process-wide OtelGenAiExporter singleton."""
    global _EXPORTER_INSTANCE
    with _EXPORTER_LOCK:
        if _EXPORTER_INSTANCE is None:
            _EXPORTER_INSTANCE = OtelGenAiExporter()
        return _EXPORTER_INSTANCE


def reset_otel_genai_exporter() -> None:
    """Reset the singleton exporter (primarily for unit tests)."""
    global _EXPORTER_INSTANCE
    with _EXPORTER_LOCK:
        _EXPORTER_INSTANCE = None


def record_llm_span(
    *,
    model: str,
    response_model: Optional[str] = None,
    base_url: str = "",
    temperature: float = 0.0,
    max_tokens: Optional[int] = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    finish_reasons: Optional[Sequence[str]] = None,
    agent_name: str = "",
    stage: str = "",
    cached: bool = False,
    start_time_ns: Optional[int] = None,
    end_time_ns: Optional[int] = None,
    ok: bool = True,
    error_message: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Emit an OTel GenAI `chat <model>` client span when enabled."""
    if not is_otel_genai_enabled():
        return None
    end_ns = int(end_time_ns if end_time_ns is not None else time.time_ns())
    start_ns = int(start_time_ns if start_time_ns is not None else end_ns)
    if end_ns < start_ns:
        end_ns = start_ns

    trace_id = _normalize_trace_id(get_current_trace_id())
    parent_raw = get_current_span_id()
    attrs: dict[str, Any] = {
        "gen_ai.operation.name": "chat",
        "gen_ai.system": _detect_gen_ai_system(model, base_url),
        "gen_ai.request.model": str(model),
        "gen_ai.response.model": str(response_model or model),
        "gen_ai.request.temperature": float(temperature),
        "gen_ai.usage.input_tokens": int(input_tokens),
        "gen_ai.usage.output_tokens": int(output_tokens),
        "riskagent.cached": bool(cached),
    }
    if max_tokens is not None:
        attrs["gen_ai.request.max_tokens"] = int(max_tokens)
    if finish_reasons:
        attrs["gen_ai.response.finish_reasons"] = [str(r) for r in finish_reasons if str(r)]
    if agent_name:
        attrs["gen_ai.agent.name"] = str(agent_name)
    if stage:
        attrs["riskagent.stage"] = str(stage)
    if error_message:
        attrs["error.type"] = str(error_message)[:200]

    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": uuid.uuid4().hex[:16],
        "name": f"chat {model}",
        "kind": 3,  # SPAN_KIND_CLIENT
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": _encode_attributes(attrs),
        "status": {"code": 1} if ok else {"code": 2, "message": str(error_message or "llm_error")},
    }
    if parent_raw:
        span["parentSpanId"] = _normalize_span_id(parent_raw)

    get_otel_genai_exporter().record_span(span)
    return span


def record_tool_span(
    *,
    tool_name: str,
    command_id: str = "",
    run_id: str = "",
    target_agent: str = "",
    capability: str = "read_only",
    side_effect: bool = False,
    approval_state: str = "not_required",
    status: str = "completed",
    ok: bool = True,
    error: Optional[str] = None,
    idempotent_replay: bool = False,
    latency_ms: float = 0.0,
    end_time_ns: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Emit an OTel GenAI `execute_tool <tool_name>` internal span when enabled."""
    if not is_otel_genai_enabled():
        return None
    end_ns = int(end_time_ns if end_time_ns is not None else time.time_ns())
    dur_ns = max(0, int(float(latency_ms or 0.0) * 1_000_000))
    start_ns = max(0, end_ns - dur_ns)

    trace_src = get_current_trace_id() or run_id
    trace_id = _normalize_trace_id(trace_src)
    parent_raw = get_current_span_id()

    attrs: dict[str, Any] = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": str(tool_name),
        "riskagent.capability": str(capability),
        "riskagent.side_effect": bool(side_effect),
        "riskagent.approval_state": str(approval_state),
        "riskagent.status": str(status),
        "riskagent.idempotent_replay": bool(idempotent_replay),
    }
    if command_id:
        attrs["gen_ai.tool.call.id"] = str(command_id)
    if target_agent:
        attrs["gen_ai.agent.name"] = str(target_agent)
    if run_id:
        attrs["riskagent.run_id"] = str(run_id)
    if error:
        attrs["riskagent.error"] = str(error)

    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": uuid.uuid4().hex[:16],
        "name": f"execute_tool {tool_name}",
        "kind": 1,  # SPAN_KIND_INTERNAL
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": _encode_attributes(attrs),
        "status": {"code": 1} if ok else {"code": 2, "message": str(error or status or "tool_failed")},
    }
    if parent_raw:
        span["parentSpanId"] = _normalize_span_id(parent_raw)

    get_otel_genai_exporter().record_span(span)
    return span
