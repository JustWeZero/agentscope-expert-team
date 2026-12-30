"""Read-only rollups of the gateway's one-shot receipts."""

from psycopg.rows import dict_row

PAGE = 25
PERSONAL = "root_id,revision_no,task_id,resource_id,version,attempt_no,state"
SHARED = "asset_id,version,name"
COUNTERS = ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens")
PURPOSES = {
    "initial": "purpose='initial'",
    "continuation": "purpose='continuation'",
    "tool_continuation": "purpose='continuation' AND NOT late_guide",
    "guide_continuation": "purpose='continuation' AND late_guide",
    "summary": "purpose='summary'",
    "retries": "retry",
}

# Both views join one-to-one from model_call.request_id. Do not group by a provider
# ID or epoch. Providers may omit IDs or reuse them across independent calls.
TOTALS = """
    count(*) FILTER (WHERE sent) AS calls,
    count(*) FILTER (WHERE retry_safe) AS pre_send,
    count(*) FILTER (WHERE retry_safe IS NULL) AS missing_attempts,
    count(*) FILTER (WHERE sent AND input_tokens IS NULL) AS unknown,
    count(*) FILTER (WHERE sent AND input_tokens IS NULL AND finished_at IS NULL) AS in_progress,
    count(*) FILTER (WHERE sent AND estimated) AS estimated,
    count(*) FILTER (WHERE sent AND NOT estimated AND input_tokens IS NOT NULL) AS reported,
    sum(input_tokens::numeric+output_tokens) FILTER (WHERE sent AND NOT estimated) AS reported_tokens,
    sum(input_tokens::numeric+output_tokens) FILTER (WHERE sent AND estimated) AS estimated_tokens,
    usage_ms(range_agg(tstzrange(started_at,greatest(finished_at,started_at),'[)'))
        FILTER (WHERE sent AND finished_at IS NOT NULL)) AS elapsed_ms,
""" + ", ".join(
    f"""CASE WHEN bool_and({column} IS NOT NULL OR retry_safe IS TRUE)
        THEN sum({column}) FILTER (WHERE sent) END AS {column}"""
    for column in COUNTERS
)
# Keep the complete counters nullable. The subtotal covers only recorded values,
# including measured zeroes, across the same snapshot and all pages.
TOTALS += (
    ", jsonb_build_object("
    + ", ".join(f"'{column}',sum({column}) FILTER (WHERE sent)" for column in COUNTERS)
    + ") AS subtotal"
)
# Cache reads and reasoning tokens are subsets of input and output respectively.
# Retries are also tagged by purpose. Never add either breakdown to billed totals.
TOTALS += "".join(
    f""", count(*) FILTER (WHERE sent AND {condition}) AS {name},
          CASE WHEN bool_and(input_tokens IS NOT NULL) FILTER (WHERE sent AND {condition})
               THEN sum(input_tokens::numeric+output_tokens) FILTER (WHERE sent AND {condition})
          END AS {name}_tokens"""
    for name, condition in PURPOSES.items()
)


def report(db, trial, offset, *, shared=False, root=None):
    keys = SHARED if shared else PERSONAL
    view = "shared_usage" if shared else "personal_usage"
    missing = ""
    if not shared and not trial:
        missing = ", (max(root_id) FILTER (WHERE retry_safe IS NULL))::text AS latest_missing"
    order = (
        "asset_id DESC,version DESC"
        if shared
        else "root_id DESC,task_id DESC,attempt_no DESC"
    )
    params = [trial]
    condition = ""
    if root is not None:
        condition = "AND root_id=%s"
        params.append(root)

    # Produce the total and one page from a single statement snapshot. Offsetting
    # the grouped rows must never skip the grand total or change its denominator.
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            f"""WITH groups AS (
                  SELECT {keys},grouping({keys})<>0 AS overall,{TOTALS}{missing}
                  FROM {view} WHERE trial=%s {condition}
                  GROUP BY GROUPING SETS ((),({keys}))
                )
                SELECT * FROM groups WHERE overall
                UNION ALL
                (SELECT * FROM groups WHERE NOT overall ORDER BY {order} LIMIT %s OFFSET %s)
                ORDER BY overall DESC,{order}""",
            (*params, PAGE + 1, offset),
        ).fetchall()
    total, *items = rows
    for key in keys.split(","):
        del total[key]
    del total["overall"]
    for item in items:
        del item["overall"]
        for key in ("asset_id",) if shared else ("root_id", "task_id", "resource_id"):
            item[key] = str(item[key])
    return {"total": total, "items": items[:PAGE], "has_more": len(items) > PAGE}


def receipts(db, trial, asset, version, offset, provider):
    params = [trial, asset, version]
    lookup = ""
    if provider is not None:
        lookup = "AND provider_request_id=%s"
        params.append(provider)
    with db.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            f"""SELECT principal_id::text, request_id::text,provider_request_id,
                       purpose,late_guide,retry,started_at,finished_at,
                       input_tokens,output_tokens,cached_tokens,reasoning_tokens,
                       CASE WHEN input_tokens IS NULL THEN 'unknown'
                            WHEN estimated THEN 'estimated' ELSE 'reported' END AS source
                  FROM shared_usage
                 WHERE trial=%s AND asset_id=%s AND version=%s AND sent {lookup}
                 ORDER BY started_at DESC,request_id DESC LIMIT %s OFFSET %s""",
            (*params, PAGE + 1, offset),
        ).fetchall()
    return {"items": rows[:PAGE], "has_more": len(rows) > PAGE}
