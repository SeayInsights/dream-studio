-- One realistic authority for the query parity tests: unicode, NULLs, long text and ties in
-- every ordering the commands use. Applied (statement by statement) on top of a migrated
-- database by the Rust tests, the Python reference tool and the router install check.

INSERT INTO business_clients (client_id, name, description, status, created_at, updated_at) VALUES
 ('zoe-co', 'Zo' || char(235) || ' & Co ' || char(128512), 'Line one' || char(10) || 'line "two" \ three', 'active', '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z'),
 ('old-co', 'Old Co', NULL, 'archived', '2026-01-03T00:00:00Z', '2026-01-03T00:00:00Z'),
 ('gone-co', 'Gone Co', '', 'deleted', '2026-01-04T00:00:00Z', '2026-01-04T00:00:00Z'),
 ('same-b', 'Same Name', 'second inserted first', 'active', '2026-01-05T00:00:00Z', '2026-01-05T00:00:00Z'),
 ('same-a', 'Same Name', 'tie on name', 'active', '2026-01-05T00:00:00Z', '2026-01-05T00:00:00Z');

INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at, project_path, client_id) VALUES
 ('11111111-1111-4111-8111-111111111111', 'Alpha', 'The first project', 'active', '2026-02-01T09:00:00Z', '2026-02-01T09:00:00Z', NULL, 'seayinsights'),
 ('22222222-2222-4222-8222-222222222222', 'Beta ' || char(220) || 'n' || char(239) || 'code', NULL, 'paused', '2026-02-02T09:00:00Z', '2026-02-02T09:00:00Z', NULL, 'zoe-co'),
 ('33333333-3333-4333-8333-333333333333', 'Gamma', 'removed', 'deleted', '2026-02-03T09:00:00Z', '2026-02-03T09:00:00Z', NULL, 'seayinsights'),
 ('44444444-4444-4444-8444-444444444444', 'Delta', 'ties with Alpha on created_at', 'archived', '2026-02-01T09:00:00Z', '2026-02-01T09:00:00Z', NULL, 'zoe-co'),
 ('55555555-5555-4555-8555-555555555555', 'Epsilon', replace(hex(zeroblob(400)), '00', 'long text '), 'active', '2026-02-04T09:00:00Z', '2026-02-04T09:00:00Z', NULL, NULL),
 ('66666666-6666-4666-8666-666666666666', 'Zeta', 'ties with Epsilon on created_at', 'active', '2026-02-04T09:00:00Z', '2026-02-04T09:00:00Z', NULL, 'same-a');

INSERT INTO business_milestones (milestone_id, project_id, title, description, due_date, status, created_at, updated_at, order_index) VALUES
 ('aaaaaaaa-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'Foundations', 'first', '2026-06-01', 'in_progress', '2026-02-01T10:00:00Z', '2026-02-01T10:00:00Z', 0),
 ('aaaaaaaa-0000-4000-8000-000000000002', '11111111-1111-4111-8111-111111111111', 'Core ' || char(8212) || ' engine', 'second', NULL, 'pending', '2026-02-01T11:00:00Z', '2026-02-01T11:00:00Z', 1),
 ('aaaaaaaa-0000-4000-8000-000000000003', '11111111-1111-4111-8111-111111111111', 'Polish', 'no order', NULL, 'pending', '2026-02-01T12:00:00Z', '2026-02-01T12:00:00Z', NULL),
 ('aaaaaaaa-0000-4000-8000-000000000004', '11111111-1111-4111-8111-111111111111', 'Tie with Polish', 'same created_at', NULL, 'closed', '2026-02-01T12:00:00Z', '2026-02-01T12:00:00Z', 1),
 ('bbbbbbbb-0000-4000-8000-000000000001', '22222222-2222-4222-8222-222222222222', 'Only milestone of Beta', NULL, NULL, 'pending', '2026-02-02T10:00:00Z', '2026-02-02T10:00:00Z', 0);

INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, created_at, description, work_order_type, sequence_order, originating_symptom, priority) VALUES
 ('00000001-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000001', 'Plain feature', 'created', '2026-03-01T10:00:00Z', 'A short description.', 'feature', 10, NULL, 'normal'),
 ('00000001-0000-4000-8000-000000000002', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000001', 'Blocker registered later', 'created', '2026-03-05T10:00:00Z', 'Module boundary: core/blocker.py, docs.', 'defect', 20, 'The build fails on a fresh checkout.', 'blocker'),
 ('00000001-0000-4000-8000-000000000003', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000002', 'In progress defect', 'in_progress', '2026-03-02T10:00:00Z', 'Working on it.', 'defect', 10, NULL, 'defect'),
 ('00000001-0000-4000-8000-000000000004', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000002', 'No sequence order', 'created', '2026-03-03T10:00:00Z', NULL, 'feature', NULL, NULL, 'normal'),
 ('00000001-0000-4000-8000-000000000005', '11111111-1111-4111-8111-111111111111', NULL, 'Backlog item with no milestone', 'created', '2026-03-04T10:00:00Z', '', NULL, NULL, NULL, 'backlog'),
 ('00000001-0000-4000-8000-000000000006', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000001', 'Already closed', 'closed', '2026-02-20T10:00:00Z', 'Done long ago.', 'feature', 5, NULL, 'normal'),
 ('00000001-0000-4000-8000-000000000007', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000001', 'Ties with the plain feature', 'created', '2026-03-01T10:00:00Z', 'Same created_at, priority and sequence order as the first.', 'feature', 10, NULL, 'normal'),
 ('00000001-0000-4000-8000-000000000008', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000002', 'Caf' || char(233) || ' ' || char(128512) || ' "quoted" \ slash', 'created', '2026-03-06T10:00:00Z', 'Module boundary: rust/ds-queries, tests/install_checks/test_x.py.' || char(10) || char(10) || replace(hex(zeroblob(1500)), '00', 'lorem ipsum ') || char(10) || 'Last line: caf' || char(233) || ' ' || char(128512) || ' ' || char(127), NULL, 30, 'Symptom with ' || char(233) || ' and a tab' || char(9) || 'inside.', 'normal'),
 ('00000001-0000-4000-8000-000000000009', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000003', NULL, 'in_review', '2026-03-07T10:00:00Z', 'Title is NULL.', 'docs', 40, NULL, 'defect'),
 ('00000001-0000-4000-8000-000000000010', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000003', 'Has an unreadable amendment event', 'blocked', '2026-03-08T10:00:00Z', 'Its amendment payload is a list, which Python cannot read back.', 'feature', 50, NULL, 'normal'),
 ('00000001-0000-4000-8000-000000000011', '22222222-2222-4222-8222-222222222222', 'bbbbbbbb-0000-4000-8000-000000000001', 'Other project', 'created', '2026-03-09T10:00:00Z', 'Belongs to Beta.', 'feature', 10, NULL, 'normal'),
 ('00000001-0000-4000-8000-000000000012', '11111111-1111-4111-8111-111111111111', 'aaaaaaaa-0000-4000-8000-000000000003', 'Dependency ties and a missing end', 'created', '2026-03-10T10:00:00Z', 'Boundary with no path: Module boundary: just some prose, core/real.py.', 'feature', 60, NULL, 'normal');

INSERT INTO business_tasks (task_id, work_order_id, project_id, title, description, status, created_at, updated_at, acceptance_criteria) VALUES
 ('t0000001-0000-4000-8000-000000000001', '00000001-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'Write the failing test', 'Description of the first task.', 'complete', '2026-03-01T10:01:00Z', '2026-03-01T10:01:00Z', 'TEST-CHECK tests/unit/test_a.py::test_a'),
 ('t0000001-0000-4000-8000-000000000002', '00000001-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'Make it pass', NULL, 'in_progress', '2026-03-01T10:02:00Z', '2026-03-01T10:02:00Z', NULL),
 ('t0000001-0000-4000-8000-000000000003', '00000001-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'Tie with the second task', '', 'pending', '2026-03-01T10:02:00Z', '2026-03-01T10:02:00Z', ''),
 ('t0000001-0000-4000-8000-000000000004', '00000001-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'Another tie, unicode ' || char(8230) || ' ' || char(128640), 'Long: ' || replace(hex(zeroblob(300)), '00', 'task text '), 'pending', '2026-03-01T10:02:00Z', '2026-03-01T10:02:00Z', 'SQL-CHECK SELECT 1'),
 ('t0000001-0000-4000-8000-000000000005', '00000001-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'A task in an odd state', 'status the indicator does not know', 'abandoned', '2026-03-01T10:03:00Z', '2026-03-01T10:03:00Z', NULL),
 ('t0000001-0000-4000-8000-000000000006', '00000001-0000-4000-8000-000000000008', '11111111-1111-4111-8111-111111111111', 'Filed on a declared reason', 'Body of the task.' || char(10) || 'Filed with no executable criterion, on a declared reason:  nothing to execute here ' || char(233) || char(10), 'pending', '2026-03-06T10:01:00Z', '2026-03-06T10:01:00Z', NULL),
 ('t0000001-0000-4000-8000-000000000007', '00000001-0000-4000-8000-000000000008', '11111111-1111-4111-8111-111111111111', 'Filed with the prefix twice', 'Filed with no executable criterion, on a declared reason: first. Filed with no executable criterion, on a declared reason: second', 'pending', '2026-03-06T10:02:00Z', '2026-03-06T10:02:00Z', 'TEST-CHECK x'),
 ('t0000001-0000-4000-8000-000000000008', '00000001-0000-4000-8000-000000000003', '11111111-1111-4111-8111-111111111111', 'Only task of the defect', 'd', 'complete', '2026-03-02T10:01:00Z', '2026-03-02T10:01:00Z', 'TEST-CHECK y');

INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at) VALUES
 ('00000001-0000-4000-8000-000000000004', '00000001-0000-4000-8000-000000000001', '2026-03-03T11:00:00.000Z'),
 ('00000001-0000-4000-8000-000000000004', '00000001-0000-4000-8000-000000000006', '2026-03-03T11:00:01.000Z'),
 ('00000001-0000-4000-8000-000000000002', 'ffffffff-ffff-4fff-8fff-ffffffffffff', '2026-03-05T11:00:00.000Z'),
 ('00000001-0000-4000-8000-000000000012', '00000001-0000-4000-8000-000000000003', '2026-03-10T11:00:00.000Z'),
 ('00000001-0000-4000-8000-000000000012', '00000001-0000-4000-8000-000000000001', '2026-03-10T11:00:00.000Z'),
 ('00000001-0000-4000-8000-000000000005', '00000001-0000-4000-8000-000000000001', '2026-03-04T11:00:00.000Z');

INSERT INTO business_canonical_events (event_id, received_at, event_type, event_timestamp, payload, work_order_id) VALUES
 ('e0000001-0000-4000-8000-000000000001', '2026-03-02T00:00:02Z', 'work_order.boundary_amended', '2026-03-02T00:00:00Z', '{"previous": ["core/a.py"], "module_boundary": ["core/b.py", "docs"], "reason": "the work moved ' || char(233) || '"}', '00000001-0000-4000-8000-000000000001'),
 ('e0000001-0000-4000-8000-000000000002', '2026-03-02T00:00:01Z', 'work_order.boundary_amended', '2026-03-02T00:00:00Z', '{"previous": null, "module_boundary": "core/c.py", "extra": 1.5, "reason": 12345678901234567890}', '00000001-0000-4000-8000-000000000001'),
 ('e0000001-0000-4000-8000-000000000003', '2026-03-02T00:00:03Z', 'work_order.boundary_amended', '2026-03-01T00:00:00Z', 'this is not json', '00000001-0000-4000-8000-000000000001'),
 ('e0000001-0000-4000-8000-000000000004', '2026-03-02T00:00:04Z', 'work_order.started', '2026-03-01T00:00:00Z', '{"previous": "ignored: another event type"}', '00000001-0000-4000-8000-000000000001'),
 ('e0000001-0000-4000-8000-000000000005', '2026-03-05T00:00:01Z', 'work_order.boundary_amended', '2026-03-05T00:00:00Z', '{}', '00000001-0000-4000-8000-000000000002'),
 ('e0000001-0000-4000-8000-000000000006', '2026-03-05T00:00:02Z', 'work_order.boundary_amended', '2026-03-05T00:00:01Z', 123, '00000001-0000-4000-8000-000000000002'),
 ('e0000001-0000-4000-8000-000000000007', '2026-03-05T00:00:03Z', 'work_order.boundary_amended', '2026-03-05T00:00:02Z', 0, '00000001-0000-4000-8000-000000000002'),
 ('e0000001-0000-4000-8000-000000000008', '2026-03-05T00:00:04Z', 'work_order.boundary_amended', '2026-03-05T00:00:03Z', '{"previous": {"nested": [1, 2.0, true, null, "x"]}, "module_boundary": [], "reason": ""}', '00000001-0000-4000-8000-000000000002'),
 ('e0000001-0000-4000-8000-000000000009', '2026-03-08T00:00:01Z', 'work_order.boundary_amended', '2026-03-08T00:00:00Z', '[1, 2]', '00000001-0000-4000-8000-000000000010');

INSERT INTO business_profiles (profile_id, client_id, name, claude_config_dir, mcp_client_name, status, created_at, updated_at) VALUES
 ('pf000001-0000-4000-8000-000000000001', 'seayinsights', 'SeayInsights work', 'C:\Users\Example\.claude-seay', 'seay-mcp', 'active', '2026-04-01T00:00:00Z', '2026-04-03T00:00:00Z'),
 ('pf000001-0000-4000-8000-000000000002', 'zoe-co', 'Zo' || char(235), NULL, NULL, 'paused', '2026-04-01T00:00:00Z', '2026-04-03T00:00:00Z'),
 ('pf000001-0000-4000-8000-000000000003', 'seayinsights', 'Archived', NULL, NULL, 'archived', '2026-04-01T00:00:00Z', '2026-04-09T00:00:00Z'),
 ('pf000001-0000-4000-8000-000000000004', 'zoe-co', 'Second active, newer', NULL, 'mcp', 'active', '2026-04-02T00:00:00Z', '2026-04-05T00:00:00Z');
