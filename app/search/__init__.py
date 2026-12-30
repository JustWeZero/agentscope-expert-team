"""Personal search reads live, completed turns. There is no second copy to erase."""

from pydantic import BaseModel, ConfigDict, Field

from contracts.tasks import Id


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f]+$")
    before: Id | None = None


def find(db, scope, query: Query):
    rows = db.execute(
        """WITH matches AS (
              SELECT h.scope_id,h.root_id,h.conversation_id,c.title,
                     CASE WHEN strpos(lower(h.message), lower(%(q)s)) > 0 THEN h.message
                          WHEN strpos(lower(h.answer), lower(%(q)s)) > 0 THEN h.answer
                          ELSE c.title END AS matched
              FROM visible_exchange h JOIN conversation c USING(scope_id,conversation_id)
              WHERE h.scope_id=%(scope)s AND h.root_id<%(before)s AND (
                 strpos(lower(h.message), lower(%(q)s)) > 0 OR
                 strpos(lower(h.answer), lower(%(q)s)) > 0 OR
                 strpos(lower(c.title), lower(%(q)s)) > 0)
              ORDER BY h.root_id DESC LIMIT 21
           )
           SELECT root_id,conversation_id,coalesce(title,(
                    SELECT left(v.message,80) FROM root_task r JOIN revision v USING(scope_id,root_id,revision_no)
                    WHERE (r.scope_id,r.conversation_id)=(m.scope_id,m.conversation_id)
                    ORDER BY r.root_id LIMIT 1)),
                  substr(matched, greatest(1,strpos(lower(matched), lower(%(q)s))-12),144),
                  (SELECT t.ready_at FROM task t WHERE (t.scope_id,t.root_id)=(m.scope_id,m.root_id)
                   ORDER BY t.task_id LIMIT 1)
           FROM matches m ORDER BY root_id DESC""",
        {"scope": scope, "q": query.text, "before": int(query.before or 2**63 - 1)},
    ).fetchall()
    return {
        "items": [
            {
                "root_id": str(root),
                "conversation_id": str(cid),
                "title": title,
                "snippet": snippet,
                "time": submitted.isoformat(),
            }
            for root, cid, title, snippet, submitted in rows[:20]
        ],
        "before": str(rows[19][0]) if len(rows) > 20 else None,
    }
