"""Classify the scope of an instruction without assigning identity or permission."""

import re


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


def resumes_pending_alert(instruction: str) -> bool:
    """Use the same operation boundary as the host, with explicit prior state.

    This only disambiguates labels of governed actions. Authorization and the
    original command must still be found independently by the host.
    """
    text = "".join(instruction.split())
    if not text or requested_goal(text) != "resume":
        return False
    if re.search(
        r"新建|另建|新开|另起|新的|新告警|重建|重新创建|演示|假如|举例|分析|解释|说明如何",
        text,
    ):
        return False
    return bool(
        re.search(
            r"恢复.{0,16}(?:挂起|暂停|中断|待处理|待审|原单|原有|未完成|搁置)"
            r".{0,16}(?:告警|预警|警报)|"
            r"恢复.{0,16}(?:告警|预警|警报).{0,12}(?:挂起|暂停|中断|待处理|待审|原单|未完成|搁置)",
            text,
        )
    )
