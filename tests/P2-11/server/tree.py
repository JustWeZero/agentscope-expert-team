"""A fixed branching dispatch for graph verification before supervisor admission."""


def seed(db, root, role, unused=None):
    with db.transaction():
        sid, top, cid, rev, epoch = db.execute(
            """SELECT t.scope_id,t.task_id,r.conversation_id,r.revision_no,r.stop_epoch
               FROM root_task r JOIN task t USING(scope_id,root_id,revision_no)
               WHERE r.root_id=%s AND r.state IN ('active','waiting')""",
            (int(root),),
        ).fetchone()
        nodes = {"top": top}
        for name, parent in (("left", top), ("right", top), ("leaf", None)):
            tid = db.execute(
                """INSERT INTO task(scope_id,root_id,revision_no,stop_epoch,resource_id,version)
                VALUES(%s,%s,%s,%s,%s,%s) RETURNING task_id""",
                (sid, root, rev, epoch, *role),
            ).fetchone()[0]
            nodes[name] = tid
            db.execute(
                "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES (%s,%s,1)",
                (sid, tid),
            )
            db.execute(
                "INSERT INTO event(scope_id,task_id,attempt_no,kind) VALUES (%s,%s,1,'task.submitted')",
                (sid, tid),
            )
            if name != "right":
                instance = db.execute(
                    """INSERT INTO chat_instance(scope_id,conversation_id,resource_id,version)
                    VALUES(%s,%s,%s,%s) RETURNING instance_id""",
                    (sid, cid, *role),
                ).fetchone()[0]
            db.execute(
                "INSERT INTO task_instance VALUES (%s,%s,%s)", (sid, tid, instance)
            )
            db.execute(
                "INSERT INTO task_edge VALUES (%s,%s,%s,%s,%s,'delegate')",
                (sid, root, rev, parent or nodes["left"], tid),
            )
        db.execute(
            "INSERT INTO task_edge VALUES (%s,%s,%s,%s,%s,'depends')",
            (sid, root, rev, nodes["leaf"], nodes["right"]),
        )
        for candidate in (role, unused):
            if candidate:
                db.execute(
                    "INSERT INTO task_role_candidate VALUES (%s,%s,%s,%s)",
                    (sid, top, *candidate),
                )
        return nodes
