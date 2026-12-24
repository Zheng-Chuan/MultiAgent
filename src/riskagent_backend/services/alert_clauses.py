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
    r"(?:本班|当班|本次|当前)?(?:值班|在岗)?(?:风控|风险)?"
    r"(?:主管|经理|负责人|审批人|风控|合规|复核|审批)(?:负责人|岗|人员|部门|部)?"
)
REVIEW_ROUTE = re.compile(
    r"(?:递交|呈交|送交|转交|交|递|送)(?:给|至|到|由)?" + _REVIEWER
    + r"(?:进行|办理)?(?:复核|审批|审核|批准|核准)(?:并?批准)?(?=[，,。；;]|$)"
)


# Only suppress the transfer of a concrete artifact to the authenticated
# caller. Surrounding words are still checked for actors and conditions.
_RESULT_TRANSFER = re.compile(
    r"(?:办理|执行|业务|操作|处理|入库|登记|写入)?(?:的)?"
    r"(?:回执|回单|凭证|确认单|结果|编号|流水号|受理号)"
    r"(?:原样|直接)?(?:转交给|交还给|交给|发给|返回给|送给|提供给)"
)
_CALLER = re.compile(r"(?:我本人|我自己|本人|我)(?=[，,。；;]|$)")
_AFTER_ACTION = re.compile(
    r"(?:这一步|这项工作|工作|操作|环节)?(?:由|留给|交给|交由|归)"
    r"(?:我本人|我|本人|他|她|他人|其他人|同事|人工|"
    r"[\u4e00-\u9fff]{1,8}(?:岗|部|团队|专员|人员|操作员|同事))"
    r"(?:来|自行)?(?:负责|办理|完成|执行|处理)?(?=[，,。；;]|$)"
)


def delegated_after_action(text: str, end: int) -> bool:
    """Check the grammatical subject following an operation, excluding the agent."""
    match = _AFTER_ACTION.match(text, end)
    return bool(match and not re.search(r"你|您|系统|助手|一起|共同|协同", match.group()))


def execution_principals(text: str, *, resume: bool) -> str | None:
    """An actor view only. No change to the original quote or risk evidence."""
    start = 0
    parts = []
    for transfer in _RESULT_TRANSFER.finditer(text):
        caller = _CALLER.match(text, transfer.end())
        if not caller:
            return None
        parts.append(text[start:transfer.start()])
        start = caller.end()
    parts.append(text[start:])
    visible = "".join(parts)
    return visible if resume else REVIEW_ROUTE.sub("", visible)


def requests_review(text: str) -> bool:
    """Classify the next step of an already verified execution mandate only."""
    return bool(REVIEW_ROUTE.search(text) or re.search(
        r"(?:先|需|经|请|须|完成|通过|取得|获得|征得|报送)(?:向|由)?"
        + _REVIEWER + r"(?:的)?(?:同意|许可|核准|审批|审核|批准|确认|授权)", text
    ))
