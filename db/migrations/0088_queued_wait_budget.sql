-- resume_attempt_clock already resumes the budget on ready -> running.
DROP TRIGGER resume_clock ON task;

-- Pause waits queued under the old trigger without refunding earlier execution.
UPDATE execution_budget b
   SET stopped_at = t.ready_at
  FROM task t
 WHERE (b.scope_id,b.task_id) = (t.scope_id,t.task_id)
   AND t.state = 'ready' AND b.stopped_at IS NULL
   AND EXISTS (
       SELECT FROM execution_wait w
        WHERE (w.scope_id,w.task_id,w.attempt_no,w.parked_epoch) =
              (t.scope_id,t.task_id,t.attempt_no,t.lease_epoch)
          AND w.ready_at IS NOT NULL AND w.resumed_epoch IS NULL
   );
