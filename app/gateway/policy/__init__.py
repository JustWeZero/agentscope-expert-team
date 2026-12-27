"""Intersect the immutable step, goal and trial constraints inside a lease."""

from dataclasses import dataclass

from contracts.models import Blocked

READ_ONLY_NATIVE = frozenset(
    {
        "calculate",
        "current_date",
        "inbox",
        "history",
        "instance_history",
        "search_memory",
        "recall",
        "file_list",
        "file_read",
        "file_search",
        "file_command",
    }
)


def preview_options(options):
    from contracts.agents import NativeRef

    return [
        item
        for item in options
        if not isinstance(item.ref, NativeRef) or item.ref.name in READ_ONLY_NATIVE
    ]


@dataclass(frozen=True)
class Policy:
    read_only: bool = False
    allowed_tools: frozenset[str] | None = None
    delegated: bool = False

    def permits(self, name: str, *, native=False) -> bool:
        if self.allowed_tools is not None and name not in self.allowed_tools:
            return False
        return not (native and self.read_only) or name in READ_ONLY_NATIVE

    def discovery(self, refs, skills):
        # The discovery wrapper never grants a capability of its own.
        return (
            tuple(ref for ref in refs if self.permits(ref.name)),
            skills if self.allowed_tools is None else (),
        )


def effective(db, msg) -> Policy:
    if (
        msg is None
        or not db.execute("SELECT to_regclass('public.task_tool_policy')").fetchone()[0]
    ):
        return Policy()
    row = db.execute(
        """SELECT read_only,allowed_tools,source_id FROM task_tool_policy
           WHERE (scope_id,task_id,attempt_no,root_id,revision_no,resource_id,version)
             =(%s,%s,%s,%s,%s,%s,%s) AND admitted""",
        (
            int(msg.scope_id),
            int(msg.task_id),
            msg.attempt_no,
            int(msg.root_id),
            msg.revision_no,
            int(msg.resource_id),
            msg.version,
        ),
    ).fetchone()
    if row is None:
        raise Blocked("forbidden")
    read_only, names, parent = row
    if (
        parent is not None
        and db.execute("SELECT to_regclass('task_barrier')").fetchone()[0]
    ):
        from app.tasks.edges import status

        gate = status(db, (int(msg.scope_id), int(msg.task_id), msg.attempt_no))
        if gate == "blocked":
            raise Blocked("forbidden")
        if gate == "waiting":
            # Preparation can use local reads. No remote capability or mutation
            # is advertised until every pinned prerequisite has succeeded.
            read_only = True
            names = (
                READ_ONLY_NATIVE
                if names is None
                else READ_ONLY_NATIVE.intersection(names)
            )
    return Policy(
        read_only, None if names is None else frozenset(names), parent is not None
    )


def current_plan(turn) -> bool:
    # The expert version is fixed by the dispatch. Older resources predate trials.
    row = turn.db.execute(
        """SELECT to_jsonb(r)->>'trial_id' FROM resource r
             WHERE (scope_id,resource_id)=(%s,%s)""",
        (turn.key[0], int(turn.msg.resource_id)),
    ).fetchone()
    if not row:
        return False
    if row[0] is None:
        return True
    return (
        turn.db.execute(
            """SELECT 1 FROM agent_trial_receipt r JOIN agent_trial_plan p USING(scope_id,plan_id)
           WHERE (r.scope_id,r.trial_id,r.root_id)=(%s,%s,%s)
             AND p.expires_at>clock_timestamp()""",
            (turn.key[0], int(row[0]), int(turn.msg.root_id)),
        ).fetchone()
        is not None
    )
