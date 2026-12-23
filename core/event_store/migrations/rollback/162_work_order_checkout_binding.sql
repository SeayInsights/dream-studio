-- Reversing this migration discards the independent binding indicator.
-- The delivery boundary and marker report artifacts remain intact.
DROP TRIGGER IF EXISTS restore_work_order_checkout_binding;
ALTER TABLE business_work_orders DROP COLUMN checkout_bound;
