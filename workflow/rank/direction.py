"""岗位方向的偏好：分数乘上方向的权重（求职条件 direction_weights，不写在公开代码里）。

准确的方向来自 LLM 抽取。决定抽取哪些 JD 时还没有这个结果，只能按职位名和 JD 里的技能猜；
猜错的代价是多抽或少抽一份，最终分用的仍是 LLM 给的方向。
"""

from __future__ import annotations

import re

AI, ML, ANALYTICS, SCIENCE = "AI Engineering", "Machine Learning", "Data Analytics", "Data Science"
DATA_ENG, SOFTWARE, BACKEND, FRONTEND, OTHER = \
    "Data Engineering", "Software Engineering", "Backend", "Full-Stack / Frontend", "Other"


def _words(pattern: str) -> re.Pattern:
    return re.compile(rf"\b(?:{pattern})\b", re.I)


# 按顺序试，先中先得。AI 和 ML 都写了的（AI/ML、Machine Learning Engineer - LLM）算 ML：多半要训练模型
_TITLES = [
    (ML, _words(r"machine learning|ml|mle|deep learning|computer vision|perception|reinforcement learning|"
                r"(?:ai|applied|research) (?:scientist|science|research\w*)|research (?:engineer|intern\w*|scientist)|"
                r"(?:post|pre)-?training|speech|inference|multimodal|foundation models?|student researcher")),
    (DATA_ENG, _words(r"data (?:engineer\w*|platform|infrastructure|warehouse)|etl|analytics engineer\w*")),
    (AI, _words(r"ai|a\.i\.|genai|llms?|generative|agents?|agentic|nlp|prompt|copilot|chatbot")),
    (SCIENCE, _words(r"data scien\w+|decision scien\w+|quantitative|statistic\w*")),
    (ANALYTICS, _words(r"analytics?|analyst|business intelligence|bi|data (?:quality|integrity|governance|visualization)|"
                       r"insights?|reporting")),
    (FRONTEND, _words(r"full[- ]?stack|front[- ]?end|web|mobile|ios|android|ui")),
    (BACKEND, _words(r"back[- ]?end|api|cloud|infrastructure|devops|sre|site reliability")),
    (SOFTWARE, _words(r"software|developer|development|programmer|swe|sde|firmware|embedded|systems?|cyber\w*|security|qa|test")),
]


def guess(title: str, skills: list[str]) -> str:
    """猜不出来时看技能：提到大模型应用技术的算 AI，其余算 Other。"""
    for name, pattern in _TITLES:
        if pattern.search(title):
            return name
    return AI if len({"LLMs", "AI Agents", "RAG", "Prompt Engineering", "Generative AI"} & set(skills)) >= 2 else OTHER


def weight(weights: dict[str, float], direction: str) -> float:
    """没有设置偏好就都是 1；设置了但没列出这个方向，按最低的算。"""
    return weights.get(direction, min(weights.values())) if weights else 1.0
