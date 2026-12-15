-- LLM 抽取的技能按「要求」分组存：[["Python", "Java"], ["SQL"]] 表示 Python 或 Java 任一，并且要 SQL。
-- 复制来的 tracker 提示词就是这个格式；扁平的 text[] 表达不了「任选其一」，算必备技能覆盖率时会偏低。
alter table jd_extractions
  alter column must_have drop default,
  alter column must_have type jsonb using to_jsonb(must_have),
  alter column must_have set default '[]'::jsonb,
  alter column nice_to_have drop default,
  alter column nice_to_have type jsonb using to_jsonb(nice_to_have),
  alter column nice_to_have set default '[]'::jsonb;
