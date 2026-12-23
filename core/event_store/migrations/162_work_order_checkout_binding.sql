-- A binding survives loss of both report artifacts. The indicator is monotonic:
-- checkout correction may change the artifacts but never clears this column.
ALTER TABLE business_work_orders ADD COLUMN checkout_bound INTEGER NOT NULL DEFAULT 0
    CHECK (checkout_bound IN (0, 1));

-- Preserve bindings created before this migration from their marker row.
UPDATE business_work_orders SET checkout_bound = 1
WHERE EXISTS (
    SELECT 1 FROM business_work_order_artifacts a
    WHERE a.work_order_id = business_work_orders.work_order_id
      AND a.kind = 'report' AND a.instance_key = 'checkout_binding_marker'
);

-- Work-order projection rebuilds delete and replay business_work_orders while
-- retaining the artifact table. Restore the indicator when replay inserts a row.
CREATE TRIGGER restore_work_order_checkout_binding
AFTER INSERT ON business_work_orders
WHEN EXISTS (
    SELECT 1 FROM business_work_order_artifacts a
    WHERE a.work_order_id = NEW.work_order_id
      AND a.kind = 'report' AND a.instance_key = 'checkout_binding_marker'
)
BEGIN
    UPDATE business_work_orders SET checkout_bound = 1
    WHERE work_order_id = NEW.work_order_id;
END;
