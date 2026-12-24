"""Separate the current filing from a decision explicitly reserved for later.

Only the question/decision checks use this view. All prohibitions, external
dependencies, actor checks and authorization gates keep the original text.
"""
from dataclasses import dataclass
import re

_BOUNDARY = re.compile(r"[，,。；;]")
_RESERVATION = re.compile(
    r"(?:再决定|再确定|另行决定|另行确定|以后再说|另作决定|再作决定|"
    r"(?:由我|我来|我会|本人|操作员)(?:自行|再|另行)?(?:决定|确定|判断))"
)
_DECISION = re.compile(
    r"(?:是否|要不要|如何|怎么|后续|下一步|再决定|另行决定)"
)
# Never hide a question to the assistant or a new order in a deferred clause.
_NEW_MANDATE = re.compile(
    r"请|麻烦|帮忙|代我|由你|由系统|替我|务必|报批|递交|提交|送审|批准后立即|"
    r"能否|可否|请问|咨询|请教|告诉|如何申请|是否申请|[吗?？]|代办|立即|由他|你来"
)


@dataclass(frozen=True)
class FilingScope:
    current: str
    deferred: bool

    @classmethod
    def parse(cls, text: str, submit: re.Pattern):
        """A trailing decision can never supply the filing evidence itself."""
        handoff = submit.search(text)
        if not handoff:
            return cls(text, False)
        # Require a separate, final clause. Nothing earlier in the mandate
        # may be suppressed, including qualifications before the filing.
        body = text.rstrip("。；;")
        cut = max((m.start() for m in _BOUNDARY.finditer(body)), default=-1)
        if cut < handoff.end():
            return cls(text, False)
        tail = body[cut + 1:]
        if (_RESERVATION.search(tail) and _DECISION.search(tail)
                and not _NEW_MANDATE.search(tail) and not submit.search(tail)):
            return cls(body[:cut], True)
        return cls(text, False)


# The recipient and review step must both be explicit. An order to forward
# information or a mention of a recipient does not create a filing.
_REVIEWER = (
    r"(?:当班|值班|在岗)?(?:风控|风险)?"
    r"(?:主管|经理|负责人|审批人|风控|合规|复核|审批)(?:负责人|岗|人员|部门|部)?"
)
REVIEW_ROUTE = re.compile(
    r"(?:递交|呈交|送交|转交|交|递|送)(?:给|至|到|由)?" + _REVIEWER
    + r"(?:进行|办理)?(?:复核|审批|审核|批准|核准)(?=[，,。；;]|$)"
)


# Delivery of the result to the authenticated caller is distinct from
# entrusting the operation to somebody. Do not strip a prefix of an object,
# partial actor, external addressee, condition or second command.
_RETURN_TO_CALLER = re.compile(
    r"(?:再|随后|并|然后|最后|完成后|办完后|办妥后)?(?:请)?(?:将|把)?"
    r"(?:本次|该笔|本笔)?(?:办理|执行|业务|操作|处理|入库|登记|写入)?(?:的)?"
    r"(?:回执|回单|凭证|确认单|结果|编号|流水号|受理号)"
    r"(?:原样|直接)?(?:交给|交还给|发给|返回给|送给|转交给|提供给)(?:我|本人)"
)


_RESULT_TRANSFER = re.compile(
    r"(?:回执|回单|凭证|确认单|流水号|受理号|办理结果|执行结果)"
    r"(?:原样|直接)?(?:交给|交还给|发给|返回给|送给|转交给|提供给)"
)


def execution_principals(text: str, *, resume: bool) -> str | None:
    """View for actor checks only. Never remove the sole action or grant authority."""
    clauses = _BOUNDARY.split(text)
    for i, clause in enumerate(clauses):
        if i and _RETURN_TO_CALLER.fullmatch(clause):
            clauses[i] = ""
        elif _RESULT_TRANSFER.search(clause):
            # This service only returns the receipt to the caller. Never
            # silently assume authority for a further distribution request.
            return None
    visible = "，".join(clauses)
    return visible if resume else REVIEW_ROUTE.sub("", visible)


def requests_review(text: str) -> bool:
    """Classify the next step of an already verified execution mandate only."""
    return bool(REVIEW_ROUTE.search(text) or re.search(
        r"(?:先|需|经|请|须|完成|通过|取得|获得|征得|报送)(?:向|由)?"
        + _REVIEWER + r"(?:的)?(?:同意|许可|核准|审批|审核|批准|确认|授权)", text
    ))
