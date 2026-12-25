---
name: verify-worker-lease
description: Exhaustively check worker lease admission when changing server/m1/runs.py valid, _live, job identity, or m1 run, node and attempt columns.
---

Run from the repository root in PowerShell with Python 3.12.10, psycopg 3.3.11
and PostgreSQL 17.12 (the verified versions). Use the project virtual environment.
Like tests/m1/conftest.py, the checker uses M1_TEST_DSN or the local m1-test.dsn
under .data/m2 or .data. Use only a disposable test database. Missing access
is a failed check. The tables are temporary and the transaction rolls back.

    .venv\Scripts\python.exe .agents/skills/verify-worker-lease/check.py

A job passes valid exactly when it matches the running job and owns the
unfinished, unexpired lease in this finite domain. A false positive could let
a stale worker submit results after cancellation or reassignment.

## Coverage and sync

No HEAD at initial verification. The baseline Git blob for server/m1/runs.py
is 0bcbfc23e870d38f8b409235947841a26ba5d413. Compare with
`git hash-object server/m1/runs.py`. After the first commit, record the reviewed
commit here and use git diff against it. Advance only after reviewing the
mapping and rerunning both a negative control and the clean check.

- check.py calls server/m1/runs.py valid and _live, including both real SQL
  queries. The fixture uses claim's snapshot digest convention. Compare the
  projected columns with migrations and claim whenever their definitions change.
- One run (RUNNING/CANCELLED), one node (LEASED/READY), one attempt (finished
  or open, lease one day before or after transaction start). For each, enumerate
  all match/mismatch combinations of tenant, run_id, subject, mode, role, epoch,
  spec_version, attempt_id, worker and snapshot. Expect 1 accept in 16,384 cases.
- Assume _runnable succeeds (permission and run deadline). The fixture fixes matching
  node/attempt join keys. It excludes competing transactions, schema constraints,
  the exact time boundary, downstream writes and checks for caller bypasses.
  This checks the gate, not the entire completion or recovery protocol.

## Investigate a failure

Read changed as fields replaced by other in check.py. Reconstruct the printed
state and compare it to claim and the migrations. If reachable, report the job,
stored state and unexpected decision. If the fixture drifted, update its columns
and values. Change the expected predicate only for an intentional contract
change and document it here. Never suppress a failing case to obtain a pass.

Negative control in a scratch copy of server/m1/runs.py only: remove
`AND lease_until>clock_timestamp()` in _live. Run the same command in that copy.
A matching worker lets its lease expire while the node stays LEASED. The broken
gate accepts it. Expect expired=True, changed=[], actual=True and exit 1.
Discard the scratch copy and rerun the original.

