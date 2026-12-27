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

load_dotenv(ROOT / ".env")
st.set_page_config(page_title="实习申请", layout="wide")
page = st.navigation([st.Page("ranking.py", title="今日排名", default=True),
                      st.Page("labeling.py", title="标注"),
                      st.Page("manual.py", title="手动投递清单"),
                      st.Page("experience.py", title="经历库")])
common.auto_fetch()
common.sidebar(common.connection())
page.run()
