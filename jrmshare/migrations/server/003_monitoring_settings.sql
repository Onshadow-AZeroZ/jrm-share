UPDATE config
SET value = '{"monitoring_enabled":true,"monitoring_interval":5}'::jsonb || value
WHERE id = 1;
