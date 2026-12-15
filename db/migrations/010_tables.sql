-- 14 张业务表（§7「表一览」）。LangGraph 的 checkpoint 表由 PostgresSaver.setup() 建，不在这里。
-- 向量统一 384 维：embedding 在本机和 Actions 用 fastembed 的 BAAI/bge-small-en-v1.5 计算，
-- 不用文档原写的 text-embedding-v4（1024 维）。换模型必须连同这里的维度和全部向量一起重算。
-- 个人资料和敏感字段预设不进数据库，只在本机 local/profile.yaml。

-- ---------- 岗位发现（Actions 和本机都写）----------

create table jd_documents (
  jd_hash       text primary key,                     -- sha256(cleaned_text)
  cleaned_text  text not null,
  sections      jsonb,                                -- 按标题切出的段落
  fetch_method  text not null check (fetch_method in ('api', 'playwright', 'manual')),
  fetched_at    timestamptz not null default now()
);

create table jd_chunks (
  jd_hash    text not null references jd_documents (jd_hash) on delete cascade,
  idx        int  not null,
  section    text,
  text       text not null,
  embedding  vector(384),
  primary key (jd_hash, idx)
);

-- 同一份 JD 在同一提示词版本、同一模型下只抽取一次；改提示词就把 prompt_version 加 1
create table jd_extractions (
  jd_hash          text not null references jd_documents (jd_hash) on delete cascade,
  prompt_version   int  not null,
  model            text not null,
  rule_skills      text[] not null default '{}',     -- 词表匹配出的技能（规则，不经 LLM）
  hard_conditions  jsonb,
  must_have        text[] not null default '{}',
  nice_to_have     text[] not null default '{}',
  -- 方向沿用 tracker 词表的 9 个名称（用户决定，替代文档 §8 的 7 个 snake_case 名称）
  direction        text check (direction in (
                     'AI Engineering', 'Machine Learning', 'Data Science', 'Data Analytics',
                     'Data Engineering', 'Backend', 'Full-Stack / Frontend',
                     'Software Engineering', 'Other')),
  evidence         jsonb,                             -- 技能 → JD 原句
  created_at       timestamptz not null default now(),
  primary key (jd_hash, prompt_version, model)
);

-- 目标公司接口：只拉 Greenhouse 和 Ashby。Lever 提交有 hCaptcha 过不去，
-- 不按公司主动拉取；汇总表里的 Lever 岗位照常出现，要投时进手动清单。
create table target_companies (
  platform     text not null check (platform in ('greenhouse', 'ashby')),
  board_token  text not null,
  company      text not null,
  active       boolean not null default true,
  created_at   timestamptz not null default now(),
  primary key (platform, board_token)
);

create table discovery_runs (
  id           bigint generated always as identity primary key,
  started_at   timestamptz not null default now(),
  finished_at  timestamptz,
  funnel       jsonb not null default '{}',   -- 各阶段数量，含待本机补抓数
  errors       jsonb not null default '{}'    -- 只记错误类型和次数，不记 JD 内容
);

-- ---------- 排序模型与设置（本机写）----------

create table model_versions (
  id             bigint generated always as identity primary key,
  feature_names  text[] not null,
  means          double precision[] not null,
  stds           double precision[] not null,
  coef           double precision[] not null,
  intercept      double precision not null,
  metrics        jsonb,
  is_active      boolean not null default false,
  trained_at     timestamptz not null default now()
);
create unique index model_versions_one_active on model_versions ((true)) where is_active;

-- 求职条件（毕业时间、学期、地点）、DISPLAY_TOP_N、worker 心跳；Actions 只读
create table settings (
  key         text primary key,
  value       jsonb not null,
  updated_at  timestamptz not null default now()
);

-- ---------- 岗位 ----------

create table jobs (
  id             bigint generated always as identity primary key,
  sources        text[] not null default '{}',
  platform       text not null check (platform in ('greenhouse', 'lever', 'ashby', 'workday', 'other')),
  external_id    text,
  url_norm       text not null unique,
  company        text not null,
  company_norm   text not null,
  title          text not null,
  title_norm     text not null,
  locations      text[] not null default '{}',
  url            text not null,
  apply_url      text,
  terms          text[] not null default '{}',
  category       text,
  degrees        text[] not null default '{}',
  date_posted    timestamptz,
  is_active      boolean not null default true,       -- 只由岗位发现写
  -- 流水线状态
  status         text not null default 'new' check (status in (
                   'new', 'filtered_out', 'needs_local_fetch', 'extraction_failed', 'scored')),
  filter_reason  text,
  -- 我的处理，只由本机写
  user_status    text not null default 'none' check (user_status in (
                   'none', 'apply', 'skip', 'manual_todo', 'manual_applied')),
  manual_reason  text check (manual_reason in ('workday', 'other', 'blocked', 'rejected')),
  tracker_sync   text check (tracker_sync in ('pending', 'done', 'failed')),
  jd_hash        text references jd_documents (jd_hash),
  first_seen_at  timestamptz not null default now(),
  last_seen_at   timestamptz not null default now(),
  rough_score    real,
  score          real,
  features       jsonb,
  reasons        jsonb,
  model_version  bigint references model_versions (id),
  scored_at      timestamptz,
  unique (platform, external_id)
);
create index jobs_ranking on jobs (score desc) where status = 'scored' and is_active and user_status = 'none';
create index jobs_status on jobs (status);
create index jobs_company_title on jobs (company_norm, title_norm);
create index jobs_jd_hash on jobs (jd_hash);

create table labels (
  job_id         bigint primary key references jobs (id) on delete cascade,
  label          text not null check (label in ('apply', 'skip')),
  features       jsonb,                                -- 标注时的特征快照
  sample_reason  text check (sample_reason in ('top', 'random')),
  labeled_at     timestamptz not null default now()
);

-- ---------- 经历库与答案库（本机写）----------

-- id 用卡片编号（如 F01）；content_hash 变了才重算 embedding
create table experience_items (
  id            text primary key,
  kind          text not null,
  title         text not null,
  org           text,
  period        text,
  statement     text not null,
  skills        text[] not null default '{}',
  embedding     vector(384),
  fts           tsvector generated always as (to_tsvector('english', title || ' ' || statement)) stored,
  content_hash  text not null,
  updated_at    timestamptz not null default now()
);
create index experience_items_fts on experience_items using gin (fts);

-- 敏感问题的回答只进本机 profile.yaml，这里永远不存 category = 'sensitive'
create table answers (
  id                  bigint generated always as identity primary key,
  question_text       text not null,
  question_norm       text not null,
  question_embedding  vector(384),
  category            text not null check (category <> 'sensitive'),
  answer_text         text not null,
  scope               text not null default 'global' check (scope in ('global', 'company')),
  company_norm        text,
  source              text not null check (source in ('user', 'approved_draft')),
  citations           jsonb,
  use_count           int not null default 0,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  check ((scope = 'global') = (company_norm is null)),
  unique nulls not distinct (question_norm, scope, company_norm)
);

-- ---------- 申请（本机写）----------

-- id 就是 LangGraph 的 thread_id；状态和转换见 §9
create table apply_runs (
  id                        uuid primary key default gen_random_uuid(),
  job_id                    bigint not null references jobs (id),
  status                    text not null default 'queued' check (status in (
                              'queued', 'running', 'waiting_answer', 'answered', 'waiting_review',
                              'reviewed', 'interrupted',
                              'submitted', 'abandoned', 'blocked', 'closed', 'rejected', 'failed')),
  attention                 text,                      -- 要我处理的提醒
  resume_value              jsonb,                     -- 只放引用和非敏感内容（§9、审查意见 E1）
  user_marked_submitted_at  timestamptz,
  pending_questions         jsonb,
  review_result             jsonb,                     -- 逐字段：类别、平台、是否被改、是否填上
  error                     text,
  tracker_sync              text check (tracker_sync in ('pending', 'done', 'failed')),
  created_at                timestamptz not null default now(),
  claimed_at                timestamptz,
  review_opened_at          timestamptz,
  approved_at               timestamptz,
  fill_started_at           timestamptz,
  submitted_at              timestamptz
);
-- 同一个岗位同时只能有一个未结束或已提交的 run；点「要投」用 insert … on conflict do nothing
create unique index apply_runs_one_per_job on apply_runs (job_id)
  where status not in ('abandoned', 'blocked', 'closed', 'rejected', 'failed');
create index apply_runs_claim on apply_runs (created_at) where status in ('queued', 'answered', 'reviewed');

-- 每次尝试一行；申请里的开放题挂 run_id，手动清单的草稿挂 job_id
create table drafts (
  id            bigint generated always as identity primary key,
  run_id        uuid references apply_runs (id) on delete cascade,
  job_id        bigint references jobs (id) on delete cascade,
  question      text not null,
  attempt       int not null default 1,
  text          text not null,
  citations     jsonb,
  check_passed  boolean,
  check_errors  jsonb,
  created_at    timestamptz not null default now(),
  check (run_id is not null or job_id is not null)
);
create index drafts_run on drafts (run_id);
create index drafts_job on drafts (job_id);

-- ---------- LLM 用量（两边都写）----------

-- 免费额度按模型算：某个模型累计接近 LLM_TOKEN_CAP 就停。embedding 在本机算，不记在这里。
create table llm_usage (
  id                 bigint generated always as identity primary key,
  ts                 timestamptz not null default now(),
  step               text not null check (step in ('extract', 'classify', 'draft')),
  job_id             bigint references jobs (id) on delete set null,
  run_id             uuid references apply_runs (id) on delete set null,
  discovery_run_id   bigint references discovery_runs (id) on delete set null,
  model              text not null,
  prompt_tokens      int not null default 0,
  completion_tokens  int not null default 0,
  latency_ms         int,
  ok                 boolean not null
);
create index llm_usage_model on llm_usage (model, ts);
