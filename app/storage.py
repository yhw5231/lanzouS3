import hashlib
import json
import logging
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .errors import GatewayError

log = logging.getLogger(__name__)


def validate_key(key):
    if len(key.encode()) > 1024 or not key or any(ord(c) < 32 for c in key):
        raise GatewayError("InvalidArgument", "Object key must be 1–1024 bytes and contain no control characters.")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Storage:
    def __init__(self, db, backend, settings):
        self.db, self.backend, self.settings = db, backend, settings
        self.tmp = db.directory / "tmp"
        self.tmp.mkdir(exist_ok=True)
        self.lock = threading.RLock()

    @property
    def bucket(self):
        # Avoid opening a second connection for settings inside scoped transactions.
        if hasattr(self, "_bucket"):
            return self._bucket
        return self.db.get("gateway", {}).get("bucket", "lanzou")

    def scope(self, bucket):
        scoped = object.__new__(Storage)
        scoped.__dict__ = {**self.__dict__, "_bucket": bucket}
        return scoped

    def bucket_info(self):
        row = self.db.one("SELECT * FROM buckets WHERE name=?", (self.bucket,))
        if not row:
            raise GatewayError("NoSuchBucket", "The specified bucket does not exist. Create it first.", 404)
        return row

    def buckets(self):
        return self.db.all("""SELECT b.*,
                              (SELECT count(*) FROM objects o WHERE o.bucket=b.name) AS objects,
                              (SELECT coalesce(sum(o.size),0) FROM objects o WHERE o.bucket=b.name) AS bytes,
                              (SELECT count(*) FROM bucket_folders f WHERE f.bucket=b.name) AS folders,
                              coalesce(r.checked_at,'') AS remote_checked_at,
                              coalesce(r.attempted_at,'') AS remote_attempted_at,
                              (SELECT count(*) FROM remote_files f WHERE f.bucket=b.name) AS cached_remote_files,
                              coalesce(r.error,'') AS remote_sync_error
                              FROM buckets b
                              LEFT JOIN remote_syncs r ON r.bucket=b.name
                              ORDER BY b.name""")

    def create_bucket(self, name):
        if (not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", name)
                or ".." in name or name in {"admin", "assets", "healthz", "api"}
                or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", name)):
            raise GatewayError("InvalidBucketName", "Use a 3–63 character lowercase DNS-compatible bucket name.")
        with self.lock:
            existing = self.db.one("SELECT * FROM buckets WHERE name=?", (name,))
            if existing:
                return existing
            parent = self.db.get("gateway", {}).get("folder_id", -1)
            # A unique physical name prevents accidental adoption of an existing user folder.
            folder_id = self.backend.create_folder("s3_" + name + "_" + uuid.uuid4().hex[:8], parent)
            row = dict(name=name, folder_id=str(folder_id), created=now(), parent_id=parent)
            try:
                with self.db.connect() as db:
                    db.execute("INSERT INTO buckets (name,folder_id,created,parent_id) VALUES (:name,:folder_id,:created,:parent_id)", row)
                    db.execute("INSERT INTO bucket_folders VALUES (?,?,?,?)", (name, str(folder_id), parent, row["created"]))
            except Exception:
                self.backend.delete_folder(folder_id)
                raise
            return row

    def delete_bucket(self):
        with self.lock:
            row = self.bucket_info()
            self.expire_uploads()
            if self.db.one("SELECT count(*) AS n FROM objects WHERE bucket=?", (self.bucket,))["n"] or self.db.one("SELECT count(*) AS n FROM uploads WHERE bucket=?", (self.bucket,))["n"]:
                raise GatewayError("BucketNotEmpty", "The bucket contains objects or multipart uploads.", 409)
            if self.db.one("SELECT count(*) AS n FROM direct_uploads WHERE bucket=? AND state IN ('pending','expired','aborted')", (self.bucket,))["n"]:
                raise GatewayError("BucketNotEmpty", "SDK uploads still hold folder reservations; cancel and wait for task cleanup.", 409)
            self.collect_garbage()
            if self.db.one("SELECT count(*) AS n FROM garbage WHERE bucket=?", (self.bucket,))["n"]:
                raise GatewayError("BucketNotEmpty", "Remote files are still awaiting cleanup. Retry cleanup first.", 409)
            # Verify current remote contents before deleting whole physical folders.
            self.sync_remote()
            if self.db.one("SELECT count(*) AS n FROM remote_files WHERE bucket=?", (self.bucket,))["n"]:
                raise GatewayError("BucketNotEmpty", "Unindexed remote files remain in this bucket. Move or remove them and refresh the remote inventory first.", 409)
            for folder in self.db.all("SELECT folder_id FROM bucket_folders WHERE bucket=? AND folder_id!=?", (self.bucket, row["folder_id"])):
                self.backend.delete_folder(folder["folder_id"])
                with self.db.connect() as db:
                    db.execute("DELETE FROM bucket_folders WHERE folder_id=?", (folder["folder_id"],))
            self.backend.delete_folder(row["folder_id"])
            with self.db.connect() as db:
                db.execute("DELETE FROM bucket_folders WHERE bucket=?", (self.bucket,))
                db.execute("DELETE FROM buckets WHERE name=?", (self.bucket,))
                db.execute("DELETE FROM remote_syncs WHERE bucket=?", (self.bucket,))

    @property
    def limit(self):
        return self.db.get("gateway", {}).get("max_size_mb", 4096) * 1024 * 1024

    @property
    def chunk_limit(self):
        return self.db.get("gateway", {}).get("chunk_size_mb", 100) * 1024 * 1024

    def segments(self, row):
        return self.db.all("SELECT * FROM object_segments WHERE bucket=? AND key=? ORDER BY number", (row["bucket"], row["key"])) or [
            dict(number=1, file_id=row["file_id"], remote_name=row["remote_name"], size=row["size"],
                 md5=row["etag"] if len(row["etag"]) == 32 else "", folder_id=self.bucket_info()["folder_id"], present=1)]

    def upload_folder(self):
        primary = self.bucket_info()
        maximum = self.db.get("gateway", {}).get("folder_file_limit", 500)
        for folder in self.db.all("SELECT folder_id FROM bucket_folders WHERE bucket=? ORDER BY created,folder_id", (self.bucket,)):
            folder_id = folder["folder_id"]
            occupied = self.db.one("""SELECT count(*) AS n FROM (
                SELECT file_id FROM object_segments WHERE folder_id=? AND present=1
                UNION SELECT file_id FROM garbage WHERE folder_id=?
                UNION SELECT file_id FROM remote_files WHERE folder_id=?) AS occupied""", (folder_id, folder_id, folder_id))["n"]
            reserved = self.db.one("""SELECT count(*) AS n FROM direct_parts p JOIN direct_uploads u ON u.id=p.upload_id
                                     WHERE p.folder_id=? AND u.state IN ('pending','expired','aborted')
                                     AND (p.file_id='' OR p.file_id NOT IN (SELECT file_id FROM remote_files WHERE folder_id=?))""",
                                   (folder_id, folder_id))["n"]
            if occupied + reserved < maximum:
                return folder_id
        folder_id = str(self.backend.create_folder("s3_" + self.bucket + "_data_" + uuid.uuid4().hex[:8], primary["parent_id"]))
        try:
            with self.db.connect() as db:
                db.execute("INSERT INTO bucket_folders VALUES (?,?,?,?)", (self.bucket, folder_id, primary["parent_id"], now()))
        except Exception:
            self.backend.delete_folder(folder_id)
            raise
        return folder_id

    def get(self, key):
        self.bucket_info()
        row = self.db.one("SELECT * FROM objects WHERE bucket=? AND key=?", (self.bucket, key))
        if not row:
            raise GatewayError("NoSuchKey", "The specified key does not exist.", 404)
        if row["status"] == "missing":
            raise GatewayError("NoSuchKey", "The remote file is missing or has moved outside managed folders.", 404)
        if row["status"] == "suspect":
            raise GatewayError("ServiceUnavailable", "The remote file is being rechecked; try again shortly.", 503)
        return row

    @contextmanager
    def temporary(self):
        path = self.tmp / (uuid.uuid4().hex + ".tmp")
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)

    def put(self, key, path: Path, content_type, metadata, etag=None):
        validate_key(key)
        if path.stat().st_size > self.limit:
            raise GatewayError("EntityTooLarge", "Object exceeds the configured Lanzou upload limit.", 413)
        with self.lock:
            self.bucket_info()
            old = self.db.one("SELECT * FROM objects WHERE bucket=? AND key=?", (self.bucket, key))
            previous = self.segments(old) if old else []
            uploaded = []

            def send(source):
                with source.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "md5").hexdigest()
                size = source.stat().st_size
                folder = self.upload_folder()
                file_id, remote_name = self.backend.upload(source, key, folder)
                segment = dict(bucket=self.bucket, key=key, key_hash=hashlib.sha256(key.encode()).hexdigest(),
                               number=len(uploaded) + 1, file_id=file_id,
                               remote_name=remote_name, folder_id=folder, size=size, md5=digest)
                uploaded.append(segment)
                # Keep uncommitted remote files recoverable after a restart.
                with self.db.connect() as db:
                    db.execute("INSERT OR IGNORE INTO garbage (file_id,bucket,folder_id) VALUES (?,?,?)", (file_id, self.bucket, folder))
                    db.execute("""INSERT OR REPLACE INTO remote_files(file_id,bucket,folder_id,remote_name,payload,seen_at)
                                 VALUES (?,?,?,?,?,?)""", (file_id, self.bucket, folder, remote_name, '{}', now()))

            try:
                if path.stat().st_size <= self.chunk_limit:
                    send(path)
                else:
                    with path.open("rb") as source:
                        while source.tell() < path.stat().st_size:
                            with self.temporary() as chunk:
                                remaining = self.chunk_limit
                                with chunk.open("wb") as target:
                                    while remaining:
                                        block = source.read(min(1024 * 1024, remaining))
                                        if not block:
                                            break
                                        target.write(block)
                                        remaining -= len(block)
                                send(chunk)
                if etag is None:
                    with path.open("rb") as stream:
                        etag = hashlib.file_digest(stream, "md5").hexdigest()
                row = dict(bucket=self.bucket, key=key, file_id=uploaded[0]["file_id"], remote_name=uploaded[0]["remote_name"],
                           size=path.stat().st_size, etag=etag, content_type=content_type or "application/octet-stream",
                           metadata=json.dumps(metadata), modified=now(), status="available", missing_scans=0, checked_at="",
                           key_hash=hashlib.sha256(key.encode()).hexdigest())
                with self.db.connect() as db:
                    db.execute("""INSERT OR REPLACE INTO objects
                                 (bucket,key,file_id,remote_name,size,etag,content_type,metadata,modified,status,missing_scans,checked_at,key_hash)
                                 VALUES (:bucket,:key,:file_id,:remote_name,:size,:etag,:content_type,:metadata,:modified,:status,:missing_scans,:checked_at,:key_hash)""", row)
                    db.execute("DELETE FROM object_segments WHERE bucket=? AND key=?", (self.bucket, key))
                    db.executemany("""INSERT INTO object_segments
                                  (bucket,key,number,file_id,remote_name,folder_id,size,md5,key_hash)
                                  VALUES (:bucket,:key,:number,:file_id,:remote_name,:folder_id,:size,:md5,:key_hash)""", uploaded)
                    db.executemany("DELETE FROM garbage WHERE file_id=:file_id", uploaded)
                    db.executemany("INSERT OR IGNORE INTO garbage (file_id,bucket,folder_id) VALUES (:file_id,:bucket,:folder_id)",
                                   [dict(p, bucket=self.bucket) for p in previous])
            except Exception:
                with self.db.connect() as db:
                    db.executemany("INSERT OR IGNORE INTO garbage (file_id,bucket,folder_id) VALUES (:file_id,:bucket,:folder_id)", uploaded)
                self.collect_garbage()
                raise
            self.collect_garbage()
            row["part_count"] = len(uploaded)
            return row

    def delete(self, key):
        with self.lock:
            self.bucket_info()
            row = self.db.one("SELECT * FROM objects WHERE bucket=? AND key=?", (self.bucket, key))
            if row:
                segments = [dict(p, bucket=self.bucket) for p in self.segments(row)]
                with self.db.connect() as db:
                    db.executemany("INSERT OR IGNORE INTO garbage (file_id,bucket,folder_id) VALUES (:file_id,:bucket,:folder_id)", segments)
                    db.execute("DELETE FROM object_segments WHERE bucket=? AND key=?", (self.bucket, key))
                    db.execute("DELETE FROM objects WHERE bucket=? AND key=?", (self.bucket, key))
                self.collect_garbage()

    def collect_garbage(self):
        with self.lock:
            for row in self.db.all("SELECT * FROM garbage LIMIT 20"):
                try:
                    self.backend.delete(row["file_id"])
                    with self.db.connect() as db:
                        db.execute("DELETE FROM garbage WHERE file_id=?", (row["file_id"],))
                        db.execute("DELETE FROM remote_files WHERE file_id=?", (row["file_id"],))
                except Exception:
                    # Replacement is already committed; expose pending cleanup in admin status.
                    break

    def sync_remote(self, bucket=None):
        """Refresh one bucket's remote inventory and reconcile object segments atomically."""
        scoped = self.scope(bucket or self.bucket)
        with self.lock:
            scoped.bucket_info()
            folders = self.db.all("SELECT folder_id FROM bucket_folders WHERE bucket=? ORDER BY created,folder_id",
                                  (scoped.bucket,))
            if not folders:
                raise GatewayError("ServiceUnavailable", "No managed remote folders are registered for this bucket.", 503)
            attempted = now()
            inventory = {}
            try:
                for folder in folders:
                    folder_id = str(folder["folder_id"])
                    items = self.backend.list_files(folder_id)
                    if not isinstance(items, list):
                        raise GatewayError("ServiceUnavailable", "The remote listing was incomplete; cached state was preserved.", 503)
                    for item in items:
                        if not isinstance(item, dict):
                            raise GatewayError("ServiceUnavailable", "The remote listing contained an invalid item; cached state was preserved.", 503)
                        file_id = next((item.get(name) for name in ("id", "file_id", "fid", "f_id")
                                        if item.get(name) not in (None, "")), None)
                        if not isinstance(file_id, (str, int)) or isinstance(file_id, bool) or not str(file_id).strip():
                            raise GatewayError("ServiceUnavailable", "A remote file ID was missing; cached state was preserved.", 503)
                        file_id = str(file_id)
                        if file_id in inventory:
                            raise GatewayError("ServiceUnavailable", "The remote listing repeated a file ID; cached state was preserved.", 503)
                        remote_name = next((item.get(name) for name in ("name_all", "name", "file_name", "filename")
                                            if item.get(name) not in (None, "")), "")
                        inventory[file_id] = dict(file_id=file_id, bucket=scoped.bucket, folder_id=folder_id,
                                                  remote_name=str(remote_name), payload=json.dumps(item, ensure_ascii=False, default=str))
            except Exception as exc:
                with self.db.connect() as db:
                    db.execute("""INSERT INTO remote_syncs(bucket,attempted_at,error) VALUES (?,?,?)
                                 ON CONFLICT(bucket) DO UPDATE SET attempted_at=excluded.attempted_at,error=excluded.error""",
                               (scoped.bucket, attempted, str(exc)[:500]))
                raise

            checked = now()
            with self.db.connect() as db:
                db.execute("DELETE FROM remote_files WHERE bucket=?", (scoped.bucket,))
                db.executemany("""INSERT INTO remote_files(file_id,bucket,folder_id,remote_name,payload,seen_at)
                              VALUES (:file_id,:bucket,:folder_id,:remote_name,:payload,:seen_at)""",
                               [dict(item, seen_at=checked) for item in inventory.values()])
                db.execute("UPDATE object_segments SET present=0,checked_at=? WHERE bucket=?", (checked, scoped.bucket))
                for item in inventory.values():
                    db.execute("""UPDATE object_segments SET present=1,folder_id=?,checked_at=?,
                                 remote_name=CASE WHEN ?='' THEN remote_name ELSE ? END
                                 WHERE bucket=? AND file_id=?""",
                               (item["folder_id"], checked, item["remote_name"], item["remote_name"], scoped.bucket, item["file_id"]))
                db.execute("""UPDATE garbage SET missing_scans=CASE WHEN file_id IN
                             (SELECT file_id FROM remote_files WHERE bucket=?) THEN 0 ELSE missing_scans+1 END
                             WHERE bucket=?""", (scoped.bucket, scoped.bucket))
                db.execute("DELETE FROM garbage WHERE bucket=? AND missing_scans>=2", (scoped.bucket,))
                objects = db.execute("""SELECT o.key,o.missing_scans,count(s.number) AS part_count,
                                           sum(s.present) AS present_count
                                           FROM objects o LEFT JOIN object_segments s
                                           ON s.bucket=o.bucket AND s.key=o.key
                                           WHERE o.bucket=? GROUP BY o.key,o.missing_scans""", (scoped.bucket,)).fetchall()
                for row in objects:
                    complete = row["part_count"] > 0 and row["present_count"] == row["part_count"]
                    if complete:
                        status, missing_scans = "available", 0
                    else:
                        missing_scans = min(row["missing_scans"] + 1, 2)
                        status = "missing" if missing_scans >= 2 else "suspect"
                    db.execute("UPDATE objects SET status=?,missing_scans=?,checked_at=? WHERE bucket=? AND key=?",
                               (status, missing_scans, checked, scoped.bucket, row["key"]))
                db.execute("""INSERT INTO remote_syncs(bucket,checked_at,attempted_at,folder_count,file_count,error)
                             VALUES (?,?,?,?,?, '') ON CONFLICT(bucket) DO UPDATE SET
                             checked_at=excluded.checked_at,attempted_at=excluded.attempted_at,
                             folder_count=excluded.folder_count,file_count=excluded.file_count,error=''""",
                           (scoped.bucket, checked, attempted, len(folders), len(inventory)))
                missing = db.execute("SELECT count(*) FROM objects WHERE bucket=? AND status='missing'", (scoped.bucket,)).fetchone()[0]
                suspect = db.execute("SELECT count(*) FROM objects WHERE bucket=? AND status='suspect'", (scoped.bucket,)).fetchone()[0]
            return {"bucket": scoped.bucket, "checked_at": checked, "folder_count": len(folders),
                    "file_count": len(inventory), "missing": missing, "suspect": suspect}

    def sync_remote_if_due(self):
        interval = getattr(self.settings, "remote_sync_interval", 0)
        if interval <= 0:
            return
        interval = max(60, interval)
        due = []
        for bucket in self.db.all("SELECT name FROM buckets ORDER BY name"):
            sync = self.db.one("SELECT checked_at,attempted_at FROM remote_syncs WHERE bucket=?", (bucket["name"],))
            try:
                checked = datetime.fromisoformat(sync["checked_at"].replace("Z", "+00:00")).timestamp() if sync and sync["checked_at"] else 0
            except (ValueError, TypeError):
                checked = 0
            try:
                attempted = datetime.fromisoformat(sync["attempted_at"].replace("Z", "+00:00")).timestamp() if sync and sync["attempted_at"] else 0
            except (ValueError, TypeError):
                attempted = 0
            if time.time() - checked >= interval:
                due.append((attempted, bucket["name"]))
        if due:
            _, bucket = min(due)
            try:
                self.sync_remote(bucket)
            except Exception:
                log.exception("Remote listing refresh failed for bucket %s; prior cache and object states were preserved", bucket)

    def maintain(self):
        with self.lock:
            self.expire_uploads()
            if hasattr(self, "direct"):
                self.direct.maintain()
            self.collect_garbage()
        self.sync_remote_if_due()

    def create_upload(self, key, content_type, metadata):
        validate_key(key)
        with self.lock:
            self.bucket_info()
            self.expire_uploads()
            upload_id = uuid.uuid4().hex
            with self.db.connect() as db:
                db.execute("INSERT INTO uploads VALUES (?,?,?,?,?,?)",
                           (upload_id, self.bucket, key, content_type, json.dumps(metadata), time.time()))
            return upload_id

    def upload(self, upload_id, key):
        row = self.db.one("SELECT * FROM uploads WHERE id=? AND bucket=? AND key=?", (upload_id, self.bucket, key))
        if not row or row["created"] < time.time() - self.settings.multipart_hours * 3600:
            raise GatewayError("NoSuchUpload", "The multipart upload does not exist or has expired.", 404)
        return row

    def part(self, upload_id, key, number, path, etag):
        with self.lock:
            self.upload(upload_id, key)
            if not 1 <= number <= 10000:
                raise GatewayError("InvalidArgument", "Part number must be between 1 and 10000.")
            size = path.stat().st_size
            parts = self.db.all("SELECT * FROM parts WHERE upload_id=?", (upload_id,))
            if size + sum(p["size"] for p in parts if p["number"] != number) > self.limit:
                raise GatewayError("EntityTooLarge", "Multipart object exceeds the configured upload limit.", 413)
            target = self.tmp / (uuid.uuid4().hex + ".part")
            shutil.move(str(path), target)
            old = next((p for p in parts if p["number"] == number), None)
            try:
                with self.db.connect() as db:
                    db.execute("INSERT OR REPLACE INTO parts (upload_id,number,path,size,etag) VALUES (?,?,?,?,?)", (upload_id, number, str(target), size, etag))
            except Exception:
                target.unlink(missing_ok=True)
                raise
            if old:
                Path(old["path"]).unlink(missing_ok=True)

    def complete(self, upload_id, key, requested):
        with self.lock:
            upload = self.upload(upload_id, key)
            parts = {p["number"]: p for p in self.db.all("SELECT * FROM parts WHERE upload_id=?", (upload_id,))}
            numbers = [n for n, _ in requested]
            if not numbers or numbers != sorted(set(numbers)):
                raise GatewayError("InvalidPartOrder", "Parts must be in ascending order.")
            selected = []
            for number, etag in requested:
                part = parts.get(number)
                if not part or etag.strip('\"') != part["etag"]:
                    raise GatewayError("InvalidPart", "Part or ETag does not match.")
                if not Path(part["path"]).is_file():
                    raise GatewayError("InvalidPart", "The staged part is missing.")
                selected.append(part)
            if any(p["size"] < 5 * 1024 * 1024 for p in selected[:-1]):
                raise GatewayError("EntityTooSmall", "All parts except the last must be at least 5 MiB.")
            with self.temporary() as target:
                with target.open("wb") as stream:
                    for part in selected:
                        with Path(part["path"]).open("rb") as source:
                            shutil.copyfileobj(source, stream)
                etag = hashlib.md5(b"".join(bytes.fromhex(p["etag"]) for p in selected)).hexdigest() + f"-{len(selected)}"
                row = self.put(key, target, upload["content_type"], json.loads(upload["metadata"]), etag)
            # The upload was valid when completion acquired the lock. A slow remote
            # upload must not fail after committing because its staging TTL elapsed.
            self._remove_upload(upload_id)
            return row

    def abort(self, upload_id, key):
        with self.lock:
            self.upload(upload_id, key)
            self._remove_upload(upload_id)

    def _remove_upload(self, upload_id):
        parts = self.db.all("SELECT path FROM parts WHERE upload_id=?", (upload_id,))
        with self.db.connect() as db:
            db.execute("DELETE FROM parts WHERE upload_id=?", (upload_id,))
            db.execute("DELETE FROM uploads WHERE id=?", (upload_id,))
        for part in parts:
            try:
                Path(part["path"]).unlink(missing_ok=True)
            except OSError:
                log.warning("Could not remove staged part; maintenance will retry: %s", part["path"], exc_info=True)

    def expire_uploads(self):
        with self.lock:
            cutoff = time.time() - self.settings.multipart_hours * 3600
            for row in self.db.all("SELECT id FROM uploads WHERE created<?", (cutoff,)):
                self._remove_upload(row["id"])
            # Only remove abandoned temp files after the maximum staging lifetime.
            known = {p["path"] for p in self.db.all("SELECT path FROM parts")}
            for path in self.tmp.iterdir():
                if path.is_file() and str(path) not in known and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
