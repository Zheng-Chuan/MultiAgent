"""Request-local usage. No prompts, answers, tool arguments or credentials."""

from contextlib import contextmanager
from contextvars import ContextVar

_active = ContextVar("riskagent_calls", default=None)


@contextmanager
def trace_calls():
    events = []
    marker = _active.set(events)
    try:
        yield events
    finally:
        _active.reset(marker)


def capture(model, agent, stage, prompt, completion, total, latency_ms, cached=False):
    events = _active.get()
    if events is not None:
        events.append(
            dict(
                call=len(events) + 1,
                model=model,
                agent=agent,
                stage=stage,
                input_tokens=prompt,
                output_tokens=completion,
                reported_tokens=total,
                provider_tokens=0 if cached else total,
                cache_hit=cached,
                latency_ms=latency_ms,
            )
        )
