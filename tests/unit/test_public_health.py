from pathlib import Path
import shutil
import subprocess

import pytest
import yaml


def test_liveness_response_is_minimal():
    from starlette.testclient import TestClient
    from riskagent_backend.server import mcp

    client = TestClient(mcp.streamable_http_app())
    result = client.get("/health")
    assert result.status_code == 200
    assert result.json() == {"status": "ok"}


@pytest.mark.skipif(not shutil.which("helm"), reason="requires Helm")
def test_public_probe_route():
    chart = Path(__file__).resolve().parents[2] / "deploy/health"
    cmd = ["helm", "template", "risk-health", str(chart), "--set-string"]
    for host in ("", "*", "x`) || PathPrefix(`/api"):
        assert subprocess.run([*cmd, "host=" + host], capture_output=True).returncode != 0
    rendered = subprocess.check_output([*cmd, "host=example.org"], text=True)
    docs = {doc["kind"]: doc for doc in yaml.safe_load_all(rendered)}
    limit, ingress = docs["Middleware"], docs["IngressRoute"]
    assert limit["kind"] == "Middleware"
    assert limit["spec"]["rateLimit"]["average"] == 5
    assert ingress["kind"] == "IngressRoute"
    assert ingress["spec"]["entryPoints"] == ["web"]
    route, = ingress["spec"]["routes"]
    assert route == {
        "kind": "Rule",
        "match": "Host(`example.org`) && Method(`GET`) && Path(`/health`)",
        "middlewares": [{"name": limit["metadata"]["name"]}],
        "services": [{"name": "mcp-server", "port": 8000}],
    }
