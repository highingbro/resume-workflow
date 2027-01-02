"""审核队列（§12）：逐份看填表计划，改开放题、换预设，批准或放弃；填写时的提醒，提交后的确认。

个人资料和预设的值从本机 profile.yaml 读出来显示，不经过云端。
"""

from pathlib import Path

import streamlit as st

import common
import drafts
from common import PLATFORMS, plain
from workflow import config
from workflow.apply import drafting, options, private, queue
from workflow.apply.classify import question_norm
from workflow.apply.profile import Profile, ProfileError, save_custom

STATUS = {"submitted": "已提交", "abandoned": "已放弃", "blocked": "被拦截，转到手动投递清单", "closed": "岗位已关闭",
          "rejected": "平台拒收，转到手动投递清单"}
SOURCE = {"profile": "个人资料", "preset": "预设"}
BUSY = ("queued", "running", "answered", "reviewed")
NOTHING = "（留空，我在浏览器里填）"

conn = common.connection()


def name(run: dict) -> str:
    return f"**{plain(run['company'])}**　[{plain(run['title'])}](<{run['url']}>)"


# ---------- 正在处理 ----------

def on_marked(run_id: str) -> None:
    queue.mark_submitted(conn, run_id)


def progress(before: dict[str, int]) -> None:
    """每隔几秒刷新一次。有一份处理完了就刷新整页；正在审核时不自动刷新，免得页面跳动。"""
    counts = queue.counts(conn)
    if {k: v for k, v in counts.items() if k not in BUSY} != {k: v for k, v in before.items() if k not in BUSY}:
        if "review" not in st.session_state or st.button("有申请处理完了，点这里刷新", key="refresh-review"):
            st.rerun(scope="app")
    waiting = counts.get("queued", 0) + counts.get("answered", 0) + counts.get("reviewed", 0)
    if waiting and not queue.online(conn):
        st.warning(f"有 {waiting} 份在排队，但 worker 没有运行。在终端运行：.venv\\Scripts\\python -m workflow.worker")
    elif waiting:
        st.caption(f"排队 {waiting} 份")
    for run in queue.runs(conn, "running"):
        with st.container(border=True):
            st.markdown(f"正在处理　{name(run)}")
            if run["attention"]:
                st.info(run["attention"])
                if run["user_marked_submitted_at"]:
                    st.caption("已记下，等 worker 确认")
                else:
                    st.button("我已经提交了", key=f"sent-{run['id']}", on_click=on_marked, args=(run["id"],),
                              help="看到确认页会自动记为已提交，不用点。确认页没有被认出来时才用这个按钮")


# ---------- 中断的 ----------

def on_interrupted(run_id: str, submitted: bool) -> None:
    (queue.confirm_submitted if submitted else queue.retry_fill)(conn, run_id)


def interrupted(run: dict) -> None:
    with st.container(border=True):
        st.markdown(name(run))
        why = f"{plain(run['attention'])}。" if run["attention"] else "上次填写中断，"
        st.markdown(f"{why}你点过提交吗？不确定的话，先查一下邮箱里有没有确认邮件。")
        with st.container(horizontal=True):
            st.button("点过，已提交", key=f"yes-{run['id']}", on_click=on_interrupted, args=(run["id"], True))
            st.button("没点过，重新填", key=f"no-{run['id']}", on_click=on_interrupted, args=(run["id"], False))


# ---------- 审核一份 ----------

def on_open(run_id: str) -> None:
    queue.open_review(conn, run_id)
    st.session_state["review"] = {"run_id": run_id, "rows": None}


def on_close() -> None:
    st.session_state.pop("review", None)


def shown(profile: Profile, ref: str | None) -> str:
    if ref is None:
        return NOTHING
    return f"{profile.value(ref) or '（没有值）'}　·　{SOURCE[ref.split('.')[0]]} {ref.split('.', 1)[1]}"


def choose_ref(row: dict, profile: Profile, key: str) -> str | None:
    """只能换成另一个引用；要改值就去改 profile.yaml。"""
    if row["type"] == "file":
        choices = profile.refs("profile.resumes") if row["ref"] and row["ref"].startswith("profile.resumes") else [row["ref"]]
    else:
        choices = profile.refs("preset") + [r for r in profile.refs("profile") if not r.startswith("profile.resumes.")]
    choices = [None] + ([row["ref"]] if row["ref"] and row["ref"] not in choices else []) + [r for r in choices if r]
    ref = st.selectbox(row["label"], choices, choices.index(row["ref"]), format_func=lambda r: shown(profile, r), key=key, label_visibility="collapsed")
    if row["suggested"] and ref == row["ref"]:
        st.caption(":orange[这个预设是 LLM 建议的，请核对]")
    if ref and row["type"] == "file" and not Path(profile.value(ref) or "").is_file():
        st.caption(":red[本机找不到这个文件，填表时会空着。请改 profile.yaml 里的路径，或者把文件放回去]")
    if ref and row["options"] and row["type"] != "file":
        wanted = profile.value(ref) or ""
        found = [options.match(v, row["options"]) for v in (wanted.split("\n") if row["multi"] else [wanted])]
        st.caption(f"表单里会选：{plain('、'.join(found))}" if None not in found else ":orange[表单的选项里没有对应的，要在浏览器里自己选]")
    return ref


def edit_text(row: dict, key: str) -> str:
    """答案库里的回答。选择题只能选表单上有的选项。"""
    text = row["text"] or ""
    if row["options"] and not row["multi"]:
        current = options.match(text, row["options"])
        chosen = st.selectbox(row["label"], row["options"], row["options"].index(current) if current else None, key=key, label_visibility="collapsed",
                              placeholder="答案库里的回答不在选项里，请重新选")
        return text if chosen == current else chosen or ""
    if row["options"]:
        current = [c for c in (options.match(v, row["options"]) for v in text.split("\n")) if c]
        chosen = st.multiselect(row["label"], row["options"], current, key=key, label_visibility="collapsed")
        return text if chosen == current else "\n".join(chosen)
    if row["type"] == "text" and "\n" not in text:
        return st.text_input(row["label"], text, key=key, label_visibility="collapsed")
    return st.text_area(row["label"], text, key=key, height="content", label_visibility="collapsed")


def title(row: dict) -> str:
    return f"**{plain(row['label'])}**" + ("" if row["required"] else "　:gray[选填]")


def review(run: dict) -> None:
    opened = st.session_state["review"]
    if opened["rows"] is None:
        opened["rows"] = queue.rows(conn, queue.load_state(conn, run["id"]), profile)
    rows, edits, presets = opened["rows"], {}, {}
    questions = [r for r in rows if r["kind"] == "draft"]
    if questions:
        st.subheader("开放题")
    for row in questions:
        key = f"text-{run['id']}-{row['field_id']}"
        st.markdown(title(row))
        left, right = st.columns(2)
        with left:
            text = st.text_area("会填进去的文字", row["text"] or "", key=key, height=220)
            limit = f" / {row['max_chars']}" if row["max_chars"] else ""
            stated = drafting.stated_limit(row["label"])
            words = f"　{len(text.split())} / {stated[0]} 个词" if stated and stated[1] == "words" else ""
            st.caption(f"{len(text)}{limit} 字符{words}" + ("" if text.strip() else "　会留空"))
        with right:
            if row["draft"]:
                st.caption("草稿和出处" if row["draft"]["check_passed"] else ":red[草稿没有通过出处校验，标红的句子请核对或改掉]")
                drafts.show(row["draft"])
            else:
                st.caption("没有草稿（LLM 用不了，或者你清空过）。要填就自己写")
        if text != (row["text"] or ""):
            edits[row["field_id"]] = text.strip()

    st.subheader("其他字段")
    st.caption("值是从本机 profile.yaml 读的，没有上传。值不对就去改 local/profile.yaml，改完刷新页面；来源不对可以在这里换。")
    for row in (r for r in rows if r["kind"] in ("ref", "text")):
        key = f"field-{run['id']}-{row['field_id']}"
        left, right = st.columns([2, 3], vertical_alignment="center")
        left.markdown(title(row))
        with right:
            if row["kind"] == "ref":
                if (ref := choose_ref(row, profile, key)) != row["ref"]:
                    presets[row["field_id"]] = ref
            else:
                text = edit_text(row, key)
                st.caption("来自答案库")
                if text != (row["text"] or ""):
                    edits[row["field_id"]] = text.strip()
    if empty := [r for r in rows if r["kind"] == "empty"]:
        must = [r["label"] for r in empty if r["required"]]
        if must:
            st.warning(f"这些必填项要你在浏览器里自己填：{'、'.join(must)}")
        if rest := [plain(r["label"]) for r in empty if not r["required"]]:
            st.caption(f"会留空的选填项：{'、'.join(rest)}")

    with st.container(horizontal=True):
        if st.button("批准", type="primary", key="approve", help="worker 会打开浏览器填好，停在提交按钮前，由你检查后自己点提交"):
            try:
                keep_private(run, rows, edits, presets)
            except ProfileError as exc:
                st.error(f"改的文字里有个人资料，但没能写进 local/profile.yaml：{exc}")
                return
            finish(queue.approve(conn, run["id"], edits, presets), "已批准，worker 会打开浏览器填写")
        if st.button("放弃这份申请", key="abandon"):
            finish(queue.abandon(conn, run["id"]), "已放弃")
        st.button("先不审", key="close", on_click=on_close)


def keep_private(run: dict, rows: list[dict], edits: dict[str, str], presets: dict[str, str | None]) -> None:
    """改的文字里写了姓名、邮箱这类的，只存进本机 profile.yaml，数据库里只留引用。"""
    labels = {r["field_id"]: r["label"] for r in rows}
    for field_id in [f for f, text in edits.items() if private.contains(text, profile)]:
        presets[field_id] = save_custom(question_norm(labels[field_id], run["company"]), edits.pop(field_id))


def finish(done: bool, message: str) -> None:
    st.session_state["review-message"] = message if done else "这份申请的状态已经变了，没有写入"
    on_close()
    st.rerun()


# ---------- 页面 ----------

st.title("审核队列")
if message := st.session_state.pop("review-message", None):
    st.toast(message)
try:
    profile = Profile.load()
except ProfileError as exc:
    st.error(f"读不了 local/profile.yaml：{exc}")
    st.stop()

now = queue.counts(conn)
busy = any(now.get(s) for s in BUSY)
st.fragment(progress, run_every=config.POLL_SECONDS if busy else None)(now)
for run in queue.runs(conn, "interrupted"):
    interrupted(run)

waiting = queue.runs(conn, "waiting_review")
opened = st.session_state.get("review")
current = next((r for r in waiting if opened and r["id"] == opened["run_id"]), None)
if not waiting:
    st.info("没有等你审核的申请。在「今日排名」点要投，再启动 worker，这里就会出现填表计划。")
for run in waiting:
    with st.container(border=True):
        left, right = st.columns([4, 2], vertical_alignment="center")
        left.markdown(name(run))
        left.caption(PLATFORMS[run["platform"]])
        with right.container(horizontal=True, horizontal_alignment="right"):
            if run["fill_started_at"]:
                st.button("其实已经提交了", key=f"sent-{run['id']}", on_click=queue.confirm_submitted, args=(conn, run["id"]))
            if run is not current:
                st.button("审核", key=f"open-{run['id']}", type="primary", on_click=on_open, args=(run["id"],))
        if run["attention"]:
            st.warning(run["attention"])
        if not run["is_active"]:
            st.warning("这个岗位可能已经关闭了")
        if run is current:
            review(run)

if failed := queue.runs(conn, "failed"):
    st.subheader("出错的")
    for run in failed:
        left, right = st.columns([4, 2], vertical_alignment="center")
        left.markdown(name(run) + (f"  \n:gray[{plain(run['error'])}]" if run["error"] else ""))
        with right.container(horizontal=True, horizontal_alignment="right"):
            st.button("重新排队", key=f"requeue-{run['id']}", on_click=queue.requeue, args=(conn, run["id"]))
            st.button("改成自己投", key=f"manual-{run['id']}", on_click=queue.to_manual, args=(conn, run["id"]))

if finished := queue.ended(conn):
    with st.expander("最近结束的"):
        for run in finished:
            left, right = st.columns([5, 1], vertical_alignment="center")
            left.markdown(f"{STATUS[run['status']]}　{name(run)}" + (f"  \n:gray[{plain(run['error'])}]" if run["error"] else ""))
            if run["status"] == "abandoned":
                right.button("重新排队", key=f"requeue-{run['id']}", on_click=queue.requeue, args=(conn, run["id"]))
