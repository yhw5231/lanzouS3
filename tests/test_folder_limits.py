import hashlib
import sqlite3

import pytest

from app.config import Settings
from app.db import Database
from app.errors import GatewayError
from app.storage import Storage
from conftest import FakeLanzou


def test_old_index_migrates_without_changing_objects_or_settings(tmp_path):
    with sqlite3.connect(tmp_path / "gateway.sqlite3") as connection:
        connection.executescript("""
            CREATE TABLE buckets (name TEXT PRIMARY KEY,folder_id TEXT NOT NULL UNIQUE,created TEXT NOT NULL);
            CREATE TABLE objects (bucket TEXT NOT NULL,key TEXT NOT NULL,file_id TEXT NOT NULL,remote_name TEXT NOT NULL,
                size INTEGER NOT NULL,etag TEXT NOT NULL,content_type TEXT NOT NULL,metadata TEXT NOT NULL,
                modified TEXT NOT NULL,PRIMARY KEY(bucket,key));
            CREATE TABLE garbage (file_id TEXT PRIMARY KEY);
            CREATE TABLE settings (key TEXT PRIMARY KEY,value TEXT NOT NULL);
            INSERT INTO buckets VALUES ('legacy','101','2026-12-10T00:00:00Z');
            INSERT INTO settings VALUES ('gateway','{"max_size_mb":100}');
            INSERT INTO garbage VALUES ('orphan');
        """)
        connection.execute("INSERT INTO objects VALUES (?,?,?,?,?,?,?,?,?)",
            ("legacy", "original.txt", "file-1", "remote.zip", 3, hashlib.md5(b"old").hexdigest(),
             "text/plain", '{}', "2026-12-10T00:00:00Z"))
    db = Database(tmp_path)
    original = db.one("SELECT * FROM objects")
    assert db.get("gateway") == {"max_size_mb": 100}
    assert db.one("SELECT * FROM buckets")["parent_id"] == -1
    assert db.one("SELECT * FROM bucket_folders")["folder_id"] == "101"
    segment = db.one("SELECT * FROM object_segments")
    assert (segment["number"], segment["folder_id"], segment["size"], segment["md5"]) == (1, "101", 3, original["etag"])
    assert db.one("SELECT * FROM garbage") == {"file_id": "orphan", "bucket": "", "folder_id": "", "missing_scans": 0}
    Database(tmp_path)  # Reopening is idempotent.
    assert db.one("SELECT * FROM objects") == original
    assert len(db.all("SELECT * FROM object_segments")) == 1


def test_cross_folder_listing_and_paging_is_one_logical_bucket(gateway, admin, tmp_path):
    storage, s3, remote = gateway["app"].state.storage, gateway["client"], gateway["backend"]
    storage.db.set("gateway", {"folder_file_limit": 2})
    storage.create_bucket("project-one")
    storage.create_bucket("project-two")
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    scoped = storage.scope("project-one")
    keys = [f"nested/{n:02d}.txt" for n in range(9)] + ["root.txt"]
    for key in keys:
        scoped.put(key, source, "text/plain", {})
    storage.scope("project-two").put(keys[0], source, "text/plain", {})
    assert len(storage.db.all("SELECT * FROM bucket_folders WHERE bucket='project-one'")) == 5
    assert all(sum(f["folder_id"] == folder for f in remote.files.values()) <= 2 for folder in remote.folders_by_id)
    pages = list(s3.get_paginator("list_objects_v2").paginate(Bucket="project-one", PaginationConfig={"PageSize": 3}))
    assert [item["Key"] for page in pages for item in page.get("Contents", [])] == keys
    listed, marker = [], ""
    while True:
        page = s3.list_objects(Bucket="project-one", MaxKeys=3, Marker=marker)
        listed.extend(item["Key"] for item in page.get("Contents", []))
        if not page["IsTruncated"]:
            break
        marker = page["NextMarker"]
    assert listed == keys
    grouped = s3.list_objects_v2(Bucket="project-one", Delimiter="/")
    assert grouped["CommonPrefixes"] == [{"Prefix": "nested/"}]
    assert [row["Key"] for row in grouped["Contents"]] == ["root.txt"]
    listed = []
    for offset in range(0, len(keys), 3):
        page = admin.get("/api/objects", params={"bucket": "project-one", "limit": 3, "offset": offset}).json()
        assert page["total"] == len(keys)
        listed.extend(row["key"] for row in page["items"])
    assert listed == keys
    assert s3.list_objects_v2(Bucket="project-two")["KeyCount"] == 1
    token = pages[0]["NextContinuationToken"]
    from botocore.exceptions import ClientError
    with pytest.raises(ClientError, match="InvalidArgument"):
        s3.list_objects_v2(Bucket="project-two", ContinuationToken=token)


def test_pending_cleanup_occupies_folder_capacity_and_blocks_bucket_delete(tmp_path):
    db, remote = Database(tmp_path), FakeLanzou()
    storage = Storage(db, remote, Settings(data_dir=tmp_path)).scope("cleanup")
    db.set("gateway", {"folder_file_limit": 1})
    source = tmp_path / "source"
    source.write_bytes(b"data")
    try:
        storage.create_bucket("cleanup")
        storage.put("old", source, "text/plain", {})
        first = storage.segments(storage.get("old"))[0]["folder_id"]
        remote.fail_delete = True
        storage.delete("old")
        storage.put("new", source, "text/plain", {})
        assert storage.segments(storage.get("new"))[0]["folder_id"] != first
        storage.delete("new")
        with pytest.raises(GatewayError, match="awaiting cleanup"):
            storage.delete_bucket()
        remote.fail_delete = False
        storage.maintain()
        storage.delete_bucket()
        assert not remote.files and not remote.folders_by_id
    finally:
        remote.close()


def test_invalid_multipart_key_does_not_leave_an_upload(tmp_path):
    remote = FakeLanzou()
    storage = Storage(Database(tmp_path), remote, Settings(data_dir=tmp_path)).scope("valid")
    try:
        storage.create_bucket("valid")
        with pytest.raises(GatewayError, match="Object key"):
            storage.create_upload("bad\nkey", "text/plain", {})
        assert storage.db.all("SELECT * FROM uploads") == []
    finally:
        remote.close()
