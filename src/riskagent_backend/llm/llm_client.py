"""LLM 客户端.

说明:
- 统一封装 Chat Completions 调用,当前项目默认对接 DeepSeek 官方 API
- 仅负责 HTTP 调用与错误封装, 不包含业务逻辑
- 支持固定 IP 解析(绕过 DNS 故障节点)
- embedding 使用独立端点 (DeepSeek 官方无 embeddings 端点, 见 config.get_llm_embedding_base_url)
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from dataclasses import dataclass
from typing import Any, Optional

import aiohttp

from riskagent_backend import config
from riskagent_backend.llm.cache import get_llm_cache

logger = logging.getLogger(__name__)


@dataclass
class LLMError(RuntimeError):
    """LLM 调用异常."""

    code: str
    message: str
    status_code: Optional[int] = None
    cause: Optional[BaseException] = None

    def __str__(self) -> str:
        sc = f" status={self.status_code}" if self.status_code is not None else ""
        return f"{self.code}{sc}: {self.message}"


def _build_headers(host_header: Optional[str] = None, api_key: Optional[str] = None) -> dict[str, str]:
    if api_key is None:
        api_key = config.get_llm_api_key()
    headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if host_header:
        headers["Host"] = host_header
    http_referer = config.get_llm_http_referer()
    if http_referer:
        headers["HTTP-Referer"] = http_referer
    app_title = config.get_llm_app_title()
    if app_title:
        headers["X-Title"] = app_title
    return headers


def _normalize_message_text_fields(message: dict[str, Any]) -> dict[str, Any]:
    """兼容不同供应商的文本字段, 统一补全 reasoning_content."""
    normalized = dict(message) if isinstance(message, dict) else {}
    if not isinstance(normalized.get("content"), str):
        normalized["content"] = normalized.get("content")

    reasoning = normalized.get("reasoning")
    if not isinstance(reasoning, str) or not reasoning.strip():
        reasoning = None

    if reasoning is None:
        reasoning_details = normalized.get("reasoning_details")
        if isinstance(reasoning_details, list):
            texts: list[str] = []
            for item in reasoning_details:
                if not isinstance(item, dict):
                    continue
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    texts.append(text.strip())
            if texts:
                reasoning = "\n".join(texts)

    if reasoning:
        normalized.setdefault("reasoning_content", reasoning)
    return normalized


def _normalize_response_payload(data: dict[str, Any]) -> dict[str, Any]:
    """统一补齐响应字段, 降低上游差异对调用方的影响."""
    normalized = dict(data)
    choices = normalized.get("choices")
    if not isinstance(choices, list):
        return normalized

    normalized_choices: list[dict[str, Any] | Any] = []
    for choice in choices:
        if not isinstance(choice, dict):
            normalized_choices.append(choice)
            continue
        normalized_choice = dict(choice)
        message = normalized_choice.get("message")
        if isinstance(message, dict):
            normalized_choice["message"] = _normalize_message_text_fields(message)
        normalized_choices.append(normalized_choice)
    normalized["choices"] = normalized_choices
    return normalized


_FAST_STAGES = frozenset({
    "intent",
    "routing",
    "planning",
    "critic",
    "moderator",
    "moderate",
    "query_rewrite",
    "skill_summary",
    "memory_summary",
    "perception",
    "thought",
    "reasoning",
    "evidence",
    "action",
})

_FAST_AGENTS = frozenset({
    "intent",
    "intent_agent",
    "critic",
    "critic_agent",
    "moderator",
    "moderator_agent",
    "skill_injector",
    "skill_proposer",
})


def _resolve_model_and_thinking(
    *,
    model: Optional[str],
    agent_name: str,
    stage: str,
) -> tuple[str, bool]:
    """Resolve target model (fast vs reasoning) and whether deep thinking should be enabled."""
    fast_model = config.get_llm_fast_model()
    if model and str(model).strip():
        used_model = str(model).strip()
    elif fast_model and (
        str(stage or "").strip().lower() in _FAST_STAGES
        or str(agent_name or "").strip().lower() in _FAST_AGENTS
    ):
        used_model = fast_model
    else:
        used_model = config.get_llm_model()

    used_model = used_model.strip()
    thinking_env = os.getenv("LLM_ENABLE_THINKING", "").strip().lower()
    use_thinking = not (
        "flash" in used_model.lower() or thinking_env in {"0", "false", "no", "off"}
    )
    return used_model, use_thinking


class LlmClient:
    """LLM 异步客户端."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        timeout_s: float = 30.0,
        http_client: Optional[aiohttp.ClientSession] = None,
    ) -> None:
        self._base_url = (base_url or config.get_llm_base_url()).rstrip("/")
        self._timeout_s = float(timeout_s)
        self._http_client = http_client
        self._resolve_ip = config.get_llm_resolve_ip()
        self._original_getaddrinfo: Optional[Any] = None
        self._patched_host: Optional[str] = None

    def _apply_dns_patch(self) -> None:
        """临时替换 socket.getaddrinfo 以支持固定 IP."""
        if self._resolve_ip:
            host = self._base_url.removeprefix("https://").removeprefix("http://").split("/", 1)[0]
            if not host:
                return
            self._original_getaddrinfo = socket.getaddrinfo

            def patched_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> Any:
                if host == self._patched_host:
                    return [
                        (socket.AF_INET, socket.SOCK_STREAM, 0, "", (self._resolve_ip, port)),
                    ]
                return self._original_getaddrinfo(host, port, *args, **kwargs)

            self._patched_host = host
            socket.getaddrinfo = patched_getaddrinfo  # type: ignore[assignment]

    def _restore_dns(self) -> None:
        """恢复原始的 socket.getaddrinfo."""
        if self._original_getaddrinfo is not None:
            socket.getaddrinfo = self._original_getaddrinfo  # type: ignore[assignment]
            self._original_getaddrinfo = None

    async def chat_completions(
        self,
        *,
        messages: list[dict[str, str]],
        model: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
        use_cache: bool = True,
        response_format: Optional[dict[str, Any]] = None,
        agent_name: str = "",
        stage: str = "",
    ) -> dict[str, Any]:
        """
        调用 Chat Completions.

        参数:
            messages: 对话消息列表,每个元素包含 role/content
            model: 可选,覆盖默认模型
            temperature: 采样温度
            max_tokens: 可选,最大输出 tokens
            use_cache: 是否使用缓存
            response_format: 可选,强制模型输出特定格式
                - {"type": "json_object"} 启用 JSON Mode
                - {"type": "json_schema", "json_schema": {...}} 启用结构化输出
            agent_name: 可选,调用方 Agent 名称（用于 token 维度统计）
            stage: 可选,调用阶段标签（thought/reasoning/evidence/action/final_answer 等）

        返回:
            原始响应 JSON(dict)
        """
        _request_start = time.perf_counter()
        _start_time_ns = time.time_ns()
        if not isinstance(messages, list) or not messages:
            raise LLMError(code="INVALID_INPUT", message="messages 不能为空")

        used_model, use_thinking = _resolve_model_and_thinking(
            model=model,
            agent_name=agent_name,
            stage=stage,
        )
        if not used_model:
            raise LLMError(code="INVALID_CONFIG", message="LLM_MODEL 为空")

        # 先查缓存
        if use_cache and temperature == 0.0:
            cache = get_llm_cache()
            cached_response = cache.get(
                messages=messages,
                model=used_model,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            if cached_response is not None:
                try:
                    from riskagent_backend.observability.otel_genai import record_llm_span

                    cached_usage = cached_response.get("usage") if isinstance(cached_response, dict) else {}
                    from riskagent_backend.llm.call_audit import capture
                    data_usage=cached_usage or {}
                    capture(used_model,agent_name,stage,data_usage.get("prompt_tokens"),data_usage.get("completion_tokens"),
                            data_usage.get("total_tokens"),0.0,True)
                    record_llm_span(
                        model=used_model,
                        response_model=str(cached_response.get("model") or used_model) if isinstance(cached_response, dict) else used_model,
                        base_url=self._base_url,
                        temperature=float(temperature),
                        max_tokens=max_tokens,
                        input_tokens=int((cached_usage or {}).get("prompt_tokens", 0) or 0),
                        output_tokens=int((cached_usage or {}).get("completion_tokens", 0) or 0),
                        agent_name=agent_name,
                        stage=stage,
                        cached=True,
                        start_time_ns=_start_time_ns,
                        ok=True,
                    )
                except Exception:
                    pass
                return cached_response

        payload: dict[str, Any] = {
            "model": used_model,
            "messages": messages,
            "temperature": float(temperature),
        }
        if use_thinking:
            # DeepSeek 官方格式: 显式开启深度思考 (历史参数 enable_thinking 会被官方 API 忽略)
            payload["thinking"] = {"type": "enabled"}
        else:
            # 阿里云百炼轻量模型关闭思考，消除 reasoning_tokens 开销与截断风险
            payload["enable_thinking"] = False
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if response_format is not None:
            payload["response_format"] = response_format

        # 应用 DNS 补丁(固定 IP)
        self._apply_dns_patch()

        # 准备 URL 和 headers
        url = f"{self._base_url}/chat/completions"
        host_header = self._patched_host if self._resolve_ip else None
        headers = _build_headers(host_header=host_header)

        client = self._http_client
        should_close = False
        if client is None:
            # 增加超时:连接5秒,总时间120秒(大模型响应需要更长时间)
            timeout = aiohttp.ClientTimeout(
                total=120.0,
                connect=10.0,
                sock_read=90.0,
            )
            client = aiohttp.ClientSession(timeout=timeout)
            should_close = True

        max_attempts = max(1, int(os.getenv("LLM_MAX_ATTEMPTS", "3")))
        backoff_base = float(os.getenv("LLM_RETRY_BACKOFF_BASE", "1.0"))
        last_error: Optional[LLMError] = None

        try:
            for attempt in range(max_attempts):
                try:
                    async with client.post(url, headers=headers, json=payload) as resp:
                        if resp.status < 200 or resp.status >= 300:
                            text = await resp.text()
                            err = LLMError(
                                code="UPSTREAM_BAD_STATUS",
                                message=text,
                                status_code=int(resp.status),
                            )
                            # 5xx 或 429 可重试
                            if (resp.status >= 500 or resp.status == 429) and attempt < max_attempts - 1:
                                last_error = err
                                await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                                continue
                            raise err

                        try:
                            data = await resp.json()
                        except Exception as e:
                            raise LLMError(
                                code="UPSTREAM_BAD_RESPONSE",
                                message="响应不是合法 JSON",
                                status_code=int(resp.status),
                                cause=e,
                            ) from e

                        if not isinstance(data, dict):
                            raise LLMError(
                                code="UPSTREAM_BAD_RESPONSE",
                                message="响应 JSON 不是对象",
                                status_code=int(resp.status),
                            )
                        data = _normalize_response_payload(data)

                        # 空正文防线: 主推理模型被 reasoning_content 吃满输出时，自动降级快模型重试一次
                        fast_fallback = config.get_llm_fast_model()
                        if (
                            not extract_first_text(data).strip()
                            and fast_fallback
                            and used_model != fast_fallback
                        ):
                            logger.warning(
                                "Empty assistant text from model=%s (stage=%s, agent=%s); "
                                "retrying once with fast model=%s",
                                used_model,
                                stage,
                                agent_name,
                                fast_fallback,
                            )
                            return await self.chat_completions(
                                messages=messages,
                                model=fast_fallback,
                                temperature=temperature,
                                max_tokens=max_tokens,
                                use_cache=False,
                                response_format=response_format,
                                agent_name=agent_name,
                                stage=stage,
                            )

                        # 写入缓存(只缓存 temperature=0 的确定性非空请求)
                        if use_cache and temperature == 0.0 and extract_first_text(data).strip():
                            cache = get_llm_cache()
                            cache.set(
                                messages=messages,
                                model=used_model,
                                temperature=temperature,
                                max_tokens=max_tokens,
                                response=data,
                            )

                        # 采集真实 token 用量 & OTel GenAI Span
                        _elapsed_ms = (time.perf_counter() - _request_start) * 1000.0
                        usage = data.get("usage")
                        prompt_toks = int(usage.get("prompt_tokens", 0) or 0) if isinstance(usage, dict) else 0
                        completion_toks = int(usage.get("completion_tokens", 0) or 0) if isinstance(usage, dict) else 0
                        if usage and isinstance(usage, dict):
                            from riskagent_backend.llm.token_tracker import record_token_usage
                            record_token_usage(
                                model=used_model,
                                prompt_tokens=prompt_toks,
                                completion_tokens=completion_toks,
                                total_tokens=usage.get("total_tokens", prompt_toks + completion_toks),
                                latency_ms=_elapsed_ms,
                                cached=False,
                                agent_name=agent_name,
                                stage=stage,
                            )
                        else:
                            from riskagent_backend.llm.call_audit import capture
                            capture(used_model, agent_name, stage, None, None, None, _elapsed_ms)
                            logger.warning(
                                "LLM response missing usage field",
                                extra={"model": used_model, "status": resp.status},
                            )

                        try:
                            from riskagent_backend.observability.otel_genai import record_llm_span

                            choices = data.get("choices") if isinstance(data.get("choices"), list) else []
                            finish_reasons = [
                                str(ch.get("finish_reason"))
                                for ch in choices
                                if isinstance(ch, dict) and ch.get("finish_reason")
                            ]
                            record_llm_span(
                                model=used_model,
                                response_model=str(data.get("model") or used_model),
                                base_url=self._base_url,
                                temperature=float(temperature),
                                max_tokens=max_tokens,
                                input_tokens=prompt_toks,
                                output_tokens=completion_toks,
                                finish_reasons=finish_reasons,
                                agent_name=agent_name,
                                stage=stage,
                                cached=False,
                                start_time_ns=_start_time_ns,
                                ok=True,
                            )
                        except Exception:
                            pass

                        return data

                except LLMError as e:
                    last_error = e
                    retryable = e.code in ("UPSTREAM_UNAVAILABLE", "UPSTREAM_TIMEOUT", "UPSTREAM_BAD_STATUS")
                    if retryable and attempt < max_attempts - 1:
                        await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                        continue
                    try:
                        from riskagent_backend.observability.otel_genai import record_llm_span

                        record_llm_span(
                            model=used_model,
                            base_url=self._base_url,
                            temperature=float(temperature),
                            max_tokens=max_tokens,
                            agent_name=agent_name,
                            stage=stage,
                            cached=False,
                            start_time_ns=_start_time_ns,
                            ok=False,
                            error_message=str(e),
                        )
                    except Exception:
                        pass
                    raise
                except aiohttp.ClientError as e:
                    last_error = LLMError(code="UPSTREAM_UNAVAILABLE", message=str(e), cause=e)
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                        continue
                    try:
                        from riskagent_backend.observability.otel_genai import record_llm_span

                        record_llm_span(
                            model=used_model,
                            base_url=self._base_url,
                            temperature=float(temperature),
                            max_tokens=max_tokens,
                            agent_name=agent_name,
                            stage=stage,
                            cached=False,
                            start_time_ns=_start_time_ns,
                            ok=False,
                            error_message=str(last_error),
                        )
                    except Exception:
                        pass
                    raise last_error
                except asyncio.TimeoutError as e:
                    last_error = LLMError(code="UPSTREAM_TIMEOUT", message=str(e), cause=e)
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                        continue
                    try:
                        from riskagent_backend.observability.otel_genai import record_llm_span

                        record_llm_span(
                            model=used_model,
                            base_url=self._base_url,
                            temperature=float(temperature),
                            max_tokens=max_tokens,
                            agent_name=agent_name,
                            stage=stage,
                            cached=False,
                            start_time_ns=_start_time_ns,
                            ok=False,
                            error_message=str(last_error),
                        )
                    except Exception:
                        pass
                    raise last_error

            if last_error is not None:
                raise last_error
            raise LLMError(code="UNKNOWN", message="max retries exceeded")
        finally:
            if should_close:
                await client.close()
            self._restore_dns()

    async def embed(
        self,
        text: str,
        model: Optional[str] = None,
        agent_name: str = "",
        stage: str = "embedding",
    ) -> list[float]:
        """
        调用 Embedding API 生成语义向量.

        RFC-005 需求二: 远程 embedding (当前 BAAI/bge-m3, 1024 维).
        DeepSeek 官方无 embeddings 端点, 故此处使用独立的 embedding
        Base URL / API Key (config.get_llm_embedding_base_url / _api_key),
        未配置时回退主 LLM_BASE_URL / LLM_API_KEY.
        复用与 chat_completions 相同的超时、重试、成本追踪逻辑.

        参数:
            text: 需要向量化的文本
            model: 可选,覆盖默认 embedding 模型
            agent_name: 可选,调用方 Agent 名称（用于 token 维度统计）
            stage: 调用阶段标签,默认 "embedding"

        返回:
            float 向量 (默认 1024 维, BAAI/bge-m3)

        异常:
            LLMError: 当 API 调用失败、响应格式不正确或超过重试次数时抛出
        """
        _request_start = time.perf_counter()
        if not isinstance(text, str) or not text.strip():
            raise LLMError(code="INVALID_INPUT", message="text 不能为空")

        used_model = (model or config.get_llm_embedding_model()).strip()
        if not used_model:
            raise LLMError(code="INVALID_CONFIG", message="LLM_EMBEDDING_MODEL 为空")

        payload: dict[str, Any] = {
            "model": used_model,
            "input": text,
        }

        # 应用 DNS 补丁(固定 IP)
        self._apply_dns_patch()

        # 准备 URL 和 headers (embedding 使用独立端点, 回退主 Base URL)
        url = f"{config.get_llm_embedding_base_url()}/embeddings"
        host_header = self._patched_host if self._resolve_ip else None
        headers = _build_headers(host_header=host_header, api_key=config.get_llm_embedding_api_key())

        client = self._http_client
        should_close = False
        if client is None:
            # embedding 调用通常较快, 超时适当缩短
            timeout = aiohttp.ClientTimeout(
                total=60.0,
                connect=10.0,
                sock_read=30.0,
            )
            client = aiohttp.ClientSession(timeout=timeout)
            should_close = True

        max_attempts = max(1, int(os.getenv("LLM_MAX_ATTEMPTS", "3")))
        backoff_base = float(os.getenv("LLM_RETRY_BACKOFF_BASE", "1.0"))
        last_error: Optional[LLMError] = None

        try:
            for attempt in range(max_attempts):
                try:
                    async with client.post(url, headers=headers, json=payload) as resp:
                        if resp.status < 200 or resp.status >= 300:
                            resp_text = await resp.text()
                            err = LLMError(
                                code="UPSTREAM_BAD_STATUS",
                                message=resp_text,
                                status_code=int(resp.status),
                            )
                            # 5xx 或 429 可重试
                            if (resp.status >= 500 or resp.status == 429) and attempt < max_attempts - 1:
                                last_error = err
                                await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                                continue
                            raise err

                        try:
                            data = await resp.json()
                        except Exception as e:
                            raise LLMError(
                                code="UPSTREAM_BAD_RESPONSE",
                                message="响应不是合法 JSON",
                                status_code=int(resp.status),
                                cause=e,
                            ) from e

                        if not isinstance(data, dict):
                            raise LLMError(
                                code="UPSTREAM_BAD_RESPONSE",
                                message="响应 JSON 不是对象",
                                status_code=int(resp.status),
                            )

                        # 提取 embedding 向量
                        embedding_data = data.get("data")
                        if not isinstance(embedding_data, list) or not embedding_data:
                            raise LLMError(
                                code="UPSTREAM_BAD_RESPONSE",
                                message="响应缺少 data 字段或为空",
                                status_code=int(resp.status),
                            )

                        first_entry = embedding_data[0]
                        if not isinstance(first_entry, dict):
                            raise LLMError(
                                code="UPSTREAM_BAD_RESPONSE",
                                message="data[0] 不是对象",
                                status_code=int(resp.status),
                            )

                        embedding = first_entry.get("embedding")
                        if not isinstance(embedding, list) or not embedding:
                            raise LLMError(
                                code="UPSTREAM_BAD_RESPONSE",
                                message="data[0] 缺少 embedding 字段或为空",
                                status_code=int(resp.status),
                            )

                        # 采集真实 token 用量
                        _elapsed_ms = (time.perf_counter() - _request_start) * 1000.0
                        usage = data.get("usage")
                        if usage and isinstance(usage, dict):
                            from riskagent_backend.llm.token_tracker import record_token_usage
                            record_token_usage(
                                model=used_model,
                                prompt_tokens=usage.get("prompt_tokens", 0),
                                completion_tokens=0,
                                total_tokens=usage.get("total_tokens", 0),
                                latency_ms=_elapsed_ms,
                                cached=False,
                                agent_name=agent_name,
                                stage=stage,
                            )
                        else:
                            from riskagent_backend.llm.call_audit import capture
                            capture(used_model, agent_name, stage, None, None, None, _elapsed_ms)
                            logger.warning(
                                "Embedding response missing usage field",
                                extra={"model": used_model, "status": resp.status},
                            )

                        return [float(x) for x in embedding]

                except LLMError as e:
                    last_error = e
                    retryable = e.code in ("UPSTREAM_UNAVAILABLE", "UPSTREAM_TIMEOUT", "UPSTREAM_BAD_STATUS")
                    if retryable and attempt < max_attempts - 1:
                        await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                        continue
                    raise
                except aiohttp.ClientError as e:
                    last_error = LLMError(code="UPSTREAM_UNAVAILABLE", message=str(e), cause=e)
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                        continue
                    raise last_error
                except asyncio.TimeoutError as e:
                    last_error = LLMError(code="UPSTREAM_TIMEOUT", message=str(e), cause=e)
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(min(30.0, backoff_base * (2 ** attempt)))
                        continue
                    raise last_error

            if last_error is not None:
                raise last_error
            raise LLMError(code="UNKNOWN", message="max retries exceeded")
        finally:
            if should_close:
                await client.close()
            self._restore_dns()


def extract_first_text(response_json: dict[str, Any]) -> str:
    """
    从响应中提取第一条 assistant 文本.

    参数:
        response_json: chat/completions 返回

    返回:
        第一条 choice 的 message.content 文本; 若不存在返回空字符串
    """
    try:
        choices = response_json.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0]
        if not isinstance(first, dict):
            return ""
        message = first.get("message")
        if not isinstance(message, dict):
            return ""
        content = message.get("content")
        return content if isinstance(content, str) else ""
    except Exception:
        return ""
