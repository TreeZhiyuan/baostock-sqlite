-- ============================================================================
-- 删除 all_stock_daily 与 all_stock_weekly 两张表 2000-01-01 之前的数据
-- 待删除规模：all_stock_daily 826,888 行；all_stock_weekly 507,573 行
-- 注意：本脚本会直接 DELETE，执行前请确认已做好备份！
-- ============================================================================

BEGIN;

DELETE FROM all_stock_daily  WHERE date < '2000-01-01';
DELETE FROM all_stock_weekly WHERE date < '2000-01-01';

COMMIT;

-- 清理后可执行 VACUUM 回收磁盘空间（耗时较长，建议单独执行）：
-- VACUUM;
