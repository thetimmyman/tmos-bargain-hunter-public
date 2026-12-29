-- Widen notifications.latency_ms from 32-bit integer (overflows at ~24.86 days)
-- to 64-bit bigint so alerts on older listings can record delivery latency.
ALTER TABLE notifications ALTER COLUMN latency_ms TYPE bigint;
