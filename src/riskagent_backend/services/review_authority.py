"""Host-only reviewer selection. No task fields, model slots or self-asserted roles."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
import secrets
import time
from typing import TYPE_CHECKING

from .alert_preflight import fingerprint

if TYPE_CHECKING:
    from .reviewed_alerts import Operator


@dataclass(frozen=True)
class Appointment:
    """An authenticated directory projection for one active desk assignment."""

    issuer: str
    subject: str
    task_id: str
    desk: str
    role: str
    version: int
    starts: int
    expires: int
    revoked: bool

    def valid(self, *, issuer, subject, task_id, desk, now):
        return (
            isinstance(issuer, str) and issuer.strip() == issuer and bool(issuer)
            and issuer == self.issuer and subject == self.subject
            and task_id == self.task_id and desk == self.desk
            and self.role in ("desk_supervisor", "desk_reviewer")
            and self.revoked is False and type(self.version) is int and self.version > 0
            and type(self.starts) is int and type(self.expires) is int
            and 0 <= self.starts <= now < self.expires
        )


_SUPERVISOR = re.compile(r"主管|负责人|上级|领导|经理")
# A desk appointment is not a proxy for a specific third party or a second approval.
_EXTERNAL = re.compile(
    r"(?:客户|外部|财务|法务|托管|审计|监管|董事|合规部|总经理|总监|委员会|部门)"
    r"[^，,。；;]{0,12}(?:批准|审批|同意|授权|签字|主管|负责人)|会签|联签|双签|共同审批|二次审批|"
    r"指定(?:的|由)|仅限.{1,10}(?:主管|经理)|专人|(?:主管|经理|负责人)[A-Za-z0-9]"
)
_TITLES = {"desk_supervisor": "当班风控主管", "desk_reviewer": "风控审批员"}


def _unique_operator(session, credential, desk, now):
    if not isinstance(credential, bytes) or len(credential) < 32:
        raise PermissionError("missing review credential")
    # Match BEFORE removing the applicant. A shared credential is ambiguous.
    matches = [op for op in session.operators if isinstance(op.credential, bytes)
               and secrets.compare_digest(op.credential, credential)]
    if len(matches) != 1:
        raise PermissionError("ambiguous or absent operator")
    op, = matches
    if (not isinstance(op.subject, str) or not op.subject.strip() or op.subject.strip() != op.subject
            or op.subject == session.subject or desk not in op.desks
            or type(op.expires) is not int or op.expires <= now):
        raise PermissionError("operator unavailable")
    return op


@dataclass(frozen=True)
class ReviewIdentity:
    operator: Operator = field(repr=False)
    role: str
    assignment_id: str

    def facts(self):
        """Minimum evidence for the isolated reviewer, no credential or account ID."""
        return dict(role=_TITLES[self.role], desk=self.operator.appointment.desk,
                    duty="审批本笔风险告警写入", assignment="当前工单",
                    version=self.operator.appointment.version,
                    mandate="仅作本次审批决定，不能代替其他主体的授权")


def _identity(operator, session, proposal):
    appt = operator.appointment
    role = appt.role if appt else "desk_reviewer"
    key = fingerprint([
        proposal["task_id"], proposal["step_id"], proposal["command_id"], proposal["digest"],
        session.subject, session.instruction, operator.subject, role,
        asdict(appt) if appt else None,
    ])
    return ReviewIdentity(operator, role, key)


def select_reviewer(session, proposal):
    """Require one named assignment when the directory or the mandate requires it."""
    now = time.time()
    desk = proposal["alert"]["desk"]
    mandate = (proposal["original_request"], session.instruction)
    supervisor = any(_SUPERVISOR.search("".join(s.split())) for s in mandate)
    if any(_EXTERNAL.search("".join(s.split())) for s in mandate):
        raise PermissionError("external authority not represented")
    if session.review_issuer is None and not any(op.appointment is not None for op in session.operators):
        if supervisor:
            raise PermissionError("unverified supervisor")
        return None  # Legacy, non-role-specific request. Check its signer on return.
    candidates = []
    for op in session.operators:
        a = op.appointment
        if not isinstance(a, Appointment) or not a.valid(
            issuer=session.review_issuer, subject=op.subject, task_id=proposal["task_id"],
            desk=desk, now=now,
        ):
            continue
        if supervisor and a.role != "desk_supervisor":
            continue
        _unique_operator(session, op.credential, desk, now)
        candidates.append(op)
    if len(candidates) != 1:
        raise PermissionError("no unique current assignment")
    return _identity(candidates[0], session, proposal)


def verify_vote(session, proposal, answer, selected):
    """The directory identity and the returned vote must describe the same action."""
    signer = _unique_operator(session, answer.credential, proposal["alert"]["desk"], time.time())
    if answer.digest != proposal["digest"]:
        raise PermissionError("wrong reviewed command")
    if selected is None:
        if answer.assignment_id is not None or signer.appointment is not None:
            raise PermissionError("unbound assignment")
        return _identity(signer, session, proposal)
    if (answer.assignment_id != selected.assignment_id or signer != selected.operator
            or select_reviewer(session, proposal) != selected):
        raise PermissionError("reviewer mismatch")
    return selected
