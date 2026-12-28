"""申请流程图（§9）：走哪条路由代码决定，LLM 只负责分类兜底和写草稿。"""

from __future__ import annotations

import os

os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")      # langgraph 在导入时读取：只反序列化安全类型

from langgraph.checkpoint.base import BaseCheckpointSaver  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

from workflow import config  # noqa: E402
from workflow.apply.nodes import ApplyState, Nodes, needs_draft  # noqa: E402


def after_plan(state: ApplyState) -> str:
    if state["pending"]:
        return "ask_user"
    return "draft" if needs_draft(state) else "review"


def after_check(state: ApplyState) -> str:
    return "draft" if needs_draft(state) else "review"         # 写满次数仍不通过的，带着标记进入审核


def after_fill(state: ApplyState) -> str:
    outcome = state["fill_outcome"]
    if outcome == "submitted":
        return END
    if outcome in ("rejected", "blocked"):
        return outcome
    if outcome == "form_changed":
        return "classify" if state["form_changed_count"] <= config.FORM_CHANGES_ALLOWED else "blocked"
    return "review"                                            # 未提交


def build(nodes: Nodes, checkpointer: BaseCheckpointSaver):
    builder = StateGraph(ApplyState)
    for name in ("precheck", "open_and_parse", "classify", "plan", "ask_user", "draft", "check", "review", "pre_fill_check", "fill",
                 "blocked", "rejected"):
        builder.add_node(name, getattr(nodes, name))
    builder.add_edge(START, "precheck")
    builder.add_conditional_edges("precheck", lambda s: END if s["status"] == "already_applied" else "open_and_parse", ["open_and_parse", END])
    builder.add_conditional_edges("open_and_parse", lambda s: {"blocked": "blocked", "closed": END}.get(s["status"], "classify"),
                                  ["blocked", "classify", END])
    builder.add_edge("classify", "plan")
    builder.add_conditional_edges("plan", after_plan, ["ask_user", "draft", "review"])
    builder.add_edge("ask_user", "plan")
    builder.add_edge("draft", "check")
    builder.add_conditional_edges("check", after_check, ["draft", "review"])
    builder.add_conditional_edges("review", lambda s: END if s["review"]["action"] == "abandon" else "pre_fill_check", ["pre_fill_check", END])
    builder.add_conditional_edges("pre_fill_check", lambda s: END if s["status"] in ("closed", "already_applied") else "fill", ["fill", END])
    builder.add_conditional_edges("fill", after_fill, ["classify", "review", "blocked", "rejected", END])
    builder.add_edge("blocked", END)
    builder.add_edge("rejected", END)
    return builder.compile(checkpointer=checkpointer)
