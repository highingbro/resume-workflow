"""全局配置。密钥和连接串只从环境变量读；这里只放不是秘密的常量。

数值都是初值，等实测后再调。
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
LOCAL_DIR = BASE_DIR / "local"
PROMPT_DIR = BASE_DIR / "prompts"
EXTRACT_PROMPT_PATH = PROMPT_DIR / "extract_jd.md"
TAXONOMY_PATH = DATA_DIR / "skill_taxonomy.yaml"


def _read_setting(name: str, default: str) -> str:
    """环境变量优先，其次 .env，都没有或是空的就用默认值。

    config 在各入口调用 load_dotenv 之前就被导入，所以这里要自己读 .env。只取要的这一项，不写进 os.environ：
    否则跑测试时也会带上真实的 key 和连接串。
    """
    value = os.environ.get(name)
    if not value:
        try:
            from dotenv import dotenv_values      # 本机才有；Actions 上只用环境变量
            value = dotenv_values(BASE_DIR / ".env").get(name)
        except ImportError:
            pass
    return value or default


PROFILE_PATH = BASE_DIR / _read_setting("PROFILE_PATH", "local/profile.yaml")

# ---------- LLM（阿里云百炼，只用免费额度）----------
LLM_BASE_URL = _read_setting("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
LLM_MODEL = _read_setting("LLM_MODEL", "")   # 换模型由用户手动改；没有默认值，没设就不调 LLM，免得悄悄花另一个模型的额度
LLM_TOKEN_CAP = 1_000_000      # 每个模型的免费额度上限，用量按模型分开记在 llm_usage 表
LLM_TOKEN_MARGIN = 5_000       # 剩余不足这么多就不再发起新调用，单次调用的用量事先不知道
LLM_TIMEOUT = 120
MAX_RETRIES = 1                # 网络请求、LLM 调用、Pydantic 校验失败，一律最多重试 1 次
LLM_THINKING = False           # 百炼的 enable_thinking。DeepSeek-V4 系列默认开，看不见的思考也计入额度，抽取用不着
LLM_JSON_MODE = False          # response_format=json_object；实测 deepseek-v4.1-flash 支持；不开也没出过格式错，换到不支持的模型会整步停掉，所以不开
LLM_TOP_K = 30                 # 只给粗排前这么多名的 JD 做抽取；每份约 1,800 token，100 万 token 约够 550 份
UNREAD_BACKLOG = 300           # 没读的 JD 超过这么多时名次还会大变，只抽取界面上要显示的 DISPLAY_TOP_N 份

# ---------- Embedding（本机计算，不用百炼）----------
EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384
EMBED_MAX_TOKENS = 512         # 模型单段输入上限，JD 切块不能超过

# ---------- 岗位发现（§6、§8）----------
TIME_BUDGET_MIN = 35           # 单次 discover 运行上限；Actions job 超时是 45
BAD_RATIO = 0.2                # listings.json 坏记录超过这个比例才判定格式变了
MIN_INTERVAL = 1.0             # 同一 host 两次请求的最小间隔（秒）
BROWSER_CONCURRENCY = 5        # 本机补抓时同时打开几个网站；同一网站始终一个接一个
LOCAL_FETCH_BUDGET_MIN = 15    # 单次本机补抓的时间上限
LOCAL_FETCH_ATTEMPTS = 3       # 一个岗位最多补抓几次；用完后只能手动粘贴 JD
LOCAL_FETCH_GAP_HOURS = 12     # 两次补抓至少间隔这么久：每次打开界面都会补抓，网站故障当天多半好不了
MAX_JD_CHARS = 8_000           # 认不出段落标题时，保留全文的截断长度
COURSE_WEIGHT = 0.5            # 课程卡片打的折扣：只在课程里用过的技能、只和课程像的职责，都按这个比例算
MAX_AGE_DAYS = 60              # 发布超过这么多天的岗位不看：不读 JD、不抽取、不显示。手动添加的除外
RECENCY_TAU_DAYS = 30          # recency = exp(-发布天数 / τ)：刚发布 1，一个月 0.37，两个月 0.14
ROUGH_RECENCY_WEIGHT = 0.2     # 选哪些 JD 去抽取时新鲜度占的比重，其余是粗排分

# ---------- 界面（§12）----------
DISPLAY_TOP_N = 10
MAX_PER_COMPANY = 5            # 同一公司最多占几个名额，已标「要投」的也算；排名页和 LLM 抽取都按它选
LABEL_TARGET = 100             # 标注够这么多条才训练排序模型，不够时用手工权重
LABEL_AHEAD = 5                # 标注页提前抽取接下来几份 JD 的要求，标的时候不用等
TRACKER_DB_PATH = _read_setting("TRACKER_DB_PATH", "")     # 只读查重用；没填就不查重，界面上会提示
