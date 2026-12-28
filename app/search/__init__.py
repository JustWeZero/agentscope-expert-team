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
              SELECT h.root_id, h.conversation_id, coalesce(c.title,left(h.message,80)) AS title,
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
           SELECT root_id,conversation_id,title,
                  substr(matched, greatest(1,strpos(lower(matched), lower(%(q)s))-30),160)
           FROM matches ORDER BY root_id DESC""",
        {"scope": scope, "q": query.text, "before": int(query.before or 2**63 - 1)},
    ).fetchall()
    return {
        "items": [
            {
                "root_id": str(root),
                "conversation_id": str(cid),
                "title": title,
                "snippet": snippet,
            }
            for root, cid, title, snippet in rows[:20]
        ],
        "before": str(rows[19][0]) if len(rows) > 20 else None,
    }
