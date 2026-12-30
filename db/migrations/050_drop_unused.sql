-- 删掉从来没用上的列：前三个从没写过值，rule_skills 只写不读（技能存在 jobs.features 里，随时可以重算）。
-- 先让新代码上线，再执行这一步：旧代码还会写 rule_skills。
alter table jd_chunks drop column section;
alter table jd_extractions drop column hard_conditions, drop column rule_skills;
alter table jobs drop column apply_url;
