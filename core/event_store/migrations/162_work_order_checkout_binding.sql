-- A binding survives loss of both report artifacts. The indicator is monotonic:
-- checkout correction may change the artifacts but never clears this column.
-- Projection replay deletes work-order rows, so a separate guard remembers the
-- indicator while those rows are absent. It does not reference the artifact
-- table: historical migrations rebuild that table when a stale version stamp
-- causes the chain to replay.
CREATE TABLE IF NOT EXISTS business_work_order_checkout_guards (
    work_order_id TEXT PRIMARY KEY
);

INSERT OR IGNORE INTO business_work_order_checkout_guards (work_order_id)
SELECT DISTINCT work_order_id FROM business_work_order_artifacts
WHERE kind = 'report' AND instance_key = 'checkout_binding_marker';

ALTER TABLE business_work_orders ADD COLUMN checkout_bound INTEGER NOT NULL DEFAULT 0
    CHECK (checkout_bound IN (0, 1));

-- Preserve bindings created before this migration from their marker row.
UPDATE business_work_orders SET checkout_bound = 1
WHERE EXISTS (
    SELECT 1 FROM business_work_order_checkout_guards g
    WHERE g.work_order_id = business_work_orders.work_order_id
);

-- Remember a new binding immediately. REPLACE can remove the old row without
-- firing its DELETE trigger, so the guard must predate any projection replay.
CREATE TRIGGER IF NOT EXISTS remember_new_work_order_checkout_binding
AFTER UPDATE OF checkout_bound ON business_work_orders
WHEN NEW.checkout_bound = 1
BEGIN
    INSERT OR IGNORE INTO business_work_order_checkout_guards (work_order_id)
    VALUES (NEW.work_order_id);
END;

-- Record a bound row before projection replay deletes it. The guard also
-- survives a missing marker, which is why it is independent of that artifact.
CREATE TRIGGER IF NOT EXISTS remember_work_order_checkout_binding
AFTER DELETE ON business_work_orders
WHEN OLD.checkout_bound = 1
BEGIN
    INSERT OR IGNORE INTO business_work_order_checkout_guards (work_order_id)
    VALUES (OLD.work_order_id);
END;

-- Restore the indicator when projection replay inserts the work order again.
CREATE TRIGGER IF NOT EXISTS restore_work_order_checkout_binding
AFTER INSERT ON business_work_orders
WHEN EXISTS (
    SELECT 1 FROM business_work_order_checkout_guards g
    WHERE g.work_order_id = NEW.work_order_id
)
BEGIN
    UPDATE business_work_orders SET checkout_bound = 1
    WHERE work_order_id = NEW.work_order_id;
END;
