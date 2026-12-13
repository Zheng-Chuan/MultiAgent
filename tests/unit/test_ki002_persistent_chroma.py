from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _PROJECT_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))


def test_proactive_workflow_skill_store_has_chroma_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KI-002: ProactiveBackEndWorkflow().skill_store._chroma_enabled is True even without LLM_BASE_URL."""
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_EMBEDDING_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_EMBEDDING_API_KEY", raising=False)
    monkeypatch.setenv("CHROMA_PERSIST_DIR", str(tmp_path / "chroma_skills"))

    from riskagent_backend.orchestration.proactive_workflow import ProactiveBackEndWorkflow
    from riskagent_backend.skills import SkillStore

    workflow = ProactiveBackEndWorkflow()
    assert workflow.skill_store._chroma_enabled is True
    # No-arg SkillStore() remains False for backward compatibility
    assert SkillStore()._chroma_enabled is False


def test_chroma_store_empty_collection_query_skills_returns_empty(tmp_path: Path) -> None:
    """KI-002: query_skills() safely returns [] when collection has 0 documents."""
    from riskagent_backend.knowledge.chroma_store import ChromaVectorStore, embed_text_dense

    store = ChromaVectorStore(persist_dir=str(tmp_path / "chroma_empty"))
    hits = store.query_skills(query_embedding=embed_text_dense("risk check"), top_k=5)
    assert hits == []


def test_chroma_store_persistent_write_and_query_across_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KI-002: Skill embeddings written to PersistentClient survive store reload and remain queryable."""
    from riskagent_backend.knowledge.chroma_store import ChromaVectorStore, embed_text_dense

    monkeypatch.setenv("CHROMA_SKILLS_COLLECTION", "test-ki002-skills")
    persist_dir = str(tmp_path / "chroma_persist")

    store1 = ChromaVectorStore(persist_dir=persist_dir)
    vec = embed_text_dense("equity derivatives delta limit breach check")
    store1.upsert_skill_embedding(
        skill_id="skill_persist_1",
        embedding=vec,
        document="equity derivatives delta limit breach check",
        metadata={"skill_id": "skill_persist_1", "name": "delta_check", "status": "active"},
    )

    # Simulate restart / new store instance pointing to same persist_dir
    store2 = ChromaVectorStore(persist_dir=persist_dir)
    hits = store2.query_skills(
        query_embedding=embed_text_dense("equity delta breach"),
        top_k=3,
    )
    assert len(hits) == 1
    assert hits[0].doc_id == "skill_persist_1"
    assert hits[0].similarity > 0.0


def test_embed_text_dense_is_deterministic() -> None:
    """KI-002: embed_text_dense uses deterministic hashing across calls."""
    from riskagent_backend.knowledge.chroma_store import embed_text_dense

    v1 = embed_text_dense("Check MySQL health and Equity delta")
    v2 = embed_text_dense("Check MySQL health and Equity delta")
    assert v1 == v2
    assert len(v1) == 256
    assert any(x > 0.0 for x in v1)


@pytest.mark.asyncio
async def test_skill_embedding_client_offline_fallback_and_remote_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KI-002: SkillEmbeddingClient uses LlmClient.embed when configured and falls back offline."""
    from riskagent_backend.skills.skill_embedding import SkillEmbeddingClient

    # Offline / unset credentials -> deterministic dense fallback (setenv "" overrides .env)
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("LLM_EMBEDDING_API_KEY", "")
    monkeypatch.setenv("LLM_BASE_URL", "")
    client = SkillEmbeddingClient()
    vec = await client.embed("check desk exposure")
    assert len(vec) == 256
    assert any(x > 0.0 for x in vec)

    # Remote configured -> delegates to LlmClient.embed
    mock_llm = MagicMock()
    mock_llm.embed = AsyncMock(return_value=[0.5, 0.5, 0.5, 0.5])
    remote_client = SkillEmbeddingClient(llm_client=mock_llm)
    vec2 = await remote_client.embed("check desk exposure")
    assert vec2 == [0.5, 0.5, 0.5, 0.5]
    mock_llm.embed.assert_awaited_once()


def test_ki005_embedding_base_url_defaults_and_proxy_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KI-005: Default embedding base URL uses DashScope when LLM_BASE_URL is deepseek or unset."""
    from riskagent_backend import config

    monkeypatch.setenv("LLM_EMBEDDING_BASE_URL", "")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.deepseek.com")
    assert config.get_llm_embedding_base_url() == "https://dashscope.aliyuncs.com/compatible-mode/v1"

    monkeypatch.setenv("LLM_BASE_URL", "")
    assert config.get_llm_embedding_base_url() == "https://dashscope.aliyuncs.com/compatible-mode/v1"

    # Custom OpenAI-compatible proxy override preserved
    monkeypatch.setenv("LLM_BASE_URL", "https://proxy.example.com/v1/")
    assert config.get_llm_embedding_base_url() == "https://proxy.example.com/v1"

    # Explicit LLM_EMBEDDING_BASE_URL takes top priority
    monkeypatch.setenv("LLM_EMBEDDING_BASE_URL", "https://embed.custom.local/v1/")
    assert config.get_llm_embedding_base_url() == "https://embed.custom.local/v1"
