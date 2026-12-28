-- A sealed decision points at the specific receipt that changed the plan.
ALTER TABLE supervisor_decision DROP CONSTRAINT supervisor_decision_action_check,
    ADD COLUMN basis_id bigint,
    ADD COLUMN basis_attempt integer,
    ADD COLUMN affected bigint[],
    ADD CHECK (action IN ('delegate','recompute','wait','revise','deliver','stop')),
    ADD CHECK ((action='recompute' AND basis_id IS NOT NULL AND basis_attempt IS NOT NULL
                AND affected IS NOT NULL AND cardinality(affected)>0)
        OR (action<>'recompute' AND basis_id IS NULL AND basis_attempt IS NULL AND affected IS NULL)),
    ADD FOREIGN KEY(scope_id,basis_id,basis_attempt) REFERENCES attempt ON DELETE CASCADE;
