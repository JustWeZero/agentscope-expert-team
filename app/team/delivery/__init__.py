"""Seal only verified versions. A rejected comparison never becomes user-facing text."""

from dataclasses import dataclass, replace
from psycopg.types.json import Jsonb

from app import files, goals
from app.identity import Rejected
from app.team.policy import assess


@dataclass
class Review:
    sources: list
    gaps: list
    fixed: dict | None = None

    @property
    def state(self):
        if not self.gaps:
            return "done"
        return "partial" if self.sources else "failed"


def _ref(turn, key, task, attempt, event, pinned):
    return dict(
        key=key,
        root_id=turn.msg.root_id,
        revision_no=turn.msg.revision_no,
        task_id=str(task),
        attempt_no=attempt,
        ref=str(event),
        version=1,
        files=pinned,
    )


def _versions(turn):
    # A later unrelated publication must not silently replace a delivered version.
    return turn.db.execute(
        """
        SELECT DISTINCT w.task_id,w.attempt_no,f.name,v.file_id,v.version,v.object_key,
            v.digest,v.size_bytes,v.conflict,v.merged_into,f.mime
        FROM result_files w JOIN work_file f USING(scope_id,root_id,file_id)
        JOIN work_version v ON (v.scope_id,v.root_id,v.file_id,v.version)=(w.scope_id,w.root_id,w.file_id,w.version)
        WHERE (w.scope_id,w.root_id)=(%s,%s)
          AND (v.writer_task IS NULL OR EXISTS(SELECT FROM work_authors a
             WHERE (a.scope_id,a.root_id,a.task_id)=(v.scope_id,v.root_id,v.writer_task) AND a.editable))
        ORDER BY v.file_id,v.version""",
        (turn.key[0], int(turn.msg.root_id)),
    ).fetchall()


def review(turn, doc, options, receipts, evidence, inherited_sources):
    db = turn.db
    sid = turn.key[0]
    root = int(turn.msg.root_id)
    versions = _versions(turn)
    required = {step.key: step.required_files for step in doc.team.steps}
    sources = list(inherited_sources)
    issues = []
    fixed = None

    def missing(key, reason, next_step):
        issues.append(dict(key=key, reason=reason, next_step=next_step))

    for _, key, tid, attempt, state, answer, _ in receipts:
        if state != "done" or not answer or key not in evidence:
            continue
        event = db.execute(
            """SELECT o.event_id FROM expert_output o JOIN task t USING(scope_id,task_id,attempt_no)
              JOIN preset_release p USING(scope_id,resource_id,version)
              WHERE (t.scope_id,t.root_id,t.task_id,t.attempt_no,t.revision_no)=(%s,%s,%s,%s,%s)
              AND t.state='done' AND p.available AND o.final_request_id IS NOT NULL""",
            (sid, root, int(tid), attempt, turn.msg.revision_no),
        ).fetchone()
        if not event:
            evidence.pop(key)
            continue
        pinned = []
        documents = {}
        for (
            owner,
            n,
            name,
            fid,
            version,
            obj,
            digest,
            size,
            conflict,
            merged,
            mime,
        ) in versions:
            if (owner, n) != (int(tid), attempt):
                continue
            if conflict:
                if not merged and any(r.name == name for r in required.get(key, ())):
                    missing(
                        key,
                        f"「{name}」第 {version} 版的修改未合入",
                        "核对冲突版本，合并缺项后另开目标。",
                    )
                continue
            pinned = [f for f in pinned if f["file_id"] != str(fid)]
            pinned.append(dict(name=name, file_id=str(fid), version=version))
            if any(r.name == name for r in required.get(key, ())) and mime.startswith(
                "text/"
            ):
                try:
                    documents[name] = files.read(
                        files.Content(obj, digest, size)
                    ).decode("utf8")
                except (Rejected, UnicodeError):
                    documents.pop(name, None)
        evidence[key] = replace(evidence[key], files=documents)
        source = _ref(turn, key, tid, attempt, event[0], pinned)
        sources.append(source)
        if required.get(key) and pinned:
            fixed = source
    if receipts and not sources and not doc.team.steps:
        missing("分工", "没有可交付的成功成果。", "检查失败原因后另开目标。")
    for gap in assess(doc, options, evidence):
        key = next(
            (s.key for s in doc.team.steps if gap.startswith(s.key + " ")), "交付"
        )
        todo = "补齐材料后另开目标，并选用仍适用的成果版本。"
        if "共同条件" in gap:
            actual = []
            for name, fact in evidence.items():
                fields = "、".join(
                    f"{k} {fact.inputs[k] if fact.inputs.get(k) is not None else '未知'}"
                    for k in doc.team.common_conditions
                )
                actual.append(f"{name}（{fields}）")
            gap += "。" + "、".join(actual)
            todo = "先确认共同条件，再更新不一致的分支。"
        elif "文件" in gap:
            todo = "检查文件版本和未合入的修改，补齐必需内容。"
        missing(key, gap, todo)
    if goals.pending(db, sid, root):
        missing("写入", "存在结果未知的写入。", "只按原操作号核实，请勿重新提交。")
    if fixed and all(s["files"] == fixed["files"] for s in sources):
        return Review(sources, issues, fixed)
    return Review(sources, issues)


def seal(turn):
    result = turn.delivery
    final = None
    if result.state == "done":
        event = turn.db.execute(
            "SELECT event_id FROM expert_output WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s) AND final_request_id IS NOT NULL",
            turn.key,
        ).fetchone()[0]
        final = result.fixed or _ref(
            turn, "主管答复", turn.key[1], turn.key[2], event, []
        )
    elif result.sources:
        final = result.sources[0]
    turn.db.execute(
        """INSERT INTO team_delivery(scope_id,root_id,revision_no,task_id,attempt_no,state,requirements,sources,final_ref)
         VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            turn.key[0],
            int(turn.msg.root_id),
            turn.msg.revision_no,
            *turn.key[1:],
            result.state,
            Jsonb(result.gaps),
            Jsonb(result.sources),
            Jsonb(final) if final else None,
        ),
    )


def read(db, sid, roots):
    if not roots or not db.execute("SELECT to_regclass('team_delivery')").fetchone()[0]:
        return {}
    rows = db.execute(
        """
       SELECT d.root_id,d.state,d.requirements,d.sources,d.final_ref,
         goal_valid(d.scope_id,d.root_id) AND NOT EXISTS (
          SELECT FROM jsonb_array_elements(d.sources || jsonb_build_array(d.final_ref)) x
          WHERE x->>'ref' IS NOT NULL AND NOT EXISTS(
             SELECT FROM task t LEFT JOIN preset_release p USING(scope_id,resource_id,version)
             JOIN expert_output o USING(scope_id,task_id,attempt_no)
             WHERE (t.scope_id,t.root_id,t.task_id,t.attempt_no,t.revision_no,o.event_id)=
               (d.scope_id,(x->>'root_id')::bigint,(x->>'task_id')::bigint,(x->>'attempt_no')::int,
                (x->>'revision_no')::int,(x->>'ref')::bigint)
             AND (p.available OR (p.resource_id IS NULL AND t.root_id=d.root_id AND t.task_id<>d.task_id
                  AND nullif(current_setting('app.trial_id',true),'') IS NOT NULL
                  AND published_source_available(t.scope_id,t.resource_id,t.version)))
             AND t.state='done' AND o.final_request_id IS NOT NULL
             AND goal_task_valid(t.scope_id,t.task_id)))
       FROM team_delivery d JOIN root_task r USING(scope_id,root_id,revision_no)
       WHERE d.scope_id=%s AND d.root_id=ANY(%s)""",
        (sid, roots),
    )
    result = {}
    for root, state, gaps, sources, final, valid in rows:
        if not valid:
            gaps = [
                dict(
                    key="来源",
                    reason="引用版本的访问权限已失效。",
                    next_step="请核对授权后另开目标。",
                )
            ]
            final = None
            sources = []
        result[root] = dict(
            unmet_requirements=gaps, final_result_ref=final, sources=sources
        )
    return result
