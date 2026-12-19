import json

from riskagent_backend.proactive_agents.roles import _prompt_json


def test_prompt_compaction_preserves_approval_and_business_fields():
    task = {"has_side_effect": True, "payload": {"approval": None, "desk": "交易 台",
            "limit": 0, "amount": -5.25, "actions": [" a ", "b\nc", "a:b"]}}
    encoded = _prompt_json(task)
    assert json.loads(encoded) == task
    assert len(encoded) < len(json.dumps(task, ensure_ascii=False))
