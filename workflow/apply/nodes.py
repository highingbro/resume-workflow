"""申请流程的各个节点（§9）。

流程状态会存进云端的 checkpoint，所以只放引用（value_ref、answer_id、draft_id）和非敏感内容。
真实值只在 fill 里、只在本机读出来，用完即弃；下拉框选了哪一项也不进状态。
恢复时节点会从头重跑，所以 interrupt() 放在节点第一句，写数据库放在它后面。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

import psycopg
from langgraph.types import interrupt
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright
from psycopg.types.json import Jsonb

from workflow import config, tracker_bridge
from workflow.apply import answers, archive, classify, drafting, options
from workflow.apply.fillers import ashby, base, greenhouse
from workflow.apply.profile import Profile, custom_ref
from workflow.jd.acquire import get_jd
from workflow.jd.fetch import JobGone, JobPageError
from workflow.llm import client, usage

FILLERS = {"greenhouse": greenhouse, "ashby": ashby}             # Lever 提交时有过不去的 hCaptcha，不做


class SubmissionUnclear(RuntimeError):
    """表单发出去过，但没看到确认页。流程停在 fill，由界面问我点过提交没有（worker.fail）。"""


class FieldPlan(TypedDict):
    field_id: str
    label: str
    category: str                                # basic / sensitive / known / open / ask_user
    value_ref: str | None                        # 如 profile.email、preset.sponsorship；真实值只在本机文件里
    answer_id: int | None                        # 答案库里的非敏感答案
    draft_id: int | None                         # 开放题草稿
    check_passed: bool | None                    # 草稿有没有通过出处校验
    suggested: bool                              # 预设键是 LLM 建议的，审核时标出来
    fill_ok: bool | None                         # 填写时是否填上


class ApplyState(TypedDict):
    run_id: str                                  # 同时是 LangGraph 的 thread_id
    job_id: int
    platform: str
    apply_url: str
    fields: list[dict]                           # 解析出的字段：field_id、label、type、required、options、locator 等
    plan: dict[str, FieldPlan]
    pending: list[str]                           # 需要我回答的 field_id
    draft_attempts: dict[str, int]
    review: dict | None                          # 我的审核结果
    form_changed_count: int
    fill_outcome: str | None                     # submitted / rejected / form_changed / not_submitted / blocked（unclear 不进状态，直接中断）
    status: str
    error: str | None


def initial_state(run_id: str, job_id: int, platform: str, apply_url: str) -> ApplyState:
    return {"run_id": run_id, "job_id": job_id, "platform": platform, "apply_url": apply_url, "fields": [], "plan": {}, "pending": [],
            "draft_attempts": {}, "review": None, "form_changed_count": 0, "fill_outcome": None, "status": "running", "error": None}


def needs_draft(state: ApplyState) -> list[str]:
    """还没有通过校验的草稿、也还能再写的开放题。"""
    return [f for f, p in state["plan"].items() if p["category"] == "open" and p["answer_id"] is None and not p["check_passed"]
            and state["draft_attempts"].get(f, 0) < config.DRAFT_ATTEMPTS]


@contextmanager
def open_browser(headless: bool) -> Iterator[Page]:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            yield browser.new_context(locale="en-US", no_viewport=not headless).new_page()
        finally:
            try:
                browser.close()
            except PlaywrightError:
                pass                             # 我已经把窗口关了


class Nodes:
    def __init__(self, conn: psycopg.Connection, *, show_browser: bool = True):
        self.conn = conn
        self.show_browser = show_browser         # 测试时不弹窗口

    # ---------- 小工具 ----------

    def _job(self, state: ApplyState) -> dict:
        row = self.conn.execute("select title, company, company_norm, url, features->>'direction' from jobs where id = %s",
                                (state["job_id"],)).fetchone()
        return dict(zip(("title", "company", "company_norm", "url", "direction"), row))

    def _update_run(self, state: ApplyState, **values) -> None:
        columns = ", ".join(f"{name} = %({name})s" for name in values)
        self.conn.execute(f"update apply_runs set {columns} where id = %(run_id)s::uuid", {**values, "run_id": state["run_id"]})

    def _applied(self, job: dict) -> bool:
        return tracker_bridge.Applied.load(config.TRACKER_DB_PATH).has(job["url"], job["company"], job["title"])

    # ---------- 审核之前 ----------

    def precheck(self, state: ApplyState) -> dict:
        """tracker 里登记过，或者同一岗位有已提交的申请，就结束。"""
        submitted = self.conn.execute("select exists (select 1 from apply_runs where job_id = %s and status = 'submitted' and id <> %s::uuid)",
                                      (state["job_id"], state["run_id"])).fetchone()[0]
        return {"status": "already_applied"} if submitted or self._applied(self._job(state)) else {"status": "running"}

    def open_and_parse(self, state: ApplyState) -> dict:
        """打开申请页解析表单，然后关闭页面。只看，不填任何内容。"""
        filler = FILLERS[state["platform"]]
        with open_browser(headless=True) as page:
            status, frame = filler.open_form(page, state["apply_url"])
            if reason := base.blocked_reason(page, status):
                return {"status": "blocked", "error": reason}
            if frame is None:
                return self._no_form(state)
            fields = filler.parse(page, frame)
        return {"fields": fields, "status": "running"}

    def _no_form(self, state: ApplyState) -> dict:
        if self._closed(state):
            return {"status": "closed", "error": "岗位已关闭"}
        return {"status": "blocked", "error": "页面上没有找到申请表"}

    def _closed(self, state: ApplyState) -> bool:
        """再请求一次公开接口。接口读不到不等于关闭了，照常往下走。"""
        try:
            get_jd(state["apply_url"], "")
        except JobGone:
            return True
        except JobPageError:
            pass
        return False

    def classify(self, state: ApplyState) -> dict:
        """先用规则，再查本机新增的预设和答案库，剩下的一次性交给 LLM。"""
        job, profile = self._job(state), Profile.load()
        plan: dict[str, FieldPlan] = {}
        unknown: list[dict] = []
        for f in state["fields"]:
            found = classify.by_rule(f["label"], f["type"], job["company"])
            category, ref = found or ("ask_user", None)
            answer_id = None
            if f["type"] != "file":
                # 资料里的值，或者以前答过的（个人信息只查本机，不查云端的答案库），要在这张表的选项里选得出来才能用
                own = custom_ref(classify.question_norm(f["label"], job["company"]))
                held = [r for r in (ref, own) if r and profile.value(r)]
                usable = [r for r in held if options.fits(profile.value(r), f["options"], f["multi"])]
                if held:
                    # 选不出来的：必填就问我，回答只存本机，下次直接用；选填的留着，填表时提醒我在浏览器里选
                    ref = usable[0] if usable else None if f["required"] else held[0]
                    category = "sensitive" if ref == own or category not in ("basic", "sensitive") else category
                elif category in ("open", "ask_user"):
                    answer_id = answers.exact(self.conn, f["label"], job["company"], job["company_norm"], state["job_id"])
                    if answer_id is not None:
                        category = "known"
                    elif found is None:
                        unknown.append(f)
            plan[f["field_id"]] = {"field_id": f["field_id"], "label": f["label"], "category": category, "value_ref": ref,
                                   "answer_id": answer_id, "draft_id": None, "check_passed": None, "suggested": False, "fill_ok": None}
        sorted_by_llm = self._ask_llm(state, unknown, profile)
        for f in unknown:
            # LLM 用不了或者漏掉的，不知道是不是个人信息：当成是，回答只存本机
            category, preset = sorted_by_llm.get(f["field_id"], ("sensitive", None))
            if preset and f["required"] and not options.fits(profile.value(preset), f["options"], f["multi"]):
                preset = None
            plan[f["field_id"]].update(category=category, value_ref=preset, suggested=preset is not None)
        return {"plan": plan, "pending": [], "draft_attempts": {}, "fill_outcome": None}

    def _ask_llm(self, state: ApplyState, fields: list[dict], profile: Profile) -> dict[str, tuple[str, str | None]]:
        """LLM 用不了或回复不合格时返回空，这些字段由我回答。"""
        if not fields:
            return {}
        result, replies, ok = {}, [], False
        try:
            usage.ensure_budget(self.conn)
            result, replies = classify.by_llm(fields, profile.preset_refs())
            ok = True
        except usage.QuotaExhausted:
            return {}
        except (classify.ClassifyFailed, client.LLMCallError) as exc:
            replies = getattr(exc, "replies", [])
        for i, reply in enumerate(replies or [None]):
            usage.record(self.conn, "classify", reply, ok=ok and i == len(replies) - 1, job_id=state["job_id"], run_id=state["run_id"])
        return result

    def plan(self, state: ApplyState) -> dict:
        """为每个字段定来源。只看本机有没有这个值，不读进状态。必填而没有来源的放进 pending。"""
        direction, profile = self._job(state)["direction"], Profile.load()
        plan = {k: dict(p) for k, p in state["plan"].items()}
        pending = []
        for f in state["fields"]:
            p = plan[f["field_id"]]
            if p["value_ref"] == "profile.resumes":
                p["value_ref"] = profile.resume_ref(direction)
            if p["value_ref"] and not profile.value(p["value_ref"]):
                p["value_ref"] = None
            # 文件（如求职信）没法用文字回答，必填的留到填表时由我在浏览器里传
            if f["required"] and p["category"] != "open" and f["type"] != "file" and p["value_ref"] is None and p["answer_id"] is None:
                pending.append(f["field_id"])
        return {"plan": plan, "pending": pending}

    def ask_user(self, state: ApplyState) -> dict:
        """等我回答。非敏感的写进答案库；敏感的界面已经写进 profile.yaml，这里只拿到预设键。"""
        replies = interrupt({"type": "ask_user", "fields": state["pending"]})
        job = self._job(state)
        plan = dict(state["plan"])
        for field_id in state["pending"]:
            reply = replies.get(field_id) or {}
            if reply.get("value_ref"):
                plan[field_id] = {**plan[field_id], "category": "sensitive", "value_ref": reply["value_ref"]}
            elif reply.get("text"):
                answer_id = answers.save(self.conn, plan[field_id]["label"], reply["text"], company=job["company"], company_norm=job["company_norm"],
                                         scope=reply.get("scope", "company"), category="ask_user", source="user")
                plan[field_id] = {**plan[field_id], "category": "known", "answer_id": answer_id}
        return {"plan": plan, "pending": []}

    def draft(self, state: ApplyState) -> dict:
        """为还没通过校验的开放题检索事实、写一稿。LLM 用不了就不再写，留给我在审核页自己写。"""
        plan, attempts = {k: dict(p) for k, p in state["plan"].items()}, dict(state["draft_attempts"])
        by_id = {f["field_id"]: f for f in state["fields"]}
        for field_id in needs_draft(state):
            attempts[field_id] = attempts.get(field_id, 0) + 1
            try:
                plan[field_id]["draft_id"] = drafting.write(self.conn, state["job_id"], plan[field_id]["label"], run_id=state["run_id"],
                                                            attempt=attempts[field_id], max_chars=by_id[field_id]["max_chars"])
                plan[field_id]["check_passed"] = None
            except (usage.QuotaExhausted, client.LLMCallError):
                attempts[field_id] = config.DRAFT_ATTEMPTS
                plan[field_id]["check_passed"] = False
        return {"plan": plan, "draft_attempts": attempts}

    def check(self, state: ApplyState) -> dict:
        plan = {k: dict(p) for k, p in state["plan"].items()}
        for p in plan.values():
            if p["draft_id"] is not None and p["check_passed"] is None:
                p["check_passed"] = drafting.verify(self.conn, p["draft_id"])
        return {"plan": plan}

    # ---------- 审核 ----------

    def review(self, state: ApplyState) -> dict:
        """等我审核。恢复后把逐字段的结果写进 review_result，批准过的开放题存进答案库。"""
        decision = interrupt({"type": "review", "run_id": state["run_id"]})
        if decision["action"] == "abandon":
            return {"review": decision, "status": "abandoned"}
        job = self._job(state)
        edits, presets = decision.get("edits") or {}, decision.get("presets") or {}
        plan = {k: dict(p) for k, p in state["plan"].items()}
        for field_id, ref in presets.items():
            plan[field_id].update(value_ref=ref, suggested=False)
        for field_id, p in plan.items():
            if p["value_ref"]:                       # 改成了本机的值（含有个人资料的回答），不进答案库
                continue
            if p["category"] == "open" and field_id not in edits and p["draft_id"] is not None and p["answer_id"] is None:
                text = self.conn.execute("select text from drafts where id = %s", (p["draft_id"],)).fetchone()[0]
            elif field_id in edits and p["category"] in ("open", "known"):
                text = edits[field_id]
            else:
                continue
            final, citations = drafting.strip_citations(text), self._citations(text, p["draft_id"])
            known = self.conn.execute("select category, source, scope from answers where id = %s", (p["answer_id"],)).fetchone()
            category, source, scope = known or ("open", "approved_draft", answers.scope_of(p["label"], job["company"], citations))
            if not final:                            # 我清空了：留空，下次回到审核时草稿也不再出现
                p.update(answer_id=None, draft_id=None)
                continue
            p["answer_id"] = answers.save(
                self.conn, p["label"], final, company=job["company"], company_norm=job["company_norm"],
                scope=scope, category=category, source=source, citations=citations)
        self._save_result(state, plan, edited=set(edits) | set(presets))
        return {"review": decision, "plan": plan, "status": "running", "error": None}

    def _citations(self, text: str, draft_id: int | None) -> list[str]:
        """改过的文字没有编号了，用草稿原来引用的：引用过这家公司 JD 的，改了也不能给别家用。"""
        if draft_id is not None and not drafting.cited(text):
            text = self.conn.execute("select text from drafts where id = %s", (draft_id,)).fetchone()[0]
        return sorted(set(drafting.cited(text)))

    def _save_result(self, state: ApplyState, plan: dict[str, FieldPlan], edited: set[str] | None = None) -> None:
        """逐字段：类别、类型、是否被改、是否填上（§15 评估用）。不含任何值。"""
        if edited is None:
            old = self.conn.execute("select review_result from apply_runs where id = %s::uuid", (state["run_id"],)).fetchone()[0] or {}
            edited = {k for k, v in (old.get("fields") or {}).items() if v["edited"]}
        by_id = {f["field_id"]: f for f in state["fields"]}
        fields = {k: {"category": p["category"], "type": by_id[k]["type"], "required": by_id[k]["required"], "edited": k in edited,
                      "check_passed": p["check_passed"], "filled": p["fill_ok"]} for k, p in plan.items()}
        self._update_run(state, review_result=Jsonb({"platform": state["platform"], "fields": fields}))

    # ---------- 批准之后 ----------

    def pre_fill_check(self, state: ApplyState) -> dict:
        if self._closed(state):
            return {"status": "closed", "error": "岗位已关闭"}
        return {"status": "already_applied"} if self._applied(self._job(state)) else {"status": "running"}

    def fill(self, state: ApplyState) -> dict:
        """打开可见的浏览器，表单没变就按计划填好，停在提交按钮前，等我检查后自己点提交。"""
        filler = FILLERS[state["platform"]]
        self.conn.execute("update apply_runs set fill_started_at = now(), attention = null, user_marked_submitted_at = null where id = %s::uuid",
                          (state["run_id"],))
        with open_browser(headless=not self.show_browser) as page:
            posts = base.Posts(filler.is_submission)
            posts.watch(page)
            status, frame = filler.open_form(page, state["apply_url"])
            if (reason := base.blocked_reason(page, status)) or frame is None:
                return {"fill_outcome": "blocked", "status": "blocked", "error": reason or "页面上没有找到申请表"}
            current = filler.parse(page, frame)
            if not filler.same_form(state["fields"], current):
                return {"fields": current, "plan": {}, "fill_outcome": "form_changed", "form_changed_count": state["form_changed_count"] + 1,
                        "error": "填表时发现表单和计划对不上"}
            plan, missing = self._fill_fields(filler, page, frame, state)
            self._save_result(state, plan)
            reminder = (f"已填好，请到浏览器里补上：{'、'.join(missing)}。检查后自己点提交" if missing else "已填好，请到浏览器里检查，然后自己点提交")
            self._update_run(state, attention=reminder)
            outcome = base.wait_for_submission(
                page, posts, remind_after=config.WAIT_SUBMIT_MINUTES * 60, marked=lambda: self._marked(state),
                attention=lambda note: self._remind(state, f"{reminder}。{note}" if note == base.STILL_OPEN else note or reminder), form_present=lambda: filler.form_present(page),
                confirmed=lambda: filler.confirmed(page), refused=lambda: filler.refused(page))
        if outcome.result == "unclear":
            raise SubmissionUnclear(outcome.reason)
        if outcome.result == "submitted":
            answers.mark_used(self.conn, [p["answer_id"] for p in plan.values() if p["answer_id"] is not None])
        status = {"submitted": "submitted", "rejected": "rejected"}.get(outcome.result, "running")
        return {"plan": plan, "fill_outcome": outcome.result, "status": status, "error": None if status == "submitted" else outcome.reason}

    def _fill_fields(self, filler, page: Page, frame, state: ApplyState) -> tuple[dict[str, FieldPlan], list[str]]:
        """返回带 fill_ok 的计划，和要我手动补的字段名（没填上的，以及没有来源的必填项）。"""
        values = archive.values(self.conn, state["plan"])
        plan, missing = {k: dict(p) for k, p in state["plan"].items()}, []
        for f in state["fields"]:
            field_id, ok = f["field_id"], None
            missing_file = f["type"] == "file" and field_id in values and not Path(values[field_id]).is_file()
            if field_id in values and not missing_file:
                for _ in range(config.FILL_ATTEMPTS):
                    try:
                        ok = filler.fill(page, frame, f, values[field_id])
                    except PlaywrightError:
                        ok = False
                    if ok is not False:
                        break
            if field_id in values:
                plan[field_id]["fill_ok"] = bool(ok)
            if not ok and (field_id in values or f["required"]):
                missing.append(f["label"][:60])
        return plan, missing

    # 等我提交时数据库断了，不能把窗口关掉：我可能正在补写内容。连接不会自己恢复，等窗口关了、重启 worker 之后，界面会问我点过没有
    def _marked(self, state: ApplyState) -> bool:
        try:
            return self.conn.execute("select user_marked_submitted_at is not null from apply_runs where id = %s::uuid",
                                     (state["run_id"],)).fetchone()[0]
        except psycopg.OperationalError:
            return False

    def _remind(self, state: ApplyState, text: str) -> None:
        try:
            self._update_run(state, attention=text)
        except psycopg.OperationalError:
            pass

    # ---------- 转入手动清单 ----------

    def _to_manual(self, state: ApplyState, reason: str) -> None:
        self.conn.execute("update jobs set user_status = 'manual_todo', manual_reason = %s where id = %s", (reason, state["job_id"]))

    def blocked(self, state: ApplyState) -> dict:
        self._to_manual(state, "blocked")
        return {"status": "blocked"}

    def rejected(self, state: ApplyState) -> dict:
        self._to_manual(state, "rejected")
        return {"status": "rejected"}
