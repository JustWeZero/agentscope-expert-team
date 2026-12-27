DROP INDEX lease_events;
CREATE UNIQUE INDEX lease_events ON event (scope_id, task_id, attempt_no, kind, lease_epoch)
    WHERE lease_epoch IS NOT NULL AND kind NOT IN ('step.completed','expert.delta','expert.reasoning');
