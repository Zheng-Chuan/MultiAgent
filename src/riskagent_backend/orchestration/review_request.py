"""A question may propose work. Only a separate host capability can submit it."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import re
import sqlite3

from riskagent_backend.services.alert_preflight import fingerprint

from .hedge_review import HedgeAssignment, _authorized, _triage
from .knowledge_delivery import (
    CorrectionRequest,
    _SOURCE,
    _check_pin,
    _publication,
    deliver_assigned,
)

_ERRORS = (
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    OSError,
    RuntimeError,
    sqlite3.Error,
)
_READ = frozenset(("explanation", "evidence"))
_RESPONSES = {
    "consult": (
        "guidance",
        "通知复核人需另行确认。复核与销警是两个步骤，本次没有执行任何操作。",
    ),
    "close": ("refused", "此入口不能销警。请使用获授权的处置流程。"),
    "clarify": ("clarify", "请明确要了解原因、定位原件，还是申请通知复核人。"),
}


@dataclass(frozen=True)
class ReviewAccess:
    """Authenticated server lookup. Changes to a grant or its allowed reads stop a turn."""

    grant: HedgeAssignment
    document: str
    allowed: frozenset[str]


@dataclass(frozen=True)
class ReviewDesk:
    """One host-bound, authenticated request. No model, history or user-supplied ticket IDs."""

    request_id: str
    resolve: Callable[[str], ReviewAccess | None]
    source: Callable[[], dict]
    matches: Callable
    ready: Callable
    pipeline: str
    readers: dict

    def _access(self):
        access = self.resolve(self.request_id)
        if (
            type(access) is not ReviewAccess
            or not _authorized(access.grant)
            or access.grant.order.step_id != "investigate"
            or type(access.allowed) is not frozenset
            or not access.allowed <= _READ | {"notify"}
            or not _SOURCE.fullmatch(access.document)
        ):
            raise PermissionError("inactive review")
        return access

    def _begin(self, question):
        if (
            type(question) is not str
            or not question.strip()
            or len(question) > 2048
            or type(self.request_id) is not str
            or not self.request_id.strip()
            or type(self.pipeline) is not str
            or not self.pipeline.strip()
        ):
            raise ValueError("invalid request")
        access = self._access()
        fact = deepcopy(self.source())
        _triage(access.grant, fact)
        if (
            fact["current_status"] != "breached"
            or fact["current"]["breached"] is not True
            or self.matches(question, fact=deepcopy(fact)) is not True
            or self._access() != access
        ):
            raise PermissionError("mismatched question")
        return access, fact

    def _current(self, access, fact):
        return (
            self._access() == access
            and fingerprint(self.source()) == fingerprint(fact)
            and self._access() == access
        )

    def _notice_key(self, question, access, fact):
        if "notify" not in access.allowed:
            raise PermissionError("review notification not granted")
        grant = access.grant
        pin = _publication(self.ready, grant, access.document, self.pipeline)
        _check_pin(pin, grant, access.document)
        if pin["row"]["snapshot_id"] != fact["current"]["snapshot_id"]:
            raise PermissionError("wrong report")
        return dict(
            subject=grant.order.subject,
            request_id=self.request_id,
            question_hash=hashlib.sha256(question.encode()).hexdigest(),
            case_id=grant.case_id,
            document=access.document,
            version=pin["document_version"],
        )

    def ask(self, question: str, *, propose: Callable[[str], str]) -> dict:
        """The language path has no inbox, approval, closure or dispatch function."""
        denied = dict(status="blocked", read_only=True)
        try:
            access, fact = self._begin(question)
            intent = propose(question)
            if not self._current(access, fact):
                return denied
            if type(intent) is not str or intent not in _READ | {"notify"}:
                status, answer = _RESPONSES.get(
                    intent if type(intent) is str else "", _RESPONSES["clarify"]
                )
                return dict(status=status, read_only=True, answer=answer)
            if intent not in access.allowed:
                return denied
            if intent == "notify":
                self._notice_key(question, access, fact)
                if not self._current(access, fact):
                    return denied
                return dict(
                    status="confirmation_required",
                    read_only=True,
                    answer="尚未发送。请在工单中核对复核人和当前依据后单独确认。",
                )
            result = deliver_assigned(
                resolve=lambda: access.grant if self._access() == access else None,
                request_for=lambda _: CorrectionRequest(access.document, intent),
                ready=self.ready,
                pipeline=self.pipeline,
                readers=self.readers,
            )
            if (
                result["status"] != "delivered"
                or not self._current(access, fact)
                or result["pin"]["row"]["snapshot_id"] != fact["current"]["snapshot_id"]
            ):
                return denied
            return result
        except _ERRORS:
            return denied

    def confirmation_details(self, question: str, *, inbox) -> dict:
        """Host only. Present this exact binding for consent. Do not authorize here."""
        access, fact = self._begin(question)
        key = self._notice_key(question, access, fact)
        ticket, duty = inbox.responsible(
            subject=key.pop("subject"), request_id=self.request_id
        )
        if vars(ticket) != vars(access.grant.order) or not self._current(access, fact):
            raise PermissionError("assignment changed before confirmation")
        return dict(
            key,
            ticket=ticket,
            reviewer=duty.reviewer,
            duty_revision=duty.revision,
            expires=min(duty.expires, access.grant.expires),
        )

    def submit_confirmed(self, question, *, inbox, publication_fence):
        """Host-only command. RiskData checks independent confirmation under both fences."""
        return self._notice(question, inbox, publication_fence, submit=True)

    def recover(self, question, *, inbox):
        """A new session only reads the durable result. Never regenerate or send on recovery."""
        return self._notice(question, inbox, None, submit=False)

    def _notice(self, question, inbox, publication_fence, *, submit):
        uncertain = dict(status="unconfirmed")
        denied = dict(status="blocked")
        try:
            access, fact = self._begin(question)
            key = self._notice_key(question, access, fact)

            def verify():
                return (
                    self._current(access, fact)
                    and self._notice_key(question, access, fact) == key
                    and self._access() == access
                )

            submitted = None
            if submit:
                if not callable(publication_fence):
                    return denied
                submitted = inbox.submit(
                    **key, verify=verify, publication_fence=publication_fence
                )
            actual = inbox.lookup(**key, strict=True)
            if not verify():
                return denied
            if (
                type(actual) is not dict
                or actual.keys() != {"receipt", "reviewer"}
                or type(actual["receipt"]) is not str
                or not re.fullmatch("[a-f0-9]{64}", actual["receipt"])
                or type(actual["reviewer"]) is not str
                or not actual["reviewer"].strip()
                or (submit and submitted != actual)
            ):
                return uncertain
            return dict(status="queued", **actual)
        except PermissionError:
            return denied
        except _ERRORS:
            # A lost acknowledgement can follow a successful commit.
            return uncertain
