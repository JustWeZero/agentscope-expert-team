from uuid import UUID

from app import tools
from app.gateway.candidate import last_assistant
from app.runner import subcalls
from app.tools import native
from app.waits import resume


def park_before_tools(turn, state, step):
    calls = last_assistant(state)["tool_calls"]
    with turn.authorized() as scope:
        pending = []
        questions = []
        for item, call in zip(state.pending, calls, strict=True):
            binding = turn.tools[item.name]
            if not isinstance(binding, native.Native) or binding.name not in (
                "ask_user",
                "read_job",
                "read_job_child",
                "yield_execution",
            ):
                continue
            tools.authorize(turn, scope, binding)
            query = tools.validate(binding, call)
            if query is None:
                continue
            if binding.name == "ask_user":
                if native.question_answer(turn, scope, item.id) is None:
                    questions.append((item.id, query))
            elif binding.name == "yield_execution":
                if not resume.yielded(turn, item.id):
                    pending.append(resume.Item(item.id, "yield"))
            else:
                from app.jobs import native as jobs

                if binding.name == "read_job":
                    job_id = UUID(query.job_id)
                    if jobs.available(turn, scope, job_id):
                        continue
                else:
                    job_id = subcalls.pending(turn, scope, query)
                    if job_id is None:
                        continue
                pending.append(resume.Item(item.id, "job", job_id=job_id))
        if not (pending or questions):
            return False

        def items(version):
            return [
                *pending,
                *(
                    resume.Item(
                        call_id,
                        "question",
                        question_id=native.question(
                            turn,
                            scope,
                            call_id,
                            query,
                            version,
                        ),
                    )
                    for call_id, query in questions
                ),
            ]

        resume.park(turn, step, state, items)
        return True
