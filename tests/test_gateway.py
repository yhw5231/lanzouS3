import base64
import hashlib
import json
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import boto3
import httpx
import pytest
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from botocore.exceptions import ClientError
from obs import ObsClient

from app.db import Database
from app.errors import GatewayError
from app.storage import Storage
from conftest import AK, SK, PASSWORD


def read_direct(gateway, *, bucket=None, key=None, url=None, headers=None):
    url = url or gateway["client"].generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key})
    response = httpx.get(url, headers=headers)
    assert response.status_code == 307, response.text
    assert response.content == b""
    return gateway["backend"].public.get(response.headers["location"], headers=headers)


def test_s3_buckets_upload_list_get_and_isolation(gateway):
    s3, remote = gateway["client"], gateway["backend"]
    s3.create_bucket(Bucket="photos")
    s3.create_bucket(Bucket="backups")
    s3.create_bucket(Bucket="photos")  # Idempotent, no extra remote folder.
    assert len(remote.folders_by_id) == 2
    assert {b["Name"] for b in s3.list_buckets()["Buckets"]} == {"photos", "backups"}
    key = "目录/测试 +%&文件.txt"
    data = "原始文件内容\n你好".encode()
    result = s3.put_object(Bucket="photos", Key=key, Body=data, ContentType="text/plain", Metadata={"source": "sdk"})
    assert result["ETag"] == '"' + hashlib.md5(data).hexdigest() + '"'
    s3.put_object(Bucket="backups", Key=key, Body=b"different")
    assert len({f["folder_id"] for f in remote.files.values()}) == 2
    assert s3.list_objects_v2(Bucket="photos")["Contents"][0]["Key"] == key
    assert read_direct(gateway, bucket="photos", key=key).content == data
    assert read_direct(gateway, bucket="backups", key=key).content == b"different"
    head = s3.head_object(Bucket="photos", Key=key)
    assert head["ContentLength"] == len(data)
    assert head["Metadata"]["source"] == "sdk"
    assert head["ContentType"] == "text/plain"
    ranged = read_direct(gateway, bucket="photos", key=key, headers={"Range": "bytes=1-5"})
    assert ranged.content == data[1:6]
    assert ranged.status_code == 206
    assert read_direct(gateway, bucket="photos", key=key, headers={"Range": "bytes=-3"}).content == data[-3:]
    with pytest.raises(ClientError) as exc:
        s3.get_object(Bucket="photos", Key=key, Range="bytes=999-")
    assert exc.value.response["Error"]["Code"] == "InvalidRange"
    with pytest.raises(ClientError) as exc:
        s3.delete_bucket(Bucket="photos")
    assert exc.value.response["Error"]["Code"] == "BucketNotEmpty"
    s3.delete_object(Bucket="photos", Key=key)
    s3.delete_object(Bucket="photos", Key=key)
    s3.delete_bucket(Bucket="photos")
    assert len(remote.files) == 1
    assert len(remote.folders_by_id) == 1


def test_pagination_prefix_delimiter_and_bulk_delete(gateway):
    s3 = gateway["client"]
    s3.create_bucket(Bucket="listing")
    for key in ["a/1", "a/2", "b/1", "c.txt", "中文.txt"]:
        s3.put_object(Bucket="listing", Key=key, Body=key.encode())
    first = s3.list_objects_v2(Bucket="listing", Delimiter="/", MaxKeys=1)
    assert first["CommonPrefixes"] == [{"Prefix": "a/"}]
    second = s3.list_objects_v2(Bucket="listing", Delimiter="/", MaxKeys=1, ContinuationToken=first["NextContinuationToken"])
    assert second["CommonPrefixes"] == [{"Prefix": "b/"}]
    keys = [o["Key"] for page in s3.get_paginator("list_objects_v2").paginate(Bucket="listing", PaginationConfig={"PageSize": 2}) for o in page.get("Contents", [])]
    assert keys == ["a/1", "a/2", "b/1", "c.txt", "中文.txt"]
    assert [o["Key"] for o in s3.list_objects(Bucket="listing", Prefix="a/")["Contents"]] == ["a/1", "a/2"]
    deleted = s3.delete_objects(Bucket="listing", Delete={"Objects": [{"Key": k} for k in keys]})
    assert len(deleted["Deleted"]) == 5
    assert s3.list_objects_v2(Bucket="listing")["KeyCount"] == 0


def test_multipart_completion_abort_and_bucket_scoping(gateway):
    s3 = gateway["client"]
    for bucket in ["large", "other"]:
        s3.create_bucket(Bucket=bucket)
    upload = s3.create_multipart_upload(Bucket="large", Key="big.bin", ContentType="image/png")["UploadId"]
    first = b"a" * (5 * 1024 * 1024)
    last = b"last-part"
    etag1 = s3.upload_part(Bucket="large", Key="big.bin", UploadId=upload, PartNumber=1, Body=first)["ETag"]
    etag2 = s3.upload_part(Bucket="large", Key="big.bin", UploadId=upload, PartNumber=2, Body=last)["ETag"]
    assert len(s3.list_parts(Bucket="large", Key="big.bin", UploadId=upload)["Parts"]) == 2
    with pytest.raises(ClientError) as exc:
        s3.list_parts(Bucket="other", Key="big.bin", UploadId=upload)
    assert exc.value.response["Error"]["Code"] == "NoSuchUpload"
    done = s3.complete_multipart_upload(Bucket="large", Key="big.bin", UploadId=upload,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": etag1}, {"PartNumber": 2, "ETag": etag2}]})
    assert done["ETag"].endswith('-2"')
    assert read_direct(gateway, bucket="large", key="big.bin").content == first + last
    assert s3.head_object(Bucket="large", Key="big.bin")["ContentType"] == "image/png"
    assert list(gateway["app"].state.storage.tmp.iterdir()) == []
    upload = s3.create_multipart_upload(Bucket="large", Key="abort.bin")["UploadId"]
    s3.upload_part(Bucket="large", Key="abort.bin", UploadId=upload, PartNumber=1, Body=b"part")
    s3.abort_multipart_upload(Bucket="large", Key="abort.bin", UploadId=upload)
    assert list(gateway["app"].state.storage.tmp.iterdir()) == []


def test_presigned_put_get_and_tampering(gateway):
    s3 = gateway["client"]
    s3.create_bucket(Bucket="signed")
    url = s3.generate_presigned_url("put_object", Params={"Bucket": "signed", "Key": "中文 +%.txt"}, ExpiresIn=300)
    assert httpx.put(url, content=b"presigned").status_code == 200
    url = s3.generate_presigned_url("get_object", Params={"Bucket": "signed", "Key": "中文 +%.txt"}, ExpiresIn=300)
    assert read_direct(gateway, url=url).content == b"presigned"
    assert httpx.get(url.replace("X-Amz-Expires=300", "X-Amz-Expires=301")).status_code == 403
    assert httpx.get(gateway["url"] + "/signed").status_code == 403
    creds = gateway["app"].state.db.get("credentials", secret=True)
    bad = boto3.client("s3", endpoint_url=gateway["url"], aws_access_key_id=AK, aws_secret_access_key="incorrect-secret",
                       config=Config(signature_version="s3v4", retries={"max_attempts": 0}))
    with pytest.raises(ClientError) as exc:
        bad.list_objects_v2(Bucket="signed")
    assert exc.value.response["Error"]["Code"] == "SignatureDoesNotMatch"
    bad.close()
    request = AWSRequest(method="PUT", url=gateway["url"] + "/signed/hash.txt", data=b"original")
    S3SigV4Auth(Credentials(AK, SK), "s3", "us-east-1").add_auth(request)
    headers = dict(request.headers.items())
    response = httpx.put(request.url, headers=headers, content=b"tampered")
    assert response.status_code == 400
    assert "XAmzContentSHA256Mismatch" in response.text


def test_obs_sdk_and_s3_share_bucket_mapping(gateway):
    client = ObsClient(access_key_id=AK, secret_access_key=SK, server=gateway["url"],
                       path_style=True, signature="obs", is_secure=False, max_retry_count=0)
    try:
        result = client.createBucket("obsbucket")
        assert result.status == 200, (result.status, result.errorCode, result.errorMessage)
        result = client.putContent("obsbucket", "目录/obs +%.txt", content=b"obs-content")
        assert result.status == 200, (result.status, result.errorCode, result.errorMessage)
        result = client.listObjects("obsbucket")
        assert result.status == 200, (result.status, result.errorCode, result.errorMessage)
        assert result.body.contents[0].key == "目录/obs +%.txt"
        assert read_direct(gateway, bucket="obsbucket", key="目录/obs +%.txt").content == b"obs-content"
        result = client.createSignedUrl("GET", "obsbucket", "目录/obs +%.txt", expires=300)
        assert read_direct(gateway, url=result.signedUrl).content == b"obs-content"
        signed = client.createSignedUrl("GET", "obsbucket", "目录/obs +%.txt", expires=300, queryParams={"direct": ""})
        direct = httpx.get(signed.signedUrl, headers=dict(signed.actualSignedRequestHeaders or {}))
        assert direct.status_code == 200
        assert direct.json()["url"].startswith("https://download.lanzou.com/")
    finally:
        client.close()


def test_admin_csrf_config_links_and_encrypted_storage(gateway, admin):
    assert httpx.get(gateway["url"] + "/api/config").status_code == 401
    assert admin.post("/api/buckets", headers={"X-CSRF-Token": "wrong"}, json={"name": "adminbucket"}).status_code == 403
    assert admin.post("/api/buckets", json={"name": "adminbucket"}).status_code == 200
    response = admin.put("/api/objects/upload?bucket=adminbucket&key=test.txt", content=b"admin-upload")
    assert response.status_code == 200, response.text
    result = admin.get("/api/objects/link?bucket=adminbucket&key=test.txt")
    assert result.status_code == 200, result.text
    public = read_direct(gateway, url=result.json()["download_url"])
    assert public.content == b"admin-upload"
    account = gateway["app"].state.db
    account.set("test_secret", {"password": "a-secret-value"}, secret=True)
    raw = account.path.read_bytes()
    assert b"a-secret-value" not in raw
    assert account.get("test_secret", secret=True)["password"] == "a-secret-value"
    assert "secret_key" not in admin.get("/api/config").json()
    assert admin.get("/api/credentials").json()["secret_key"] == SK
    assert admin.get("/admin").status_code == 200
    assert admin.get("/assets/app.js").status_code == 200
    assert admin.post("/api/logout").status_code == 200
    assert admin.get("/api/config").status_code == 401


def test_admin_project_buckets_keep_objects_links_and_mappings_separate(gateway, admin):
    mappings = {}
    for name, content in [("project-web", b"web-logo"), ("project-backups", b"backup-logo")]:
        response = admin.post("/api/buckets", json={"name": name})
        assert response.status_code == 200, response.text
        mappings[name] = response.json()["folder_id"]
        response = admin.put(f"/api/objects/upload?bucket={name}&key=images/logo.png", content=content)
        assert response.status_code == 200, response.text
    assert len(set(mappings.values())) == 2
    buckets = admin.get("/api/buckets").json()["items"]
    assert {item["name"]: item["folder_id"] for item in buckets} == mappings

    links = {}
    for name, content in [("project-web", b"web-logo"), ("project-backups", b"backup-logo")]:
        listing = admin.get("/api/objects", params={"bucket": name}).json()
        assert listing["total"] == 1
        assert [(item["bucket"], item["key"]) for item in listing["items"]] == [(name, "images/logo.png")]
        response = admin.get("/api/objects/link", params={"bucket": name, "key": "images/logo.png"})
        assert response.status_code == 200, response.text
        links[name] = response.json()
        assert read_direct(gateway, url=links[name]["download_url"]).content == content
        assert read_direct(gateway, bucket=name, key="images/logo.png").content == content
    assert links["project-web"]["url"] != links["project-backups"]["url"]

    # Changing the default only selects a bucket; persistent directory mappings stay intact.
    response = admin.put("/api/config", json={"bucket": "project-web", "folder_id": -1, "max_size_mb": 100, "access_key": AK})
    assert response.status_code == 200, response.text
    restored = Storage(Database(gateway["settings"].data_dir), gateway["backend"], gateway["settings"])
    assert restored.bucket == "project-web"
    for name, folder in mappings.items():
        assert restored.scope(name).bucket_info()["folder_id"] == folder
    assert admin.get("/api/objects").json()["items"][0]["bucket"] == "project-web"
    assert admin.delete("/api/buckets", params={"name": "project-web"}).status_code == 409
    assert admin.delete("/api/objects", params={"bucket": "project-web", "key": "images/logo.png"}).status_code == 200
    assert admin.delete("/api/buckets", params={"name": "project-web"}).status_code == 200
    assert read_direct(gateway, url=links["project-backups"]["download_url"]).content == b"backup-logo"
    assert set(gateway["backend"].folders_by_id) == {mappings["project-backups"]}


def test_failure_preserves_old_object_and_retry_cleanup(gateway):
    s3, backend = gateway["client"], gateway["backend"]
    s3.create_bucket(Bucket="failure")
    s3.put_object(Bucket="failure", Key="same", Body=b"old")
    backend.fail_upload = True
    with pytest.raises(ClientError):
        s3.put_object(Bucket="failure", Key="same", Body=b"new")
    assert read_direct(gateway, bucket="failure", key="same").content == b"old"
    assert len(backend.files) == 1
    backend.fail_upload = False
    backend.fail_delete = True
    s3.put_object(Bucket="failure", Key="same", Body=b"new")
    assert read_direct(gateway, bucket="failure", key="same").content == b"new"
    assert len(backend.files) == 2
    backend.fail_delete = False
    gateway["app"].state.storage.collect_garbage()
    assert len(backend.files) == 1
    restored = Storage(Database(gateway["settings"].data_dir), backend, gateway["settings"]).scope("failure")
    assert restored.get("same")["size"] == 3


def test_limits_and_multipart_validation(gateway):
    s3 = gateway["client"]
    s3.create_bucket(Bucket="limits")
    gateway["app"].state.db.set("gateway", {"max_size_mb": 1})
    with pytest.raises(ClientError) as exc:
        s3.put_object(Bucket="limits", Key="large", Body=b"x" * (1024 * 1024 + 1))
    assert exc.value.response["Error"]["Code"] == "EntityTooLarge"
    assert not gateway["backend"].files
    assert not list(gateway["app"].state.storage.tmp.iterdir())
    upload = s3.create_multipart_upload(Bucket="limits", Key="bad")["UploadId"]
    result = s3.upload_part(Bucket="limits", Key="bad", UploadId=upload, PartNumber=1, Body=b"x")
    with pytest.raises(ClientError) as exc:
        s3.complete_multipart_upload(Bucket="limits", Key="bad", UploadId=upload,
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": '"invalid"'}]})
    assert exc.value.response["Error"]["Code"] == "InvalidPart"


def test_admin_object_filters_sort_and_paging(gateway, admin, tmp_path):
    storage = gateway["app"].state.storage
    storage.create_bucket("library")
    storage.create_bucket("another")
    scoped = storage.scope("library")
    source = tmp_path / "entry"
    for key, size in [("a%_1", 5), ("a%_2", 5), ("abc3", 9), ("中文/a", 1), ("中文/b", 3)]:
        source.write_bytes(b"x" * size)
        scoped.put(key, source, "text/plain", {})
    storage.scope("another").put("a%_1", source, "text/plain", {})
    with storage.db.connect() as connection:
        connection.execute("UPDATE objects SET modified='2026-01-01',checked_at='2026-02-01' WHERE bucket='library'")
        connection.execute("UPDATE objects SET checked_at='',modified='2026-01-13' WHERE key='abc3'")
        connection.execute("UPDATE objects SET status='suspect' WHERE key='中文/a'")
        connection.execute("UPDATE objects SET status='missing' WHERE key='中文/b'")

    def page(expected, total, **options):
        result = admin.get("/api/objects", params={"bucket": "library", **options}).json()
        assert result["total"] == total
        assert [row["key"] for row in result["items"]] == expected

    page(["a%_1", "a%_2"], 2, status="normal", prefix="a%_")
    page(["abc3"], 1, status="unchecked")
    page(["中文/a"], 1, status="suspect", prefix="中文/")
    page(["中文/b"], 1, status="missing")
    page([], 0, status="normal", prefix="中文/")
    page(["abc3", "a%_1"], 5, sort="-size", limit=2)
    page(["a%_2", "中文/b"], 5, sort="-size", offset=2, limit=2)
    page(["中文/a"], 5, sort="size", limit=1)
    page(["a%_2", "a%_1"], 2, sort="-key", prefix="a%_")
    page(["abc3", "a%_1"], 5, sort="-modified", limit=2)
    page(["abc3"], 5, sort="modified", limit=1, offset=4)
    for invalid in ({"sort": "unknown"}, {"status": "unknown"}):
        assert admin.get("/api/objects", params={"bucket": "library", **invalid}).status_code == 422
    config = admin.get("/api/config").json()
    assert config["objects"] == 6 and config["bytes"] == 26
