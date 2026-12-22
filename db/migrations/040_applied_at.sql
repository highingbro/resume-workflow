-- 手动投完的时间。登记到 tracker 时要填投递日期，而登记可能晚几天才做（worker 没开、登记失败重试）。
alter table jobs add column applied_at timestamptz;
