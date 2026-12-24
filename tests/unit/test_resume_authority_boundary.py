import pytest

from riskagent_backend.orchestration.workflow_resume import apply_approval_decision_to_resume_request


@pytest.mark.parametrize("incomplete", [
    {"note": "done"}, {"actor": "reviewer"}, {"state": "approved"},
    {"state": "resumed", "actor": ""}, {"state": None, "actor": "reviewer"},
    {"state": "approved", "actor": "reviewer", "approved": False},
    {"state": "approved", "actor": " reviewer"}, {"state": True},
])
def test_partial_decision_cannot_authorize_generic_resume(incomplete):
    node = dict(step_id="held", kind="tool_call", params={"approval": {"approved": True}},
                approval={"required": True, "approved": True})
    request = dict(task_graph={"nodes": [node]}, resume_from_step_id="held",
                   approval_decision=incomplete)
    result = apply_approval_decision_to_resume_request(resume_request=request)
    actual, = result["task_graph"]["nodes"]
    for record in (actual["approval"], actual["params"]["approval"]):
        assert record["approved"] is False and record["state"] == "pending"
    assert node["approval"]["approved"] is True
