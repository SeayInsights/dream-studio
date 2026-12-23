-- Reversing this migration discards the independent binding indicator.
-- The delivery boundary and marker report artifacts remain intact.
DROP TRIGGER IF EXISTS restore_work_order_checkout_binding;
DROP TRIGGER IF EXISTS remember_work_order_checkout_binding;
DROP TRIGGER IF EXISTS remember_new_work_order_checkout_binding;
ALTER TABLE business_work_orders DROP COLUMN checkout_bound;
DROP TABLE IF EXISTS business_work_order_checkout_guards;
