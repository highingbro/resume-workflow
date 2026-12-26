-- 云端 discover 专用角色（§7）：只授权岗位发现需要的表和列，并只给这些表写放行规则。
-- 这个连接串即使泄露，也碰不到 apply_runs、answers、drafts、labels 和 checkpoint 表。
-- 每次 migrate 都执行，所以每条语句都要能重复执行。
-- 密码不写进仓库：用 python -m workflow.db discover-password 在本机生成并设置。
do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'discover_role') then
    create role discover_role login;
  end if;
end $$;

grant usage on schema public to discover_role;

grant select, insert, update on jobs, jd_documents, jd_chunks, jd_extractions,
  target_companies, discovery_runs, llm_usage to discover_role;
grant select (id, kind, skills, embedding) on experience_items to discover_role;
grant select on model_versions, settings to discover_role;

do $$
declare t text;
begin
  foreach t in array array['jobs', 'jd_documents', 'jd_chunks', 'jd_extractions',
                           'target_companies', 'discovery_runs', 'llm_usage'] loop
    execute format('drop policy if exists discover_rw on public.%I', t);
    execute format('create policy discover_rw on public.%I for all to discover_role using (true) with check (true)', t);
  end loop;
  foreach t in array array['experience_items', 'model_versions', 'settings'] loop
    execute format('drop policy if exists discover_read on public.%I', t);
    execute format('create policy discover_read on public.%I for select to discover_role using (true)', t);
  end loop;
end $$;
