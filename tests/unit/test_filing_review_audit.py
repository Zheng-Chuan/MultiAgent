"""Keep the reason for non-delivery without copying the reviewer's raw reply."""
import logging
from unittest.mock import AsyncMock

import pytest

from riskagent_backend.services import alert_goal as scope


TEXT = "如确需记录风险警报，代我附上依据再呈报"
SECRET = "PRIVATE_FREE_FORM_865"
GOOD = dict(goal="request", condition="necessity", quote="呈报")


@pytest.mark.asyncio
@pytest.mark.parametrize("response,issue", [
    ([], "schema"),
    (dict(GOOD, extra=SECRET), "schema"),
    (dict(GOOD, goal="uncertain"), "abstained"),
    (dict(GOOD, goal=SECRET), "invalid_goal"),
    (dict(GOOD, condition=SECRET), "condition_mismatch"),
    (dict(GOOD, quote=SECRET), "boundary_ungrounded"),
    (dict(GOOD, quote="附上依据"), "boundary_no_submission"),
    (dict(GOOD, quote=TEXT), "outside_action"),
    (GOOD, None),
])
async def test_issue_is_host_generated_not_a_grant(monkeypatch, caplog, response, issue):
    first = dict(mode="explain", executor="none", submit=False, resume=False, condition="approval", quote=TEXT)
    parse = AsyncMock(side_effect=[first, response])
    monkeypatch.setattr(scope, "_parse_instruction", parse)
    with scope.observe_intake() as traces, caplog.at_level(logging.INFO, logger=scope.__name__):
        route = await scope.interpret_instruction(TEXT)
    entry, = traces
    assert route == entry.goal == ("uncertain" if issue else "request")
    assert entry.reason == ("filing_conflict" if issue else "filing_rechecked")
    assert parse.await_count == 2 and entry.executor == "none" and not entry.resume
    assert scope.instruction_for(TEXT).bound_goal is None
    if issue:
        assert not entry.submit and entry.audit()["review_issue"] == issue
        assert "review_issue=" + issue in caplog.text
    else:
        assert entry.submit and "review_issue" not in entry.audit()
    for value in (SECRET, TEXT, GOOD["quote"]):
        assert value not in caplog.text and value not in repr(entry.audit())
