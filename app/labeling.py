"""标注（§12）：随机抽岗位，一次一个，给排序模型攒训练数据。按钮的效果和排名页一样。

不显示分数：先看到分数会跟着它判断，标出来的就不是自己的想法了。
"""

import threading

import streamlit as st
from psycopg.rows import dict_row

import common
import jobcard
from workflow import config, db, label
from workflow.rag import cards


@st.cache_resource
def _preparing() -> dict:
    """整个界面共用：正在补做抽取的线程，和上次没准备好的原因。"""
    return {}


def _prepare(state: dict, job_ids: list[int]) -> None:
    try:
        with db.connect(autocommit=True) as own:          # 不和界面共用连接，否则点按钮要等抽取完
            state["problem"] = label.prepare(own, job_ids)
    except Exception as exc:  # noqa: BLE001  线程里的错误要让页面显示出来；只写类型，正文可能带连接信息
        state["problem"] = f"没有准备好（{type(exc).__name__}）"


def start(job_ids: list[int]) -> None:
    state["thread"] = threading.Thread(target=_prepare, args=(state, job_ids), daemon=True)
    state["thread"].start()


conn = common.connection()
state = _preparing()

st.html(jobcard.STYLE)
st.title("标注")
counts = label.counts(conn)
st.progress(min(1.0, counts.total() / config.LABEL_TARGET),
            text=f"已标 {counts.total()} / {config.LABEL_TARGET}　（排名页 {counts['top']}，随机 {counts['random']}，两边各一半左右最好）")
st.caption("随机抽的岗位，不少会不太匹配，按真实想法点就行。这里不显示分数，免得影响判断。「要投」和排名页一样会进投递清单。")
jobcard.recent(conn, 1, "random")

applied = jobcard.load_applied()
queue = label.upcoming(conn, applied)
ready = [job["id"] for job in queue if job["ready"]]
waiting = [job["id"] for job in queue if not job["ready"]]
if waiting and not state.get("problem") and not ("thread" in state and state["thread"].is_alive()):
    start(waiting if ready else waiting[:1])              # 一个都没有时先准备一个，尽快显示

if ready:
    job = conn.cursor(row_factory=dict_row).execute(f"select {jobcard.COLUMNS} from jobs where id = %s", (ready[0],)).fetchone()
    text = conn.execute("select cleaned_text from jd_documents where jd_hash = %s", (job["jd_hash"],)).fetchone()[0]
    with st.container(border=True):
        left, right = st.columns([7, 3], vertical_alignment="center")
        with left:
            jobcard.header(job, applied, show_score=False)
        with right:
            jobcard.buttons(conn, job["id"], "random")
        jobcard.details(job, text, {c.id: c.title for c in cards.load_all(conn)})
elif not waiting:
    st.info("没有可以标的岗位了，等下一次岗位发现。")
elif state.get("problem"):
    st.error(state["problem"])
    st.button("再试一次", key="retry", on_click=state.pop, args=("problem", None))
else:
    with st.spinner("正在读这份 JD 的要求，要几秒…"):
        state["thread"].join()
    st.rerun()
