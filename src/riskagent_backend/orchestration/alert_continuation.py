"""Host-side continuation of an interrupted write_alert graph step.

Use a private journal per deployment. The trusted adapter authenticates the
session, assigns a goal and reloads desk permissions on each call. Never expose
a journal path, authorization or goal selector as a model tool argument.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from riskagent_backend.services.alert_dialogue import AlertDialogue, FIELDS


def requested_goal(content: str) -> str:
    """Bound the user's final action independently of supplied fields and grants.

    This conservative Chinese command grammar never constitutes approval.
    Unsupported or ambiguous requests require a new explicit instruction.
    """
    text = "".join(content.split())
    asks = re.search(
        r"(申请|请求|提交|准备|发起).{0,10}(审批|确认|批准|授权)|审批申请", text
    )
    if re.search(
        r"如何|怎么|是否|能否|可以吗|可否|[吗么？?]|假设|举例|模拟|咨询", text
    ):
        return "explain"
    if re.search(r"不|禁止|勿|无需|取消|拒绝|仅|只|别", text):
        if asks and not re.search(
            r"(不|禁止|勿|无需|取消|拒绝|别).{0,5}(申请|请求|提交|审批|批准|确认)", text
        ):
            return "request"
        return "explain"
    action = re.search(r"告警|预警|警报", text) and re.search(
        r"写|落库|创建|登记", text
    )
    after = re.search(
        r"(批准|审批通过|确认|授权|同意)(之后|后)[，,]?(再|才|方可|立即)?(执行|写|落库|创建|登记)",
        text,
    )
    if action and after:
        return "resume" if "恢复" in text else "write"
    if asks:
        return "request"
    if re.search(r"解释|说明|介绍|分析|如果|若", text):
        return "explain" if not action else "uncertain"
    if action and "恢复" in text:
        return "resume"
    if action and re.search(
        r"^(写入|写告警|创建|登记)|(?:请|立即|马上|完成|核实后).{0,10}(写|创建|登记|落库)",
        text,
    ):
        return "write"
    return "uncertain"


class AlertJournal:
    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise ValueError("journal path must be absolute")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS continuations (id TEXT PRIMARY KEY, owner TEXT NOT NULL, state TEXT NOT NULL)"
            )

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def pause(self, *, task, step_id, missing, completed, receipts, ttl=1800):
        payload = task.get("payload") or task
        owner = task.get("session_id")
        if not owner or not task.get("task_id") or not payload.get("content"):
            return None
        ctx = payload.get("context") or {}
        state = dict(
            task_id=task["task_id"],
            request=payload["content"],
            step_id=step_id,
            missing_fields=missing,
            completed_steps=sorted(completed),
            prior_commands=[r["command_id"] for r in receipts if r.get("command_id")],
            fields={k: ctx[k] for k in FIELDS if k in ctx},
            expires=time.time() + ttl,
            goal=None,
            pending=None,
            terminal=None,
            events=[],
        )
        token = secrets.token_urlsafe(24)
        with self._transaction() as db:
            db.execute(
                "INSERT INTO continuations VALUES (?,?,?)",
                (token, owner, json.dumps(state)),
            )
        return token

    @staticmethod
    def _load(db, token, owner):
        row = db.execute(
            "SELECT state FROM continuations WHERE id=? AND owner=?", (token, owner)
        ).fetchone()
        if not row:
            raise PermissionError("unknown continuation")
        return json.loads(row[0])

    def inspect(self, token, *, owner):
        with self._transaction() as db:
            state = self._load(db, token, owner)
            state.pop("pending")
            return state

    def resume(self, token, *, owner, goal, desks, book, fields=None, review=None):
        """Exactly one turn per transaction. Approval is a separate host event."""
        with self._transaction() as db:
            s = self._load(db, token, owner)
            if s["terminal"]:
                return {**s["terminal"], "closed": True}
            if s["goal"] is not None and s["goal"] != goal:
                raise PermissionError("cannot change goal")
            if (fields is None) == (review is None):
                raise ValueError("provide either fields or review")
            expected = requested_goal(s["request"])
            if time.time() >= s["expires"]:
                r = {"decision": "expired"}
            elif goal != expected or expected == "uncertain":
                r = dict(
                    decision="unresolved_intent"
                    if s.get("intent_retry")
                    else "needs_clarification",
                    missing_fields=["goal"],
                    reason="intent_conflict",
                )
                s["intent_retry"] = True
            elif fields is not None:
                dialogue = AlertDialogue(task_id=s["task_id"], goal=goal, desks=desks)
                s["goal"] = goal
                if s["pending"]:
                    raise ValueError("approval pending")
                if not isinstance(fields, dict):
                    raise ValueError("invalid fields")
                if any(
                    k in s["fields"] and s["fields"][k] != v for k, v in fields.items()
                ):
                    raise ValueError("conflicting task context")
                r = dialogue.turn(book=book, fields={**s["fields"], **fields})
                if r["decision"] not in ("invalid_fields", "denied"):
                    s["fields"].update(fields)
                if goal == "request" and r["decision"] == "awaiting_approval":
                    r.update(
                        decision="approval_requested",
                        executable=False,
                        approval_request=f"{r['summary']}。请人工确认是否允许写入此告警。",
                    )
                    r.pop("digest")
                else:
                    s["pending"] = dialogue._pending
                s["missing_fields"] = r.get("missing_fields", [])
            else:
                if not s["pending"]:
                    raise ValueError("no pending approval")
                dialogue = AlertDialogue(task_id=s["task_id"], goal=goal, desks=desks)
                dialogue._pending = s["pending"]
                if s["pending"][0]["context"]["desk"] not in desks:
                    r = {"decision": "denied"}
                else:
                    r = dialogue.review(book=book, **review)
            r.update(
                task_id=s["task_id"],
                step_id=s["step_id"],
                write_verified=r.get("verified") is True
                and r["decision"] in {"completed", "replayed"},
            )
            s["events"].append(
                {
                    "at": time.time(),
                    "decision": r["decision"],
                    "digest": r.get("digest"),
                }
            )
            if r["decision"] not in {
                "needs_clarification",
                "awaiting_approval",
                "invalid_fields",
                "verification_failed",
            }:
                s["terminal"] = r
                s["pending"] = None
            db.execute(
                "UPDATE continuations SET state=? WHERE id=?",
                (json.dumps(s, allow_nan=False), token),
            )
            return r
