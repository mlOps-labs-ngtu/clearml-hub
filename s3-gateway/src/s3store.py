from __future__ import annotations

import logging
import typing

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from settings import Settings

log = logging.getLogger("s3store")


class S3Store:
    """S3/RustFS storage layer for the ClearML fileserver gateway."""

    def __init__(self, settings: Settings) -> None:
        if not settings.s3_endpoint_url:
            # Тихий fallback на дефолтный AWS endpoint — громко предупреждаем.
            log.warning(
                "s3_endpoint_url is empty — falling back to the default AWS S3 "
                "endpoint; set S3GW_S3_ENDPOINT_URL for a custom S3 (RustFS)"
            )
        self._bucket = settings.s3_bucket
        self._client = boto3.client(
            "s3",
            # Пустой endpoint (smoke-тест без S3) boto3 не принимает — None.
            endpoint_url=settings.s3_endpoint_url or None,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            region_name=settings.s3_region,
            config=Config(
                s3={"addressing_style": "path" if settings.s3_path_style else "auto"}
            ),
        )

    def ensure_bucket(self) -> None:
        try:
            self._client.create_bucket(Bucket=self._bucket)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                raise

    def put(self, key: str, fileobj: typing.IO[bytes]) -> None:
        self._client.upload_fileobj(fileobj, self._bucket, key)

    def head(self, key: str) -> dict | None:
        try:
            resp = self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey"):
                return None
            raise
        return {
            "content_length": resp["ContentLength"],
            "content_type": resp.get("ContentType"),
            "last_modified": resp["LastModified"],
        }

    def get(self, key: str, byte_range: str | None = None) -> tuple[typing.Any, dict]:
        kwargs: dict = {"Bucket": self._bucket, "Key": key}
        if byte_range is not None:
            kwargs["Range"] = byte_range
        resp = self._client.get_object(**kwargs)
        http_headers = resp["ResponseMetadata"]["HTTPHeaders"]
        headers = {"Content-Length": http_headers["content-length"]}
        if byte_range is not None:
            headers["Content-Range"] = http_headers["content-range"]
        return resp["Body"], headers

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)

    def list_prefix(self, prefix: str) -> list[str]:
        keys: list[str] = []
        kwargs: dict = {"Bucket": self._bucket, "Prefix": prefix}
        while True:
            resp = self._client.list_objects_v2(**kwargs)
            keys.extend(obj["Key"] for obj in resp.get("Contents", []))
            if not resp.get("IsTruncated"):
                break
            kwargs["ContinuationToken"] = resp["NextContinuationToken"]
        return keys

    def delete_keys(self, keys: list[str]) -> int:
        deleted = 0
        for i in range(0, len(keys), 1000):
            batch = keys[i : i + 1000]
            resp = self._client.delete_objects(
                Bucket=self._bucket,
                Delete={"Objects": [{"Key": k} for k in batch]},
            )
            deleted += len(batch) - len(resp.get("Errors", []))
        return deleted