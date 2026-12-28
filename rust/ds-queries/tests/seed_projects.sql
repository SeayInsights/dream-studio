-- Added on top of seed.sql for the project, milestone and design-brief reads: projects whose
-- "next work order" depends on every term of the ordering (milestone order with NULLs last,
-- sequence order with NULLs last, age, a blocking dependency, an in-progress work order that
-- beats a created one), and design briefs.

INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at, client_id) VALUES
 ('77777777-7777-4777-8777-777777777777', 'Ordering', 'Next work order ordering', 'active', '2026-02-05T09:00:00Z', '2026-02-05T09:00:00Z', 'zoe-co'),
 ('88888888-8888-4888-8888-888888888888', 'Blocked', 'Dependencies decide', 'active', '2026-02-06T09:00:00Z', '2026-02-06T09:00:00Z', 'zoe-co'),
 ('99999999-9999-4999-8999-999999999999', 'All blocked', 'Nothing can start', 'paused', '2026-02-07T09:00:00Z', '2026-02-07T09:00:00Z', NULL);

INSERT INTO business_milestones (milestone_id, project_id, title, status, created_at, updated_at, order_index) VALUES
 ('cccccccc-0000-4000-8000-000000000001', '77777777-7777-4777-8777-777777777777', 'Second', 'pending', '2026-02-05T10:00:00Z', '2026-02-05T10:00:00Z', 2),
 ('cccccccc-0000-4000-8000-000000000002', '77777777-7777-4777-8777-777777777777', 'No order', 'pending', '2026-02-05T11:00:00Z', '2026-02-05T11:00:00Z', NULL),
 ('cccccccc-0000-4000-8000-000000000003', '77777777-7777-4777-8777-777777777777', 'First', 'pending', '2026-02-05T12:00:00Z', '2026-02-05T12:00:00Z', 1),
 ('dddddddd-0000-4000-8000-000000000001', '88888888-8888-4888-8888-888888888888', 'Only', 'pending', '2026-02-06T10:00:00Z', '2026-02-06T10:00:00Z', 0);

INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, created_at, work_order_type, sequence_order, priority) VALUES
 ('77000000-0000-4000-8000-00000000000a', '77777777-7777-4777-8777-777777777777', 'cccccccc-0000-4000-8000-000000000003', 'First milestone, sequence 20', 'created', '2026-03-11T10:00:00Z', 'feature', 20, 'normal'),
 ('77000000-0000-4000-8000-00000000000b', '77777777-7777-4777-8777-777777777777', 'cccccccc-0000-4000-8000-000000000003', 'First milestone, no sequence', 'created', '2026-03-11T09:00:00Z', 'feature', NULL, 'normal'),
 ('77000000-0000-4000-8000-00000000000c', '77777777-7777-4777-8777-777777777777', 'cccccccc-0000-4000-8000-000000000002', 'Milestone with no order, sequence 5', 'created', '2026-03-11T08:00:00Z', 'feature', 5, 'normal'),
 ('77000000-0000-4000-8000-00000000000d', '77777777-7777-4777-8777-777777777777', 'cccccccc-0000-4000-8000-000000000001', 'Second milestone, sequence 1', 'created', '2026-03-11T07:00:00Z', 'feature', 1, 'normal'),
 ('77000000-0000-4000-8000-00000000000e', '77777777-7777-4777-8777-777777777777', NULL, 'No milestone, sequence 1', 'created', '2026-03-11T06:00:00Z', NULL, 1, 'normal'),
 ('88000000-0000-4000-8000-00000000000a', '88888888-8888-4888-8888-888888888888', 'dddddddd-0000-4000-8000-000000000001', 'Waits for the second', 'created', '2026-03-12T10:00:00Z', 'feature', 1, 'normal'),
 ('88000000-0000-4000-8000-00000000000b', '88888888-8888-4888-8888-888888888888', 'dddddddd-0000-4000-8000-000000000001', 'Open, nothing waits on it', 'created', '2026-03-12T11:00:00Z', 'feature', 2, 'normal'),
 ('88000000-0000-4000-8000-00000000000c', '88888888-8888-4888-8888-888888888888', 'dddddddd-0000-4000-8000-000000000001', 'Closed blocker', 'closed', '2026-03-12T09:00:00Z', 'feature', 0, 'normal'),
 ('99000000-0000-4000-8000-00000000000a', '99999999-9999-4999-8999-999999999999', NULL, 'Blocked by a blocked work order', 'created', '2026-03-13T10:00:00Z', 'feature', 1, 'normal'),
 ('99000000-0000-4000-8000-00000000000b', '99999999-9999-4999-8999-999999999999', NULL, 'The blocker', 'blocked', '2026-03-13T09:00:00Z', 'feature', 2, 'normal');

INSERT INTO work_order_dependencies (work_order_id, depends_on_id, created_at) VALUES
 ('77000000-0000-4000-8000-00000000000d', '00000001-0000-4000-8000-000000000001', '2026-03-11T11:00:00.000Z'),
 ('88000000-0000-4000-8000-00000000000a', '88000000-0000-4000-8000-00000000000b', '2026-03-12T12:00:00.000Z'),
 ('88000000-0000-4000-8000-00000000000a', '88000000-0000-4000-8000-00000000000c', '2026-03-12T12:00:01.000Z'),
 ('99000000-0000-4000-8000-00000000000a', '99000000-0000-4000-8000-00000000000b', '2026-03-13T11:00:00.000Z');

INSERT INTO business_design_briefs (brief_id, project_id, status, purpose, audience, tone, design_system, font_pairing, brand_tokens, raw_output, created_at, updated_at) VALUES
 ('db000001-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'locked', 'An older locked brief', 'Developers', 'Plain', 'none', NULL, '{"primary": "#112233"}', 'raw output is never printed', '2026-05-01T00:00:00Z', '2026-05-02T00:00:00Z'),
 ('db000001-0000-4000-8000-000000000002', '11111111-1111-4111-8111-111111111111', 'draft', 'The newer draft ' || char(233), NULL, 'Warm ' || char(128512), NULL, 'Inter / Lora', NULL, NULL, '2026-05-10T00:00:00Z', '2026-05-10T00:00:00Z'),
 ('db000001-0000-4000-8000-000000000003', '22222222-2222-4222-8222-222222222222', 'locked', 'Locked brief of Beta', 'Everyone', 'Calm', 'material', 'Roboto', '{}', NULL, '2026-05-03T00:00:00Z', '2026-05-03T00:00:00Z'),
 (NULL, '44444444-4444-4444-8444-444444444444', 'draft', 'A row whose id is NULL', NULL, NULL, NULL, NULL, NULL, NULL, '2026-05-04T00:00:00Z', '2026-05-04T00:00:00Z');

-- A project whose in-progress and created work orders tie on every term but one: a milestone
-- with no order sorts after one with an order, and age breaks the last tie.
INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at, client_id) VALUES
 ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'Tied in progress', 'In-progress ordering', 'active', '2026-02-08T09:00:00Z', '2026-02-08T09:00:00Z', NULL),
 ('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'Tied created', 'No milestone at all', 'active', '2026-02-09T09:00:00Z', '2026-02-09T09:00:00Z', NULL);

INSERT INTO business_milestones (milestone_id, project_id, title, status, created_at, updated_at, order_index) VALUES
 ('eeeeeeee-0000-4000-8000-000000000001', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'Unordered', 'pending', '2026-02-08T10:00:00Z', '2026-02-08T10:00:00Z', NULL),
 ('eeeeeeee-0000-4000-8000-000000000002', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'Ordered', 'pending', '2026-02-08T11:00:00Z', '2026-02-08T11:00:00Z', 1);

INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, status, created_at, work_order_type, sequence_order, priority) VALUES
 ('aa000000-0000-4000-8000-000000000001', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'eeeeeeee-0000-4000-8000-000000000001', 'In progress, unordered milestone', 'in_progress', '2026-03-14T08:00:00Z', 'feature', 1, 'normal'),
 ('aa000000-0000-4000-8000-000000000002', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'eeeeeeee-0000-4000-8000-000000000002', 'In progress, ordered, newer', 'in_progress', '2026-03-14T11:00:00Z', 'feature', 1, 'normal'),
 ('aa000000-0000-4000-8000-000000000003', 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'eeeeeeee-0000-4000-8000-000000000002', 'In progress, ordered, older', 'in_progress', '2026-03-14T09:00:00Z', 'feature', 1, 'normal'),
 ('bb000000-0000-4000-8000-000000000001', 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', NULL, 'No milestone, newer', 'created', '2026-03-15T10:00:00Z', 'feature', 1, 'normal'),
 ('bb000000-0000-4000-8000-000000000002', 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', NULL, 'No milestone, older', 'created', '2026-03-15T09:00:00Z', 'feature', 1, 'normal');

-- A profile that is neither active nor archived, and newer than every active one.
INSERT INTO business_profiles (profile_id, client_id, name, claude_config_dir, mcp_client_name, status, created_at, updated_at) VALUES
 ('pf000001-0000-4000-8000-000000000005', 'zoe-co', 'Paused, newest', NULL, NULL, 'paused', '2026-04-02T00:00:00Z', '2026-04-10T00:00:00Z');
