"""本机界面（§12）。启动：python -m streamlit run app/main.py"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for folder in (ROOT, ROOT / "app"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import streamlit as st  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

import common  # noqa: E402
from workflow.apply import queue  # noqa: E402

load_dotenv(ROOT / ".env")
st.set_page_config(page_title="实习申请", layout="wide")
conn = common.connection()
waiting = queue.counts(conn)
page = st.navigation([st.Page("ranking.py", title="今日排名", default=True),
                      st.Page("labeling.py", title="标注"),
                      st.Page("review.py", title=common.badge("审核队列", waiting.get("waiting_review", 0) + waiting.get("interrupted", 0))),
                      st.Page("questions.py", title=common.badge("待回答问题", waiting.get("waiting_answer", 0))),
                      st.Page("manual.py", title="手动投递清单"),
                      st.Page("experience.py", title="经历库"),
                      st.Page("library.py", title="答案库")])
common.auto_fetch()
common.weekly_backup()
common.sidebar(conn)
page.run()
