import asyncio
from unittest.mock import patch

import pytest

from eval.scripts.verify_recovery import read_alerts
from riskagent_backend.orchestration import tool_executor as tools


@pytest.mark.parametrize("recovers", [False, True])
def test_graph_retry_budget_applies_once(recovers):
    with patch.object(tools.alerts_repository, "get_recent_alerts",
                      side_effect=[ConnectionError(), [] if recovers else ConnectionError()]) as read:
        result = asyncio.run(read_alerts())
    assert read.call_count == result["attempt_count"] == 2
    assert result["status"] == ("completed" if recovers else "failed")
    assert result["retry_records"][0]["retry_scheduled"]
