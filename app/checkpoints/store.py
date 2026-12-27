"""Private S3 bucket, single immutable PUT, full read-back and orphan sweep."""

from hashlib import sha256

from botocore.exceptions import BotoCoreError, ClientError
from psycopg.pq import TransactionStatus

from .payload import Blocked


class Store:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    def put(self, key: str, data: bytes) -> None:
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=key, Body=data, IfNoneMatch="*"
            )
        except (BotoCoreError, ClientError, OSError):
            raise Blocked("object upload failed") from None

    def get(self, key: str, digest: str, size: int) -> bytes:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            with response["Body"] as body:
                if response.get("ContentLength") != size:
                    raise Blocked("object length mismatch")
                data = body.read()
        except (BotoCoreError, ClientError, OSError) as error:
            if (
                isinstance(error, ClientError)
                and error.response["ResponseMetadata"]["HTTPStatusCode"] == 404
            ):
                raise Blocked("object missing") from None
            raise Blocked("object unavailable") from None
        if len(data) != size or sha256(data).hexdigest() != digest:
            raise Blocked("object integrity failure")
        return data

    def sweep(self, db, *, scan_bucket=True) -> list[str]:
        """Collect expired uploads. A full inventory also finds delayed orphan PUTs."""
        if not db.autocommit or db.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("collection requires an idle autocommit connection")
        inventory = []
        if scan_bucket:
            pages = self.client.get_paginator("list_objects_v2")
            for prefix in ("manifest/v1/", "data/v1/"):
                for page in pages.paginate(Bucket=self.bucket, Prefix=prefix):
                    inventory.extend(i["Key"] for i in page.get("Contents", []))
        keys = [
            row[0]
            for row in db.execute("SELECT collect_uploads(%s::text[])", (inventory,))
        ]
        for key in keys:
            self.client.delete_object(Bucket=self.bucket, Key=key)
        if keys:
            db.execute("SELECT finish_collection(%s::text[])", (keys,))
        return keys
