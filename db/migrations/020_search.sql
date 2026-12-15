-- 经历库混合检索（§11）：全文和向量各排一次名，用 RRF 合并，不用把两种分数归一化。
-- 改自 Supabase 的混合检索示例（https://supabase.com/docs/guides/ai/hybrid-search），rrf_k 默认 50。
-- query_text 只放 JD 的必备技能名，用 or 连接（如 'pytorch or sql or spark'）；
-- 问题原文只用来算 query_embedding（审查意见 E7）。
create or replace function hybrid_search_facts(
  query_text text,
  query_embedding vector(384),
  match_count int default 8,
  full_text_weight float default 1,
  semantic_weight float default 1,
  rrf_k int default 50
) returns setof experience_items
language sql as $$
with full_text as (
  select id,
         row_number() over (order by ts_rank_cd(fts, websearch_to_tsquery('english', query_text)) desc) as rank_ix
  from experience_items
  where fts @@ websearch_to_tsquery('english', query_text)
  order by rank_ix
  limit least(match_count, 30) * 2
),
semantic as (
  select id,
         row_number() over (order by embedding <=> query_embedding) as rank_ix
  from experience_items
  where embedding is not null
  order by rank_ix
  limit least(match_count, 30) * 2
)
select e.*
from full_text
full outer join semantic on full_text.id = semantic.id
join experience_items e on e.id = coalesce(full_text.id, semantic.id)
order by
  coalesce(1.0 / (rrf_k + full_text.rank_ix), 0.0) * full_text_weight +
  coalesce(1.0 / (rrf_k + semantic.rank_ix), 0.0) * semantic_weight desc
limit least(match_count, 30);
$$;

-- 只有本机（postgres 角色，即所有者）调用；函数默认对 public 开放执行权限，收回
revoke execute on function hybrid_search_facts(text, vector, int, float, float, int) from public;
