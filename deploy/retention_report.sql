-- Read-only retention and stuck-work report for the phase-two schema.
-- This file never deletes data. An operator must review any cleanup separately
-- and must not remove event_fingerprint or issue_guard rows while the source
-- webhook secret is still accepted.

\pset pager off

SELECT 'events_older_than_7d' AS metric, count(*) AS value
FROM reporelay_phase2.event_inbox
WHERE received_at < now() - interval '7 days'
UNION ALL
SELECT 'audit_older_than_30d', count(*)
FROM reporelay_phase2.audit
WHERE created_at < now() - interval '30 days'
UNION ALL
SELECT 'evidence_older_than_30d', count(*)
FROM reporelay_phase2.evidence
WHERE ticket_id IN (
    SELECT id FROM reporelay_phase2.ticket
    WHERE updated_at < now() - interval '30 days'
)
UNION ALL
SELECT 'pending_events_older_than_5m', count(*)
FROM reporelay_phase2.event_inbox
WHERE state = 'pending'
  AND route_available_at < now() - interval '5 minutes'
UNION ALL
SELECT 'blocked_tickets', count(*)
FROM reporelay_phase2.ticket
WHERE state = 'blocked'
UNION ALL
SELECT 'running_assignments_with_expired_lease', count(*)
FROM reporelay_phase2.assignment
WHERE state = 'running'
  AND lease_expires_at < now()
UNION ALL
SELECT 'unknown_operations', count(*)
FROM reporelay_phase2.operation
WHERE status = 'unknown'
UNION ALL
SELECT 'dedup_fingerprints_retained', count(*)
FROM reporelay_phase2.event_fingerprint
UNION ALL
SELECT 'issue_guards_retained', count(*)
FROM reporelay_phase2.issue_guard;

-- Recent failed/blocked work for operator review.
SELECT issue_number, state, reason_code, result, updated_at
FROM reporelay_phase2.ticket
WHERE state IN ('blocked', 'failed')
ORDER BY updated_at DESC
LIMIT 20;
