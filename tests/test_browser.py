"""用本机起的假招聘页（虚构公司）测浏览器读页，不访问外网。"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from workflow.jd import browser
from workflow.jd.fetch import JobBlocked, JobGone, JobPage, JobPageError

pytestmark = pytest.mark.browser

BODY = "Build data pipelines in Python and SQL with the platform team. " * 30
NEEDS = "Graduation date of December 2027 or later. Experience with Spark and Airflow is required for this role."
POSTING = json.dumps({"@type": "JobPosting", "title": "Data Engineering Intern", "description": BODY})
PAGES = {
    "/posting": (200, f"<title>Acme</title><script type='application/ld+json'>{POSTING}</script><h1>Data Engineering Intern</h1><p>{BODY}</p>"),
    # 正文由脚本晚一点才写进来，而且页面一直有请求（网络永远不空闲）
    "/late": (200, "<title>Acme Careers</title><main id=m></main><script>"
                   "setInterval(() => fetch('/ping'), 200);"
                   f"setTimeout(() => m.innerText = 'Data Engineering Intern ' + {json.dumps(BODY)}, 1200)</script>"),
    # 结构化数据只有简介，要求只在页面正文里；正文比结构化数据晚出现
    "/intro-only": (200, f"<title>Acme</title><main id=m></main><script type='application/ld+json'>{POSTING}</script>"
                         "<script>setTimeout(() => m.innerText = 'Skip to jobs\\nData Engineering Intern\\n' + "
                         f"{json.dumps(BODY)} + '\\nQualifications\\n' + {json.dumps(NEEDS)}, 800)</script>"),
    "/list": (200, f"<title>All jobs</title><main>{'Warehouse associate, night shift. ' * 60}</main>"),
    "/blocked": (403, "<title>Access Denied</title>"),
    "/gone": (404, "<title>Not found</title>"),
}


@pytest.fixture(scope="module")
def site():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            hits.append((path, time.monotonic()))
            status, body = PAGES.get(path, (200, "ok"))
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://{{host}}:{server.server_port}", hits
    server.shutdown()


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(browser, "STABLE_SECONDS_UNSURE", 2.5)


def read(site, *paths, host="127.0.0.1", title="Data Engineer Intern", seconds=60):
    results = {}
    targets = [browser.Target(i, site[0].format(host=host) + path, title) for i, path in enumerate(paths)]
    left = browser.read_all(targets, lambda t, r, s: results.__setitem__(paths[t.job_id], (r, s)),
                            time.monotonic() + seconds)
    return results, left


def test_reads_postings_and_late_pages(site):
    results, left = read(site, "/posting", "/late", "/gone", "/list")
    assert left == 0
    page, _ = results["/posting"]
    assert isinstance(page, JobPage) and page.method == "playwright" and page.title == "Data Engineering Intern"
    page, seconds = results["/late"]
    assert isinstance(page, JobPage) and "Python and SQL" in page.text
    assert seconds < 8                                      # 没有一直等到网络空闲的上限
    assert isinstance(results["/gone"][0], JobGone)
    assert type(results["/list"][0]) is JobPageError        # 打开的是列表页，职位名对不上


def test_requirements_missing_from_structured_data_come_from_the_page(site):
    results, _ = read(site, "/intro-only")
    text = results["/intro-only"][0].text
    assert "December 2027 or later" in text and text.startswith("Data Engineering Intern")     # 菜单去掉了


def test_complete_structured_data_is_kept():
    text = f"{BODY}\nQualifications\n{NEEDS}"
    assert browser.complete_text(text, f"Menu\n{BODY}\nQualifications\n{NEEDS}\nSimilar jobs\nChef", "Data Intern") == text


def test_blocked_site_is_left_alone(site):
    results, left = read(site, "/blocked", "/posting")
    assert isinstance(results["/blocked"][0], JobBlocked)
    assert "/posting" not in results and left == 1          # 同一网站这一轮不再请求


def test_deadline_leaves_the_rest(site):
    results, left = read(site, "/posting", "/late", seconds=-1)
    assert results == {} and left == 2


def test_same_site_is_read_one_at_a_time(site):
    site[1].clear()
    read(site, "/posting", "/posting?b", "/posting?c")
    times = [t for path, t in site[1] if path == "/posting"]
    assert len(times) == 3 and all(b - a >= 0.95 for a, b in zip(times, times[1:]))


@pytest.mark.parametrize("title, text, expected", [
    ("Software Engineer Intern", "Software Engineering Intern - Summer 2027", True),
    ("Data Engineering Intern", "Data Engineer, Internship", True),
    ("Data Science Intern", "Warehouse associate", False),
    ("ML Intern", "HTML developer", False),                 # 短词必须完全相同
])
def test_mentions_title_accepts_word_forms(title, text, expected):
    assert browser.mentions_title(title, text) is expected
