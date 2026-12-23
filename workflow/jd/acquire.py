"""给一个岗位取 JD（§6「JD 读取」），只走公开接口，在 Actions 上运行。

三种情况，按顺序：
1. 列表里已经带了 JD（Ashby）：直接用；
2. 知道详情接口（从 Greenhouse 列表发现的岗位）：请求这个接口；
3. 其他：按链接认平台、调接口；认不出或读不到就抛 JobPageError，调用方标记为待本地抓取。

接口是按职位编号取的，返回的一定是这个岗位，所以只检查长度和「已关闭」字样，不比对职位名。
tracker 的 check 会比对职位名，那是为了防止用浏览器抓网页时把列表页、登录页存成 JD；
2026-12-14 试跑中它把 5 份接口读到的 JD 判为对不上（如 Engineer 和 Engineering），所以这里不用。
本机用浏览器补抓时仍用 fetch.check。
"""

from __future__ import annotations

import re

from workflow.jd import fetch
from workflow.jd.clean import html_to_text
from workflow.jd.fetch import JobGone, JobPage, JobPageError

# 「一直招到招满为止」说的是还在招；_GONE 会把里面的 position is filled 当成已关闭
_UNTIL_FILLED = re.compile(r"\b(?:until|once|when|after|if)\b[^.\n]{0,80}\b(?:filled|closed|removed)\b", re.I)


def says_gone(text: str) -> bool:
    return bool(fetch._GONE.search(_UNTIL_FILLED.sub(" ", text)))


def check_api_page(page: JobPage) -> JobPage:
    """fetch.check 去掉职位名比对。"""
    if len(page.text) < fetch.MIN_CHARS * 3 and says_gone(page.text):
        raise JobGone("职位已下线")
    if len(page.text) < fetch.MIN_CHARS:
        raise JobPageError("正文太短")
    return page


def get_jd(url: str, title: str, jd_html: str | None = None, jd_endpoint: str | None = None) -> JobPage:
    """返回通过检查的 JD。已下线抛 JobGone，其他没读到的抛 JobPageError。"""
    if jd_html:
        page = JobPage(title, fetch.tidy(html_to_text(jd_html)), "api")
    elif jd_endpoint:
        page = fetch.read_api(jd_endpoint)
    else:
        page = fetch.fetch_api(fetch.clean_job_url(url))
        if page is None:
            raise JobPageError("没有公开接口")
    return check_api_page(page)
