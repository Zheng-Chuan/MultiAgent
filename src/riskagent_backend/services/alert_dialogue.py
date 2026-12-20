"""Host-owned alert session. Only turn fields are supplied by a user or model.

Keep one instance per authenticated task, discard on logout or permission change.
The host reloads the authorized book for each turn and review. No credentials
or grant objects are accepted through conversational fields.
"""

from __future__ import annotations

from copy import deepcopy
from threading import RLock
from uuid import uuid4

from riskagent_backend.data_access import alerts_repository
from riskagent_backend.data_access.errors import DataAccessError
from riskagent_backend.orchestration import tool_executor
from riskagent_backend.services.alert_preflight import (
    HistoricalBook,
    binding,
    clarify,
    prepare,
)
from riskagent_backend.services.reviewed_alerts import approve_frozen

FIELDS = ("desk", "metric_name", "as_of")


class AlertDialogue:
    def __init__(self, *, task_id: str, goal: str, desks: frozenset[str]):
        if not task_id.strip() or goal not in {"explain", "write", "request", "resume"}:
            raise ValueError("invalid task or goal")
        if not isinstance(desks, frozenset) or not all(
            isinstance(d, str) and d.strip() for d in desks
        ):
            raise ValueError("invalid scope")
        self._goal = goal
        self._id = task_id
        self._desks = desks
        self._fields = {}
        self._lock = RLock()
        self._pending = None
        self._committed = False
        self.receipt = None

    def _result(self, decision, **details):
        return {
            "goal": self._goal,
            "task_id": self._id,
            "decision": decision,
            **details,
        }

    def turn(self, *, book: HistoricalBook, fields: dict):
        with self._lock:
            if self._committed:
                return self._result("closed")
            self._pending = None
            if not isinstance(fields, dict) or any(
                k not in FIELDS or not isinstance(v, str) or not v.strip()
                for k, v in fields.items()
            ):
                return self._result("invalid_fields")
            if not self._desks:
                return self._result("denied")
            supplied = {k: v.strip() for k, v in fields.items()}
            if supplied.get("desk") and supplied["desk"] not in self._desks:
                return self._result("denied")
            self._fields.update(supplied)
            if self._goal == "explain" and not self._fields:
                return self._result(
                    "explained",
                    summary="先核实交易台、时点和限额。超限时说明依据并请求授权，批准后才写入并回查。",
                )
            # Filter scope before deriving possible values. Never default to
            # the first snapshot, or infer intent from task identifiers.
            ctx = dict(self._fields)
            candidates = [
                s
                for s in book.snapshots
                if s.get("desk") in self._desks
                and all(s.get(k) == ctx[k] for k in ("desk", "as_of") if k in ctx)
            ]
            for key in ("desk", "as_of"):
                values = {s.get(key) for s in candidates}
                if key not in ctx and len(values) == 1 and None not in values:
                    ctx[key] = values.pop()
            metrics = {
                r.get("metric_name")
                for r in book.rules
                if r.get("desk") in self._desks
                and r.get("desk") in {s["desk"] for s in candidates}
            }
            if metrics == {"abs_delta"}:
                ctx.setdefault("metric_name", "abs_delta")
            if ctx.get("as_of") == "current":
                return self._result(**clarify("as_of"))
            task = {"task_id": self._id, "context": ctx}
            decision = prepare(task, history=book)
            sources = {
                k: ("user" if k in self._fields else "authorized_book") for k in ctx
            }
            if decision["decision"] != "ready":
                return self._result(**decision, sources=sources)
            alert = decision["alert"]
            evidence = decision["evidence"]
            if self._goal == "explain":
                return self._result(
                    "explained",
                    summary=alert["message"],
                    evidence=evidence,
                    sources=sources,
                )
            command_id = str(uuid4())
            key = f"{self._id}:{command_id}"
            params = dict(
                alert=alert,
                alert_evidence=evidence,
                reason=alert["message"],
                idempotency_key=key,
            )
            cmd = tool_executor.new_agent_command(
                command_id=command_id,
                run_id=self._id,
                action="write_alert",
                target_agent="manager",
                expected_output_schema="tool_result.v1",
                params=params,
                timeout_ms=5000,
                idempotency_key=key,
            )
            self._pending = (task, cmd)
            return self._result(
                "awaiting_approval",
                digest=binding(params),
                sources=sources,
                alert=deepcopy(alert),
                evidence=deepcopy(evidence),
                summary=alert["message"],
            )

    def review(self, *, book, operators, credential, approved, digest, before_dispatch=None):
        with self._lock:
            if self._goal in {"request", "explain"}:
                return self._result("read_only_goal")
            if self._pending is None:
                return self._result("no_pending_request")
            task, cmd = self._pending
            if approved is not True:
                self._pending = None
                return self._result("rejected")
            try:
                authorized, grant = approve_frozen(
                    operators=operators,
                    credential=credential,
                    task=task,
                    book=book,
                    cmd=cmd,
                    reviewed_digest=digest,
                    approved=approved,
                )
            except PermissionError:
                self._pending = None
                return self._result("rejected")
            if before_dispatch is not None:
                before_dispatch()
            alert = cmd["params"]["alert"]
            try:
                receipt = tool_executor.execute_agent_command(
                    authorized, verified_approval=grant
                )
            except (DataAccessError, TimeoutError, ConnectionError):
                receipt = {}
            self.receipt = deepcopy(receipt)
            # Missing receipt may mean COMMIT succeeded. Never infer success
            # solely from an in-process cache or a successful transport call.
            try:
                saved = alerts_repository.get_alert_by_id(alert["alert_id"])
                if not saved:
                    return self._result("verification_failed", reason="missing_row")
                alerts_repository._verify_replay(saved, alert, True)
            except (DataAccessError, TimeoutError, ConnectionError):
                return self._result("verification_failed", reason="read_failed")
            except ValueError:
                return self._result("verification_failed", reason="conflicting_row")
            replay = self._committed or (receipt.get("evidence") or {}).get(
                "idempotent_replay"
            )
            result = (receipt.get("outputs") or {}).get("result") or {}
            self._committed = True
            return self._result(
                "replayed"
                if replay or result.get("idempotent_replay")
                else "completed",
                verified=True,
                receipt_ok=bool(receipt.get("ok")),
                alert_id=alert["alert_id"],
            )
