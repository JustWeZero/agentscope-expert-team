-- Optional subsets of the inclusive provider totals. NULL is not a measured zero.
ALTER TABLE model_call
    ADD COLUMN cached_tokens bigint,
    ADD COLUMN reasoning_tokens bigint,
    ADD COLUMN estimated boolean NOT NULL DEFAULT false,
    ADD CHECK (cached_tokens IS NULL OR (input_tokens IS NOT NULL AND cached_tokens BETWEEN 0 AND input_tokens)),
    ADD CHECK (reasoning_tokens IS NULL OR (output_tokens IS NOT NULL AND reasoning_tokens BETWEEN 0 AND output_tokens)),
    ADD CHECK (NOT estimated OR input_tokens IS NOT NULL);
DROP TRIGGER fixed_intent ON model_call;
CREATE TRIGGER fixed_intent BEFORE UPDATE ON model_call FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('outcome','finished_at','provider_request_id','generation_id',
        'first_ms','provider_ms','input_tokens','output_tokens','response_hash','retry_safe',
        'cached_tokens','reasoning_tokens','estimated');

-- Each attempt is visible even when an external executor reported nothing.
-- Include prior revisions and epochs. No provider or gateway IDs in this projection.
CREATE VIEW personal_usage WITH (security_barrier=true) AS
    SELECT t.root_id,t.revision_no,t.task_id,t.resource_id,t.version,a.attempt_no,
           CASE WHEN t.attempt_no=a.attempt_no THEN t.state ELSE 'retried' END AS state,
           c.trial_id IS NOT NULL AS trial,m.request_id IS NOT NULL AND NOT m.retry_safe AS sent,
           m.purpose,m.retry_of IS NOT NULL AS retry,m.retry_safe,m.started_at,m.finished_at,
           m.input_tokens,m.output_tokens,m.cached_tokens,m.reasoning_tokens,m.estimated,
           g.request_id IS NOT NULL AS late_guide
      FROM membership u JOIN workspace w USING(org_id,workspace_id)
      JOIN task t USING(scope_id) JOIN root_task r USING(scope_id,root_id)
      JOIN conversation c USING(scope_id,conversation_id)
      JOIN attempt a ON (a.scope_id,a.task_id)=(t.scope_id,t.task_id)
      LEFT JOIN model_call m ON (m.scope_id,m.task_id,m.attempt_no)=(a.scope_id,a.task_id,a.attempt_no)
      LEFT JOIN guide_finalization g ON m.purpose='continuation' AND m.call_path='root' AND
          (g.scope_id,g.task_id,g.attempt_no,g.step_no)=(m.scope_id,m.task_id,m.attempt_no,m.step_no-1)
     WHERE u.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
       AND u.enabled AND w.archived_at IS NULL
       AND (c.trial_id IS NULL OR EXISTS (
            SELECT FROM agent_trial_index x WHERE (x.scope_id,x.trial_id)=(c.scope_id,c.trial_id)
       ));

-- Only a model actually supplied by the current workspace gives its administrator
-- access to receipts. The immutable binding fixes the source edition at dispatch.
CREATE VIEW shared_usage WITH (security_barrier=true) AS
    SELECT x.asset_id,x.source_version AS version,s.name,u.principal_id,
           c.trial_id IS NOT NULL AS trial,m.request_id,m.provider_request_id,
           NOT m.retry_safe AS sent,m.purpose,m.retry_of IS NOT NULL AS retry,m.retry_safe,
           m.started_at,m.finished_at,m.input_tokens,m.output_tokens,
           m.cached_tokens,m.reasoning_tokens,m.estimated,g.request_id IS NOT NULL AS late_guide
      FROM membership viewer
      JOIN workspace w USING(org_id,workspace_id)
      JOIN space_reference x USING(org_id,workspace_id)
      JOIN space_resource s USING(org_id,workspace_id,asset_id)
      JOIN model_binding b ON (b.scope_id,b.model_id,b.model_version)=(x.scope_id,x.resource_id,x.version)
      JOIN model_call m ON (m.scope_id,m.binding_ref)=(b.scope_id,b.binding_ref)
      LEFT JOIN guide_finalization g ON m.purpose='continuation' AND m.call_path='root' AND
          (g.scope_id,g.task_id,g.attempt_no,g.step_no)=(m.scope_id,m.task_id,m.attempt_no,m.step_no-1)
      JOIN membership u ON u.scope_id=m.scope_id
      JOIN task t ON (t.scope_id,t.task_id)=(m.scope_id,m.task_id)
      JOIN root_task r ON (r.scope_id,r.root_id)=(t.scope_id,t.root_id)
      JOIN conversation c ON (c.scope_id,c.conversation_id)=(r.scope_id,r.conversation_id)
     WHERE viewer.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
       AND viewer.enabled AND viewer.is_admin AND w.archived_at IS NULL
       AND w.kind<>'personal' AND s.kind='model';

-- Merge overlapping [start, end) intervals before adding elapsed time.
CREATE FUNCTION usage_ms(spans tstzmultirange) RETURNS bigint
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT coalesce(round(sum(extract(epoch FROM upper(r)-lower(r)))*1000),0)::bigint
    FROM unnest(spans) AS ranges(r)
$$;
REVOKE ALL ON FUNCTION usage_ms(tstzmultirange) FROM PUBLIC;
