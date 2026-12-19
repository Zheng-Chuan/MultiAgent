"""Exercise a loopback HTTP write service against the disposable verification DB.

The service is a test adapter over the production command executor. The caller
loses the first response and retries only after explicit approval, against a
fresh process. No external endpoint or model is used.
"""
import http.client
import json
import multiprocessing
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

from sqlalchemy import text

from riskagent_backend.config_pydantic import settings
from riskagent_backend.data_access.mysql_engine import get_engine
from riskagent_backend.orchestration import tool_executor as tools


def _guard():
    if (settings.mysql_host != "127.0.0.1" or settings.mysql_database != "riskagent_verification"
            or settings.hitl_auto_approve or not __debug__):
        raise RuntimeError("isolated verification fixture with approvals enforced required")


def _serve(pipe, key, lose_response):
    _guard()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/alerts" or self.headers.get("Idempotency-Key") != key:
                self.send_error(400)
                return
            size = int(self.headers["Content-Length"])
            if not 0 < size < 2048:
                self.send_error(400)
                return
            params = json.loads(self.rfile.read(size))
            receipt = tools.execute_agent_command(tools.new_agent_command(
                run_id=key, command_id=str(uuid.uuid4()), action="write_alert",
                target_agent="manager", params=params, timeout_ms=5000,
                expected_output_schema="tool_result.v1", retry_budget=0, idempotency_key=key))
            if lose_response:
                self.close_connection = True
                return
            self.send_response(200 if receipt["ok"] else 409)
            self.end_headers()
            self.wfile.write(json.dumps({"status": receipt["status"],
                "source": receipt["evidence"].get("replay_source")}).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 12
        pipe.send(server.server_port)
        server.handle_request()


def _request(key, params, lose_response=False):
    ctx = multiprocessing.get_context("spawn")
    rx, tx = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_serve, args=(tx, key, lose_response))
    proc.start()
    tx.close()
    try:
        assert rx.poll(20)
        conn = http.client.HTTPConnection("127.0.0.1", rx.recv(), timeout=10)
        try:
            conn.request("POST", "/alerts", json.dumps(params), {"Idempotency-Key": key})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        except http.client.RemoteDisconnected:
            if not lose_response:
                raise
            return None
        finally:
            conn.close()
    finally:
        rx.close()
        proc.join(15)
        if proc.is_alive():
            proc.terminate()
            proc.join()
        assert proc.exitcode == 0


def verify():
    _guard()
    key = str(uuid.uuid4())
    params = {"alert": {"alert_id": key, "desk": "EQ", "severity": "HIGH",
                         "metric_value": 21, "threshold_value": 10, "breach_amount": 11}}

    def snapshot():
        with get_engine().connect() as conn:
            return [tuple(row) for row in conn.execute(text(
                "SELECT alert_id, desk, severity, metric_value, threshold_value, breach_amount "
                "FROM alerts ORDER BY alert_id"))]

    before = snapshot()
    assert _request(key, params)[0] == 409 and snapshot() == before
    params["approval"] = dict(state="approved", approved=True, actor="test",
                              reason="fixture", impact_scope=["desk:EQ"], note="dev only")
    assert _request(key, params, lose_response=True) is None
    after = snapshot()
    assert after == sorted(before + [(key, "EQ", "HIGH", 21, 10, 11)])
    assert _request(key, params) == (200, {"status": "completed", "source": "persisted_alert"})
    assert snapshot() == after
    params["alert"]["metric_value"] = 99
    assert _request(key, params)[0] == 409 and snapshot() == after
    return dict(transport="loopback HTTP", server_processes=4, unapproved_writes=0,
                response_lost_after_commit=True, approved_writes=1, replay_writes=0,
                replay_source="persisted_alert", conflict_status=409, sql_fields_match=True)


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2))
