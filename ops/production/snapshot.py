"""Read-only verification of paired PostgreSQL and S3 snapshots."""

import json
from hashlib import sha256

import psycopg
from psycopg import sql


def table_digest(db, name):
    digest = sha256()
    count = 0
    with db.cursor(name="rows") as rows:
        rows.execute(
            sql.SQL(
                "SELECT sha256(convert_to(to_jsonb(t)::text,'UTF8')) FROM {} t ORDER BY 1"
            ).format(sql.Identifier("public", name))
        )
        for (value,) in rows:
            digest.update(value)
            count += 1
    return [count, digest.hexdigest()]


def inventory(db, store):
    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    db.execute("SET LOCAL TIME ZONE 'UTC'")
    version = db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
    tables = {}
    for (name,) in db.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1"
    ):
        tables[name] = table_digest(db, name)

    references = db.execute("""
        SELECT object_key, sha256, bytes FROM stored_object
        UNION ALL SELECT object_key, digest, size_bytes FROM input_file
        UNION ALL SELECT object_key, digest, size_bytes FROM work_version
        ORDER BY 1
    """)
    objects = {}
    for key, digest, size in references:
        if key in objects and objects[key] != (digest.hex(), size):
            raise ValueError("conflicting object references")
        objects[key] = (digest.hex(), size)
    for key, (digest, size) in objects.items():
        store.get(key, digest, size)
    for key, digest, size, entries in db.execute("""
        SELECT manifest_key,c.sha256,c.bytes,
            (SELECT jsonb_object_agg(r.logical_name,jsonb_build_array(
                r.object_key,encode(o.sha256,'hex'),o.bytes))
             FROM object_ref r JOIN stored_object o USING(scope_id,task_id,object_key)
             WHERE (r.scope_id,r.task_id,r.attempt_no,r.call_path,r.step_no)=
                   (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.step_no))
        FROM checkpoint c ORDER BY manifest_key
    """):
        body = store.get(key, digest.hex(), size)
        if json.loads(body)["entries"] != entries:
            raise ValueError("manifest references differ from PostgreSQL")
        objects[key] = (digest.hex(), size)
    return {
        "postgres": db.info.server_version,
        "schema": version,
        "tables": tables,
        "objects": len(objects),
        "bytes": sum(size for _, size in objects.values()),
        "object_index": sha256(
            json.dumps(objects, sort_keys=True).encode()
        ).hexdigest(),
    }


if __name__ == "__main__":
    from deploy.compose.service import dsn, storage

    with psycopg.connect(dsn("postgres")) as connection:
        print(json.dumps(inventory(connection, storage()), sort_keys=True))
