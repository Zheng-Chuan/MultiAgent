"""Scoped memory regressions. Use a controlled clock with no backing services."""

from unittest.mock import patch
import pytest

from riskagent_backend.memory.memory_store import MemoryStore, MemoryConfig
from riskagent_backend.memory.memory_helpers import (
    dedupe_memory_hits,
    extract_few_shot_examples,
)
from riskagent_backend.orchestration.workflow_resume import apply_resume_context


def memory(*, enable=True, capacity=160):
    store = MemoryStore(
        MemoryConfig(
            redis_url="redis://unused",
            enable_semantic_memory=enable,
            max_list_len=capacity,
        )
    )
    store._use_local_fallback = True
    return store


def note(key="n", **fields):
    return dict(
        dict(
            entry_id=key,
            session_id="session",
            run_id="close",
            kind="analysis",
            agent_id="risk_analyst",
            content=dict(
                text="verify delta limit",
                decision_pattern="Use the current snapshot",
                applicable_conditions=["same desk"],
                failure_boundary=["no positions means unknown"],
                evidence_refs=["policy@3"],
            ),
        ),
        **fields,
    )


def task(**fields):
    return dict(
        dict(session_id="session", payload={"content": "verify delta limit"}), **fields
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("semantic", [False, True])
async def test_current_visible_even_after_other_sessions_fill_window(semantic):
    store = memory(enable=semantic)
    await store.append(note())
    for i in range(60):
        await store.append(note(str(i), session_id="other"))
    await store.append(note("noise", content={"text": "unrelated capacity pressure"}))
    result = await store.retrieve_for_planning(task=task(), limit=1)
    assert [x["entry_id"] for x in result["hits"]] == ["n"]
    assert [x["entry_id"] for x in result["shared_board"]] == ["n"]
    assert result["summary"]["few_shot_examples"][0]["failure_boundary"] == [
        "no positions means unknown"
    ]
    assert "verify delta limit" in result["summary"]["summary_text"]
    assert "unrelated" not in str(result["summary"])


@pytest.mark.asyncio
async def test_run_session_disabled_and_private_scopes_are_hard_filters():
    store = memory()
    await store.append(note())
    await store.append(note("private", scope="private"), agent_id="risk_analyst")
    assert not await store.search_semantic("delta limit", session_id="other")
    with pytest.raises(ValueError):
        await store.append(note("private", scope="private"), scope="shared")
    for t in (
        task(memory_enabled=False),
        task(session_id=""),
        task(session_id=None),
        task(session_id="unrelated"),
        task(run_id="later"),
        task(run_id=""),
    ):
        result = await store.retrieve_for_planning(task=t)
        assert (
            not result["hits"]
            and not result["shared_board"]
            and not result["candidate_hits"]
        )
    result = await store.retrieve_for_planning(task=task(run_id="close"))
    assert result["private_memory_state"] == {} and len(result["hits"]) == 1
    assert len(await store.list_recent(scope="private", agent_id="risk_analyst")) == 1
    assert not await store.list_recent(scope="private", agent_id="system_engineer")


@pytest.mark.asyncio
async def test_approval_draft_and_previous_execution_never_authorize_the_planner():
    store = memory()
    for source in ("task_graph_execution", "critic_final_review", "orchestrator_plan"):
        await store.append(note(source, source=source))
    await store.append(note("ok", kind="approval"))
    assert not (await store.retrieve_for_planning(task=task()))["hits"]
    assert len(await store.list_recent(agent_id="risk_analyst", scope="shared")) == 4


@pytest.mark.asyncio
async def test_individual_expiry_applies_to_each_layer_before_cleanup():
    store = memory()
    with patch("time.time", return_value=1800000000):
        await store.append(note("old"), ttl=20)
        await store.append(note("still_live"))
    with patch("time.time", return_value=1800000020):
        hits = await store.search_semantic("verify delta", session_id="session")
        assert [h["entry_id"] for h in hits] == ["still_live"]
        assert [
            h["entry_id"]
            for h in (await store.retrieve_for_planning(task=task()))["hits"]
        ] == ["still_live"]
        assert await store.cleanup_expired() == 1
        assert "old" not in store._semantic_index
        assert await store.cleanup_expired() == 0


@pytest.mark.asyncio
async def test_evicted_or_mutated_cached_content_cannot_reappear():
    store = memory(capacity=1)
    original = await store.append(note())
    original["content"]["text"] = "forged"
    assert "forged" not in str(
        await store.search_semantic("delta", session_id="session")
    )
    await store.append(note("other", kind="note"))
    assert not await store.search_semantic("delta", session_id="session")
    assert not (await store.retrieve_for_planning(task=task()))["hits"]


def test_context_does_not_republish_execution_or_approval_state():
    saved = dict(
        run_id="prior",
        resume_from_step_id="report",
        execution_state={"other": "do not copy"},
        private_memory_state={"engineer": ["private"]},
        approval_decision={"state": "approved"},
    )
    received = apply_resume_context(
        task=dict(task(), resume=saved, shared_memory_board=[saved]),
        resume_request=saved,
    )
    assert received == dict(
        task(), resume_context={"run_id": "prior", "resume_from_step_id": "report"}
    )
    assert "other" in saved["execution_state"]


def test_duplicate_order_does_not_erase_boundaries_or_borrow_them_from_a_duplicate_id():
    raw = note()
    indexed = dict(
        raw, semantic_score=0.7, reusable_snippet={"failure_boundary": ["forged"]}
    )
    for pair in ([raw, indexed], [indexed, raw]):
        hits = dedupe_memory_hits(pair, limit=1)
        assert len(hits) == 1 and hits[0]["semantic_score"] == 0.7
        examples = extract_few_shot_examples(hits)
        assert examples[0]["failure_boundary"] == ["no positions means unknown"]
        assert examples[0]["evidence_refs"] == ["policy@3"]
    assert (
        "semantic_score"
        not in dedupe_memory_hits([raw, dict(indexed, session_id="other")], limit=1)[0]
    )


def test_shortened_deadline_survives_persistence_round_trip():
    from riskagent_backend.memory.persistence_backend import (
        _build_memory_row,
        _parse_memory_row,
    )
    from riskagent_backend.memory.ttl_policy import TTLPolicyEngine

    entry = note(
        kind="lesson",
        expires_at_ms=12500,
        ts_ms=10000,
        trace_ref={"step_id": "crosscheck"},
    )
    restored = _parse_memory_row(_build_memory_row(entry))
    assert restored["trace_ref"] == entry["trace_ref"]
    assert not TTLPolicyEngine().is_expired(restored, now_ms=12499)
    assert TTLPolicyEngine().is_expired(restored, now_ms=12500)


@pytest.mark.asyncio
async def test_resume_reads_checkpoint_without_asking_for_other_agents_notebooks():
    from unittest.mock import AsyncMock

    store = memory()
    store.get_run_context = AsyncMock(return_value={"data": {
        "task_graph": {"nodes": []}, "task_graph_execution": {"blocked_step_id": "hold"},
    }})
    for method in ("get_private_memory_state", "get_shared_memory_board", "list_recent", "get_run_summary"):
        setattr(store, method, AsyncMock(side_effect=AssertionError("unexpected history read")))
    checkpoint = await store.build_resume_payload(run_id="close")
    assert checkpoint["resume_from_step_id"] == "hold"
    assert not checkpoint["private_memory_state"] and not checkpoint["memory_state"]


@pytest.mark.asyncio
async def test_restore_does_not_reintroduce_an_expired_or_unrelated_record():
    from unittest.mock import AsyncMock

    store = memory()
    backend = AsyncMock()
    store._set_persistence(backend)
    fields = dict(ts_ms=1000, scope="shared", kind="lesson", memory_type="procedural")
    backend.load_memory_entries.return_value = [
        note("expired", **fields, expires_at_ms=1001),
        note("other", **fields, run_id="other"),
        note("valid", **fields),
    ]
    assert await store.restore_from_persistence(run_id="close") == 1
    assert [r["entry_id"] for r in await store.list_recent(
        agent_id="orchestrator", scope="shared",
    )] == ["valid"]
    assert [r["entry_id"] for r in await store.search_semantic(
        "verify delta limit", session_id="session",
    )] == ["valid"]
    backend.persist_memory_entry.assert_not_awaited()
