import hashlib
import json
import time
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from starlette.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.downloader import download_file
from app.main import create_app
from app.storage import Storage
from conftest import AK, SK, PASSWORD, FakeLanzou


def test_split_upload_folder_rotation_direct_download_and_local_merge(gateway, admin, tmp_path):
    s3, remote, db = gateway["client"], gateway["backend"], gateway["app"].state.db
    assert admin.put("/api/config", json={"bucket": "project-big", "access_key": AK,
        "max_size_mb": 20, "chunk_size_mb": 1, "folder_file_limit": 2}).status_code == 200
    s3.create_bucket(Bucket="project-big")
    data = bytes(range(256)) * (3 * 4096) + b"last-part"
    s3.put_object(Bucket="project-big", Key="images/big.bin", Body=data, Metadata={"project": "big"})
    assert len(remote.files) == 4
    assert sorted(len(f["data"]) for f in remote.files.values()) == [9, 1048576, 1048576, 1048576]
    assert len(remote.folders_by_id) == 2
    for folder in remote.folders_by_id:
        assert sum(f["folder_id"] == folder for f in remote.files.values()) <= 2
    listing = s3.list_objects_v2(Bucket="project-big")
    assert listing["KeyCount"] == 1
    assert listing["Contents"][0]["Size"] == len(data)
    head = s3.head_object(Bucket="project-big", Key="images/big.bin")
    assert head["ContentLength"] == len(data)
    assert head["Metadata"] == {"project": "big"}
    assert admin.get("/api/objects", params={"bucket": "project-big"}).json()["items"][0]["part_count"] == 4
    bucket = admin.get("/api/buckets").json()["items"][0]
    assert (bucket["objects"], bucket["bytes"], bucket["folders"]) == (1, len(data), 2)
    restored = Storage(Database(gateway["settings"].data_dir), remote, gateway["settings"]).scope("project-big")
    assert len(restored.segments(restored.get("images/big.bin"))) == 4

    metadata_requests = []
    original_download = remote._download
    remote.public.close()
    remote.public = httpx.Client(transport=httpx.MockTransport(lambda req: (metadata_requests.append(req), original_download(req))[1]))
    links = admin.get("/api/objects/link", params={"bucket": "project-big", "key": "images/big.bin"}).json()
    assert links["split"] and links["url"] == ""
    assert httpx.get(links["download_url"]).json()["part_count"] == 4
    url = s3.generate_presigned_url("get_object", Params={"Bucket": "project-big", "Key": "images/big.bin"})
    response = httpx.get(url)
    assert response.status_code == 409
    assert "SplitObjectRequiresMerge" in response.text
    signed = AWSRequest(method="GET", url=gateway["url"] + "/project-big/images/big.bin?direct")
    S3SigV4Auth(Credentials(AK, SK), "s3", "us-east-1").add_auth(signed)
    assert httpx.get(signed.url, headers=dict(signed.headers)).json()["format"] == "lanzou-s3-manifest-v1"
    assert metadata_requests == []  # Gateway metadata never fetches the file body.
    output = tmp_path / "merged.bin"
    download_file(links["manifest_url"], output, file_client=remote.public, progress=lambda _: None)
    assert output.read_bytes() == data
    assert len(metadata_requests) == 4
    assert all(req.url.host == "download.lanzou.com" for req in metadata_requests)
    assert not output.with_name(output.name + ".lanzou-parts").exists()
    s3.delete_object(Bucket="project-big", Key="images/big.bin")
    s3.delete_bucket(Bucket="project-big")
    assert remote.files == {} and remote.folders_by_id == {}
    assert db.all("SELECT * FROM object_segments") == []


def test_failed_split_preserves_previous_version_and_cleanup(gateway, admin, monkeypatch):
    s3, remote, storage = gateway["client"], gateway["backend"], gateway["app"].state.storage
    storage.db.set("gateway", {"max_size_mb": 20, "chunk_size_mb": 1, "folder_file_limit": 2})
    s3.create_bucket(Bucket="failure")
    s3.put_object(Bucket="failure", Key="file", Body=b"old")
    old = storage.scope("failure").get("file")
    upload, count = remote.upload, 0

    def fail_second(*args):
        nonlocal count
        count += 1
        if count == 2:
            from app.errors import LanzouError
            raise LanzouError("模拟第二卷失败")
        return upload(*args)

    monkeypatch.setattr(remote, "upload", fail_second)
    remote.fail_delete = True
    response = admin.put("/api/objects/upload", params={"bucket": "failure", "key": "file"}, content=b"x" * (2 * 1048576 + 1))
    assert response.status_code == 503
    assert storage.scope("failure").get("file") == old
    assert len(remote.files) == 2
    assert storage.db.one("SELECT count(*) AS n FROM garbage")["n"] == 1
    remote.fail_delete = False
    assert admin.post("/api/cleanup").json()["pending"] == 0
    assert set(remote.files) == {old["file_id"]}
    assert list(storage.tmp.iterdir()) == []
    monkeypatch.setattr(remote, "upload", upload)
    s3.put_object(Bucket="failure", Key="file", Body=b"x" * (1048576 + 1))
    assert len(remote.files) == 2
    s3.put_object(Bucket="failure", Key="file", Body=b"small-again")
    assert len(remote.files) == 1
    assert len(storage.scope("failure").segments(storage.scope("failure").get("file"))) == 1


def test_single_direct_links_expiry_version_and_range_headers(gateway, admin):
    s3, remote = gateway["client"], gateway["backend"]
    s3.create_bucket(Bucket="direct")
    s3.put_object(Bucket="direct", Key="one.txt", Body=b"one")
    links = admin.get("/api/objects/link", params={"bucket": "direct", "key": "one.txt"}).json()
    assert links["url"].startswith("https://download.lanzou.com/")
    response = httpx.get(links["download_url"])
    assert response.status_code == 307 and response.headers["location"] == links["url"]
    assert response.content == b""
    response = httpx.get(links["download_url"], headers={"Range": "bytes=99-"})
    assert response.status_code == 416 and response.headers["content-range"] == "bytes */3"
    assert httpx.head(links["download_url"]).headers["content-length"] == "3"
    token = unquote(links["download_url"].rsplit("/", 1)[-1])
    db = gateway["app"].state.db
    payload = json.loads(db.cipher.decrypt(token.encode()))
    payload["expires"] = time.time() - 1
    expired = db.cipher.encrypt(json.dumps(payload).encode()).decode()
    assert httpx.get(gateway["url"] + "/d/" + expired).status_code == 403
    s3.put_object(Bucket="direct", Key="one.txt", Body=b"new")
    assert httpx.get(links["manifest_url"]).status_code == 403
    assert admin.get("/api/objects", params={"bucket": "missing"}).status_code == 404
    assert admin.put("/api/objects/upload", params={"bucket": "missing", "key": "file"}, content=b"x").status_code == 404
    assert admin.get("/assets/app.js").headers["cache-control"] == "no-cache"


def test_account_change_does_not_reuse_another_accounts_password(gateway, admin, monkeypatch):
    calls = []
    monkeypatch.setattr(gateway["backend"], "login", lambda username, password: calls.append((username, password)))
    assert admin.post("/api/account", json={"username": "alice", "password": "alice-secret"}).status_code == 200
    assert admin.post("/api/account", json={"username": "alice"}).status_code == 200
    assert admin.post("/api/account", json={"username": "bob"}).status_code == 400
    assert calls == [("alice", "alice-secret"), ("alice", "alice-secret")]
    assert gateway["app"].state.db.get("account", secret=True)["username"] == "alice"
    assert admin.post("/api/account", json={"username": "bob", "password": "bob-secret"}).status_code == 200


def test_multipart_completion_crossing_expiry_and_expired_bucket_cleanup(gateway, monkeypatch):
    s3, storage, remote = gateway["client"], gateway["app"].state.storage, gateway["backend"]
    s3.create_bucket(Bucket="staging")
    upload_id = s3.create_multipart_upload(Bucket="staging", Key="file")["UploadId"]
    etag = s3.upload_part(Bucket="staging", Key="file", UploadId=upload_id, PartNumber=1, Body=b"one")["ETag"]
    upload = remote.upload

    def expire_during_upload(*args):
        with storage.db.connect() as connection:
            connection.execute("UPDATE uploads SET created=0 WHERE id=?", (upload_id,))
        return upload(*args)

    monkeypatch.setattr(remote, "upload", expire_during_upload)
    assert s3.complete_multipart_upload(Bucket="staging", Key="file", UploadId=upload_id,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": etag}]})["ETag"].endswith('-1"')
    assert storage.db.all("SELECT * FROM uploads") == []
    s3.delete_object(Bucket="staging", Key="file")
    upload_id = s3.create_multipart_upload(Bucket="staging", Key="abandoned")["UploadId"]
    s3.upload_part(Bucket="staging", Key="abandoned", UploadId=upload_id, PartNumber=1, Body=b"part")
    with storage.db.connect() as connection:
        connection.execute("UPDATE uploads SET created=0 WHERE id=?", (upload_id,))
    s3.delete_bucket(Bucket="staging")
    assert list(storage.tmp.iterdir()) == []


def test_maintenance_retries_and_reclaims_without_new_requests(tmp_path, monkeypatch):
    import threading
    backend = FakeLanzou()
    app = create_app(Settings(data_dir=tmp_path, admin_password=PASSWORD, maintenance_interval=.02), backend)
    storage = app.state.storage
    storage.create_bucket("expired")
    scoped = storage.scope("expired")
    upload_id = scoped.create_upload("staged", "text/plain", {})
    with storage.db.connect() as connection:
        connection.execute("UPDATE uploads SET created=0 WHERE id=?", (upload_id,))
    source = tmp_path / "source"
    source.write_bytes(b"old")
    scoped.put("file", source, "text/plain", {})
    backend.fail_delete = True
    source.write_bytes(b"new")
    scoped.put("file", source, "text/plain", {})
    backend.fail_delete = False
    calls, done, maintain = [], threading.Event(), storage.maintain

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("transient maintenance failure")
        maintain()
        done.set()

    monkeypatch.setattr(storage, "maintain", flaky)
    with TestClient(app):
        assert done.wait(3)
        assert storage.db.all("SELECT * FROM garbage") == []
        assert storage.db.all("SELECT * FROM uploads") == []
        assert len(backend.files) == 1


def test_downloader_retries_and_resumes_verified_parts(gateway, admin, tmp_path):
    remote, storage = gateway["backend"], gateway["app"].state.storage
    storage.db.set("gateway", {"chunk_size_mb": 1, "max_size_mb": 10})
    gateway["client"].create_bucket(Bucket="resume")
    data = b"a" * 1048576 + b"tail"
    gateway["client"].put_object(Bucket="resume", Key="data.bin", Body=data)
    manifest_url = admin.get("/api/objects/link", params={"bucket": "resume", "key": "data.bin"}).json()["manifest_url"]
    calls, fail = [], True

    def download(request):
        calls.append(request.url.path)
        if fail and len(remote.files[request.url.path.rsplit("/", 1)[-1]]["data"]) == 4:
            raise httpx.ReadError("interrupted")
        return remote._download(request)

    output = tmp_path / "download.bin"
    with httpx.Client(transport=httpx.MockTransport(download)) as file_client:
        with pytest.raises(httpx.ReadError):
            download_file(manifest_url, output, file_client=file_client, retries=1, progress=lambda _: None)
        assert not output.exists()
        first_path = calls[0]
        fail = False
        refreshed = admin.get("/api/objects/link", params={"bucket": "resume", "key": "data.bin"}).json()["manifest_url"]
        download_file(refreshed, output, file_client=file_client, progress=lambda _: None)
        assert output.read_bytes() == data
        assert calls.count(first_path) == 1
        with pytest.raises(FileExistsError):
            download_file(refreshed, output, file_client=file_client, progress=lambda _: None)


def test_downloader_rejects_corrupt_part_and_keeps_existing_output(gateway, admin, tmp_path):
    gateway["client"].create_bucket(Bucket="corrupt")
    gateway["client"].put_object(Bucket="corrupt", Key="file", Body=b"original")
    url = admin.get("/api/objects/link", params={"bucket": "corrupt", "key": "file"}).json()["manifest_url"]
    output = tmp_path / "file"
    output.write_bytes(b"existing")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"damaged!"))) as remote:
        with pytest.raises(ValueError, match="MD5"):
            download_file(url, output, overwrite=True, retries=1, file_client=remote, progress=lambda _: None)
    assert output.read_bytes() == b"existing"
