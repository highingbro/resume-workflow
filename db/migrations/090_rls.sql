-- 每次 migrate 都执行，放在 PostgresSaver.setup() 之后，所以也覆盖 LangGraph 建的表（§7）。
-- 开启 RLS 后，非所有者角色在没有 policy 时什么都读不到；本机用 postgres（表的所有者）连接，不受影响。
do $$
declare t record;
begin
  for t in select tablename from pg_tables where schemaname = 'public' loop
    execute format('alter table public.%I enable row level security', t.tablename);
  end loop;
end $$;

-- Supabase 默认把 public 里的新表授权给 anon 和 authenticated（Data API 用的角色），全部收回。
-- 普通 Postgres（CI、本机测试库）没有这两个角色，就跳过。
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on all tables in schema public from %I', r);
      execute format('revoke all on all sequences in schema public from %I', r);
      execute format('revoke execute on function public.hybrid_search_facts(text, vector, int, float, float, int) from %I', r);
    end if;
  end loop;
end $$;
