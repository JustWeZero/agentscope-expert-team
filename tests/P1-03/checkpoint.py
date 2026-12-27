import hashlib
import json
import os
import uuid
from collections import Counter

from cluster import BUCKET, client

DDL = """
create table job(id text primary key, owner_id text default 'u', session_id text default 's',
 head int default 0, allowed bool default true, running bool default true,
 attempt int default 1, revision int default 1, stop int default 0,
 generation int default 1, holder text default 'A', due timestamptz default now()+interval '10 minutes');
create table checkpoint(job text references job, step int, key text, digest text,
 primary key(job,step));
create table ref(job text, step int, key text, primary key(job,step,key),
 foreign key(job,step) references checkpoint on delete cascade);
create table event(job text, step int, primary key(job,step));
create table outbox(job text, step int, taken bool default false, primary key(job,step));
create table input(session_id text, target text, key text primary key);
create table operation(job text, step int, state text, receipt text, primary key(job,step));
"""


def sha(b):
    return hashlib.sha256(b).hexdigest()


def encode(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":")).encode()


class Blocked(Exception):
    pass


class Store:
    def __init__(self, root=None):
        self.root = root
        self.s = None if root else client()
        self.stats = Counter()

    def put(self, key, data):
        if self.root:
            path = self.root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        else:
            self.s.put_object(Bucket=BUCKET, Key=key, Body=data, IfNoneMatch="*")
        self.stats.update(put=1, uploaded=len(data))

    def get(self, key, digest):
        if self.root:
            b = (self.root / key).read_bytes()
        else:
            b = self.s.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        self.stats.update(get=1, downloaded=len(b))
        if sha(b) != digest:
            raise Blocked("digest")
        return b

    def inventory(self, prefix=""):
        if self.root:
            return {
                p.relative_to(self.root).as_posix(): p.stat().st_size
                for p in (self.root / prefix).rglob("*")
                if p.is_file()
            }
        pages = self.s.get_paginator("list_objects_v2").paginate(
            Bucket=BUCKET, Prefix=prefix
        )
        return {o["Key"]: o["Size"] for page in pages for o in page.get("Contents", [])}


def base(job):
    return f"o/w/u/s/{job}/1/root/"


def load(c, store, job, user="u", task=None):
    row = c.execute(
        """select head,key,digest from job j left join checkpoint p
      on j.id=p.job and j.head=p.step where j.id=%s and owner_id=%s and allowed and id=%s""",
        (job, user, task or job),
    ).fetchone()
    if not row:
        raise Blocked("scope")
    n, k, h = row
    if not n:
        return 0, {}, {}
    prefix = base(job)
    if not k or not k.startswith(prefix + str(n) + "/"):
        raise Blocked("pointer")
    m = json.loads(store.get(k, h))
    if (m["format"], m["framework"], m["scope"], m["step"]) != (1, "2.0.13", prefix, n):
        raise Blocked("incompatible")
    files = {}
    for name, (key, digest, size) in m["entries"].items():
        if not key.startswith(prefix):
            raise Blocked("scope")
        files[name] = store.get(key, digest)
        if len(files[name]) != size:
            raise Blocked("size")
    return n, m["entries"], files


def save(c, store, job, n, files, old, mode="reuse", fault=None, hook=None):
    # Shared with other uploads, exclusive against sweep. No DB row lock during I/O.
    c.execute("select pg_advisory_lock_shared(103)")
    try:
        prefix = base(job) + str(n) + "/" + uuid.uuid4().hex + "/"
        entries = {}
        for name, b in files.items():
            h = sha(b)
            if mode == "reuse" and name in old and old[name][1] == h:
                key = old[name][0]
                if not key.startswith(base(job)):
                    raise Blocked("scope")
            else:
                key = prefix + h
                if fault == "during":
                    s = store.s
                    uid = s.create_multipart_upload(Bucket=BUCKET, Key=key)["UploadId"]
                    s.upload_part(
                        Bucket=BUCKET, Key=key, UploadId=uid, PartNumber=1, Body=b
                    )
                    os._exit(71)
                if key not in [e[0] for e in entries.values()]:
                    store.put(key, b if fault != "bad" else b + b"!")
            store.get(key, h)
            entries[name] = [key, h, len(b)]
        body = encode(
            {
                "format": 1,
                "framework": "2.0.13",
                "scope": base(job),
                "step": n,
                "entries": entries,
            }
        )
        k = prefix + "manifest"
        store.put(k, body)
        store.get(k, sha(body))
        if hook:
            hook()
        with c.transaction():
            c.execute("select id from job where id=%s for update", (job,))
            changed = c.execute(
                """update job set head=%s where id=%s and head=%s and allowed
             and running and owner_id='u' and session_id='s' and attempt=1 and revision=1
             and stop=0 and generation=1 and holder='A' and due>clock_timestamp()
             and not exists(select from operation where job=%s and step=%s and state!='received')""",
                (n, job, n - 1, job, n),
            )
            if not changed.rowcount:
                raise Blocked("fence")
            c.execute(
                "insert into checkpoint values(%s,%s,%s,%s)", (job, n, k, sha(body))
            )
            for key in {k} | {v[0] for v in entries.values()}:
                c.execute("insert into ref values(%s,%s,%s)", (job, n, key))
            c.execute("insert into event values(%s,%s)", (job, n))
            c.execute("insert into outbox(job,step) values(%s,%s)", (job, n + 1))
            if fault == "before":
                os._exit(72)
        if fault == "after":
            os._exit(73)
        return entries
    finally:
        c.execute("select pg_advisory_unlock_shared(103)")


def sweep(c, store, previous):
    with c.transaction():
        c.execute("select pg_advisory_xact_lock(103)")
        live = {
            r[0] for r in c.execute("select key from ref union select key from input")
        }
        inventory = set(store.inventory())
        assert live <= inventory
        dead = inventory - live
        for key in dead & previous:
            store.s.delete_object(Bucket=BUCKET, Key=key)
        left = set(store.inventory())
        assert left == inventory - (dead & previous)
        return dead, {
            "candidates": len(dead),
            "deleted": len(dead & previous),
            "orphans": len(left - live),
            "missing": len(live - left),
            "protected": len(live),
        }
