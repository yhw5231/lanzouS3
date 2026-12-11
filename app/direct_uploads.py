"""Metadata-only upload coordination for explicitly trusted native clients."""
import hashlib
import json
import secrets
import time
import uuid
from pathlib import Path

from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .auth import token_hash
from .errors import GatewayError
from .lanzou import SAFE_EXTENSIONS, upload_fields
from .storage import now, validate_key


class DirectUploads:
    def __init__(self, storage):
        self.storage, self.db = storage, storage.db

    def enabled(self):
        if not self.storage.settings.direct_upload_enabled:
            raise GatewayError("DirectUploadDisabled", "SDK 直传未启用，请配置 DIRECT_UPLOAD_ENABLED=true", 403)

    def pair(self, name, bucket="", days=30):
        self.enabled()
        with self.storage.lock:
            if bucket:
                self.storage.scope(bucket).bucket_info()
            client_id = uuid.uuid4().hex
            token = client_id + "." + secrets.token_urlsafe(32)
            row = dict(id=client_id, name=name, bucket=bucket, created=time.time(),
                       expires=time.time() + days * 86400)
            with self.db.connect() as db:
                db.execute("""INSERT INTO direct_clients(id,token_hash,name,bucket,created,expires)
                              VALUES (:id,:token_hash,:name,:bucket,:created,:expires)""",
                           dict(row, token_hash=token_hash(token)))
            return dict(row, token=token)

    def authenticate(self, request):
        self.enabled()
        authorization = request.headers.get("authorization", "")
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        row = self.db.one("SELECT * FROM direct_clients WHERE id=?", (token.split(".")[0],)) if len(token) <= 256 else None
        if not row or not secrets.compare_digest(row["token_hash"], token_hash(token)) or row["expires"] <= time.time():
            raise GatewayError("Unauthorized", "直传客户端凭证无效、已撤销或已过期", 401)
        return row

    def revoke(self, client_id):
        with self.storage.lock:
            with self.db.connect() as db:
                db.execute("DELETE FROM direct_clients WHERE id=?", (client_id,))
                db.execute("UPDATE direct_uploads SET state='aborted' WHERE client_id=? AND state='pending'", (client_id,))

    def task(self, client, upload_id, pending=False):
        self.check_client(client)
        row = self.db.one("SELECT * FROM direct_uploads WHERE id=? AND client_id=?", (upload_id, client["id"]))
        if not row:
            raise GatewayError("NoSuchUpload", "直传任务不存在", 404)
        if pending and (row["state"] != "pending" or row["expires"] <= time.time()):
            raise GatewayError("UploadNotActive", "直传任务已结束或过期", 409)
        return row

    def check_client(self, client):
        self.enabled()
        current = self.db.one("SELECT expires FROM direct_clients WHERE id=?", (client["id"],))
        if not current or current["expires"] <= time.time():
            raise GatewayError("Unauthorized", "直传客户端凭证已撤销或过期", 401)

    def describe(self, row):
        parts = self.db.all("SELECT * FROM direct_parts WHERE upload_id=? ORDER BY number", (row["id"],))
        for part in parts:
            part.pop("upload_id")
            part["fields"] = upload_fields(part["remote_name"], part["size"], part["folder_id"])
        state = "expired" if row["state"] == "pending" and row["expires"] <= time.time() else row["state"]
        return {"upload_id": row["id"], "bucket": row["bucket"], "key": row["key"], "size": row["size"],
                "etag": row["etag"], "state": state, "expires": row["expires"], "parts": parts,
                "result": json.loads(row["result"])}

    def prepare(self, client, body):
        self.enabled()
        validate_key(body.key)
        if client["bucket"] and client["bucket"] != body.bucket:
            raise GatewayError("AccessDenied", "此直传凭证仅允许指定桶的协调接口", 403)
        scoped = self.storage.scope(body.bucket)
        with self.storage.lock:
            self.check_client(client)
            scoped.bucket_info()
            existing = self.db.one("SELECT * FROM direct_uploads WHERE client_id=? AND request_id=?",
                                   (client["id"], body.request_id))
            if existing:
                parts = self.db.all("SELECT size,md5 FROM direct_parts WHERE upload_id=? ORDER BY number", (existing["id"],))
                if (any(existing[k] != getattr(body, k) for k in ("bucket", "key", "size", "etag", "content_type"))
                        or json.loads(existing["metadata"]) != body.metadata
                        or parts != [p.model_dump() for p in body.parts]):
                    raise GatewayError("IdempotencyConflict", "request_id 已用于不同的文件或参数", 409)
                return self.describe(existing)
            if body.size > scoped.limit:
                raise GatewayError("EntityTooLarge", "文件超过完整对象上限", 413)
            expected = max(1, (body.size + scoped.chunk_limit - 1) // scoped.chunk_limit)
            if expected != len(body.parts) or any(p.size != min(scoped.chunk_limit, max(0, body.size - i * scoped.chunk_limit))
                                                     for i, p in enumerate(body.parts)):
                raise GatewayError("InvalidArgument", "分卷大小与当前网关配置不符，请重新计算上传计划")
            if len(body.parts) == 1 and body.parts[0].md5 != body.etag:
                raise GatewayError("InvalidDigest", "单卷 MD5 必须与完整对象 MD5 一致")
            active = self.db.one("SELECT count(*) AS n FROM direct_uploads WHERE client_id=? AND state='pending'", (client["id"],))["n"]
            if active >= 32:
                raise GatewayError("TooManyUploads", "每个直传客户端最多保留 32 个活动任务，请取消或等待维护回收", 429)
            upload_id = uuid.uuid4().hex
            created = time.time()
            expires = created + self.storage.settings.multipart_hours * 3600
            row = dict(id=upload_id, client_id=client["id"], request_id=body.request_id,
                       bucket=body.bucket, key=body.key, size=body.size, etag=body.etag,
                       content_type=body.content_type, metadata=json.dumps(body.metadata), created=created,
                       expires=expires, state="pending", cleanup_after=expires + 86400, result="{}")
            suffix = Path(body.key).suffix.lower().lstrip(".")
            suffix = suffix if suffix in SAFE_EXTENSIONS else "zip"
            # Persist each reservation before choosing the next folder. Partial plans
            # survive a crash and are reclaimed as expired tasks.
            with self.db.connect() as db:
                db.execute("""INSERT INTO direct_uploads(id,client_id,request_id,bucket,key,size,etag,content_type,
                              metadata,created,expires,state,cleanup_after,result)
                              VALUES (:id,:client_id,:request_id,:bucket,:key,:size,:etag,:content_type,
                                      :metadata,:created,:expires,:state,:cleanup_after,:result)""", row)
            try:
                for index, part in enumerate(body.parts):
                    folder = scoped.upload_folder()
                    with self.db.connect() as db:
                        db.execute("""INSERT INTO direct_parts(upload_id,number,folder_id,remote_name,size,byte_offset,md5)
                                      VALUES (?,?,?,?,?,?,?)""", (upload_id, index + 1, folder,
                                   f"s3d_{upload_id}_{index + 1:05d}.{suffix}", part.size,
                                   index * scoped.chunk_limit, part.md5))
            except Exception:
                self.abort(client, upload_id)
                raise
            return self.describe(row)

    @staticmethod
    def identity(item):
        file_id = next((str(item[k]) for k in ("id", "file_id", "fid", "f_id") if item.get(k) not in (None, "")), "")
        name = next((str(item[k]) for k in ("name_all", "name", "file_name", "filename") if item.get(k) not in (None, "")), "")
        return file_id, name

    def verify(self, part, items, claimed=""):
        matches = [item for item in items if self.identity(item)[1] == part["remote_name"]]
        if not matches:
            raise GatewayError("RemotePartNotFound", "计划分卷尚未在指定目录可见；上传结果可能延迟，可稍后重试", 409)
        if len(matches) != 1:
            raise GatewayError("RemotePartUnconfirmed", "目录中未找到唯一的计划文件；可稍后重试，勿重复上传", 409)
        item = matches[0]
        file_id, _ = self.identity(item)
        if not file_id or len(file_id) > 255 or (claimed and claimed != file_id) or (part["file_id"] and part["file_id"] != file_id):
            raise GatewayError("RemotePartMismatch", "文件 ID 与计划目录、文件名或既有回报不一致", 409)
        # The web API usually returns rounded display sizes. Compare only explicit
        # integer byte counts, never interpret a rounded "1.2 M" as exact bytes.
        for field in ("size_bytes", "file_size", "size"):
            value = item.get(field)
            if (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, str) and value.isdigit()):
                if int(value) != part["size"]:
                    raise GatewayError("RemotePartMismatch", "远端分卷大小与上传计划不一致", 409)
                break
        if self.db.one("SELECT file_id FROM object_segments WHERE file_id=?", (file_id,)) or self.db.one(
                "SELECT file_id FROM direct_parts WHERE file_id=? AND upload_id!=?", (file_id, part["upload_id"])):
            raise GatewayError("RemotePartMismatch", "文件 ID 已用于其他对象或任务", 409)
        return file_id, item

    def report(self, client, upload_id, number, file_id=""):
        with self.storage.lock:
            self.task(client, upload_id, pending=True)
            part = self.db.one("SELECT * FROM direct_parts WHERE upload_id=? AND number=?", (upload_id, number))
            if not part:
                raise GatewayError("InvalidPart", "无此分卷", 404)
            confirmed, _ = self.verify(part, self.storage.backend.list_files(part["folder_id"]), file_id)
            with self.db.connect() as db:
                db.execute("UPDATE direct_parts SET file_id=? WHERE upload_id=? AND number=?", (confirmed, upload_id, number))
            return {"number": number, "file_id": confirmed}

    def complete(self, client, upload_id):
        with self.storage.lock:
            row = self.task(client, upload_id)
            if row["state"] == "completed":
                return json.loads(row["result"])
            self.task(client, upload_id, pending=True)
            parts = self.db.all("SELECT * FROM direct_parts WHERE upload_id=? ORDER BY number", (upload_id,))
            if not parts or sum(p["size"] for p in parts) != row["size"]:
                raise GatewayError("InvalidPart", "上传计划不完整，请取消后重新创建", 409)
            inventories = {folder: self.storage.backend.list_files(folder) for folder in {p["folder_id"] for p in parts}}
            verified = [self.verify(p, inventories[p["folder_id"]]) for p in parts]
            if len({file_id for file_id, _ in verified}) != len(parts):
                raise GatewayError("RemotePartMismatch", "不同分卷返回了同一文件 ID", 409)
            scoped = self.storage.scope(row["bucket"])
            old = self.db.one("SELECT * FROM objects WHERE bucket=? AND key=?", (row["bucket"], row["key"]))
            previous = scoped.segments(old) if old else []
            modified = now()
            result = dict(bucket=row["bucket"], key=row["key"], etag=row["etag"], size=row["size"],
                          part_count=len(parts), modified=modified)
            obj = dict(row, file_id=verified[0][0], remote_name=parts[0]["remote_name"], modified=modified,
                       key_hash=hashlib.sha256(row["key"].encode()).hexdigest())
            with self.db.connect() as db:
                db.execute("""INSERT OR REPLACE INTO objects(bucket,key,file_id,remote_name,size,etag,content_type,
                              metadata,modified,status,missing_scans,checked_at,key_hash)
                              VALUES (:bucket,:key,:file_id,:remote_name,:size,:etag,:content_type,:metadata,
                                      :modified,'available',0,'',:key_hash)""", obj)
                db.execute("DELETE FROM object_segments WHERE bucket=? AND key=?", (row["bucket"], row["key"]))
                for part, (file_id, item) in zip(parts, verified):
                    segment = dict(part, bucket=row["bucket"], key=row["key"], key_hash=obj["key_hash"], file_id=file_id)
                    db.execute("""INSERT INTO object_segments(bucket,key,number,file_id,remote_name,folder_id,size,md5,key_hash)
                                  VALUES (:bucket,:key,:number,:file_id,:remote_name,:folder_id,:size,:md5,:key_hash)""", segment)
                    db.execute("UPDATE direct_parts SET file_id=? WHERE upload_id=? AND number=?", (file_id, upload_id, part["number"]))
                    db.execute("""INSERT OR REPLACE INTO remote_files(file_id,bucket,folder_id,remote_name,payload,seen_at)
                                  VALUES (?,?,?,?,?,?)""", (file_id, row["bucket"], part["folder_id"], part["remote_name"], json.dumps(item), modified))
                db.executemany("INSERT OR IGNORE INTO garbage(file_id,bucket,folder_id) VALUES (:file_id,:bucket,:folder_id)",
                               [dict(p, bucket=row["bucket"]) for p in previous])
                db.execute("UPDATE direct_uploads SET state='completed',result=? WHERE id=?", (json.dumps(result), upload_id))
            scoped.collect_garbage()
            return result

    def abort(self, client, upload_id):
        with self.storage.lock:
            row = self.task(client, upload_id)
            if row["state"] == "completed":
                raise GatewayError("UploadAlreadyCompleted", "已提交任务不能取消，请使用对象删除接口", 409)
            if row["state"] == "pending":
                with self.db.connect() as db:
                    db.execute("UPDATE direct_uploads SET state='aborted' WHERE id=?", (upload_id,))
            return {"state": "aborted" if row["state"] == "pending" else row["state"]}

    def maintain(self):
        # Only scan expired task folders after a grace period for in-flight uploads.
        # This is orphan cleanup, never a bucket inventory replacement/reconciliation.
        with self.storage.lock:
            with self.db.connect() as db:
                db.execute("UPDATE direct_uploads SET state='expired' WHERE state='pending' AND expires<?", (time.time(),))
            for row in self.db.all("SELECT * FROM direct_uploads WHERE state IN ('expired','aborted') AND cleanup_after<? LIMIT 20", (time.time(),)):
                parts = self.db.all("SELECT * FROM direct_parts WHERE upload_id=?", (row["id"],))
                inventory = {folder: self.storage.backend.list_files(folder) for folder in {p["folder_id"] for p in parts}}
                garbage = []
                for part in parts:
                    for item in inventory[part["folder_id"]]:
                        file_id, name = self.identity(item)
                        if name == part["remote_name"] and file_id and not self.db.one("SELECT file_id FROM object_segments WHERE file_id=?", (file_id,)):
                            garbage.append(dict(file_id=file_id, bucket=row["bucket"], folder_id=part["folder_id"]))
                with self.db.connect() as db:
                    db.executemany("INSERT OR IGNORE INTO garbage(file_id,bucket,folder_id) VALUES (:file_id,:bucket,:folder_id)", garbage)
                    db.execute("UPDATE direct_uploads SET state='cleaned' WHERE id=?", (row["id"],))


class PairClient(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    bucket: str = Field(default="", max_length=63)
    days: int = Field(default=30, ge=1, le=365)


class PlannedPart(BaseModel):
    size: int = Field(ge=0)
    md5: str = Field(pattern=r"^[0-9a-f]{32}$")


class UploadPlan(BaseModel):
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    bucket: str = Field(min_length=3, max_length=63)
    key: str = Field(min_length=1, max_length=1024)
    size: int = Field(ge=0)
    etag: str = Field(pattern=r"^[0-9a-f]{32}$")
    content_type: str = Field(default="application/octet-stream", max_length=512)
    metadata: dict[str, str] = Field(default_factory=dict, max_length=100)
    parts: list[PlannedPart] = Field(min_length=1, max_length=10000)


def register_routes(app, storage, admin):
    service = DirectUploads(storage)
    storage.direct = service

    async def trusted(request: Request):
        client = await run_in_threadpool(service.authenticate, request)
        # No file bodies are accepted by this API. Bound even chunked requests.
        if request.method in {"POST", "PUT"}:
            size = 0
            chunks = []
            async for chunk in request.stream():
                size += len(chunk)
                if size > 2 * 1024 * 1024:
                    raise GatewayError("EntityTooLarge", "直传协调接口仅接收最多 2 MiB 元数据", 413)
                chunks.append(chunk)
            request.state.direct_body = b"".join(chunks)
        return client

    @app.post("/api/direct-clients", dependencies=[Depends(admin)])
    async def pair(body: PairClient):
        return await run_in_threadpool(service.pair, body.name, body.bucket, body.days)

    @app.get("/api/direct-clients", dependencies=[Depends(admin)])
    async def clients():
        return {"items": service.db.all("SELECT id,name,bucket,created,expires FROM direct_clients ORDER BY created")}

    @app.delete("/api/direct-clients/{client_id}", dependencies=[Depends(admin)])
    async def revoke(client_id: str):
        await run_in_threadpool(service.revoke, client_id)
        return {"ok": True}

    @app.get("/api/direct/config")
    async def config(client=Depends(trusted)):
        return {"chunk_size": storage.chunk_limit, "max_size": storage.limit, "max_parts": 10000,
                "bucket": client["bucket"], "client_id": client["id"]}

    @app.post("/api/direct/uploads")
    async def prepare(request: Request, client=Depends(trusted)):
        # Validate only after the bounded body reader; FastAPI model parameters
        # would eagerly read an unbounded request before dependencies run.
        from pydantic import ValidationError
        try:
            body = UploadPlan.model_validate_json(request.state.direct_body)
        except ValidationError:
            raise GatewayError("InvalidArgument", "上传计划 JSON 或字段格式不合法")
        return await run_in_threadpool(service.prepare, client, body)

    @app.get("/api/direct/uploads/{upload_id}")
    async def status(upload_id: str, client=Depends(trusted)):
        return service.describe(service.task(client, upload_id))

    @app.post("/api/direct/uploads/{upload_id}/credentials")
    async def credentials(upload_id: str, client=Depends(trusted)):
        def export():
            with storage.lock:
                service.task(client, upload_id, pending=True)
                return storage.backend.upload_parameters()
        result = await run_in_threadpool(export)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/direct/uploads/{upload_id}/parts/{number}")
    async def report(upload_id: str, number: int, request: Request, client=Depends(trusted)):
        try:
            body = json.loads(request.state.direct_body or b"{}")
            file_id = body.get("file_id", "")
            if not isinstance(file_id, str) or len(file_id) > 255:
                raise ValueError
        except (ValueError, AttributeError):
            raise GatewayError("InvalidArgument", "file_id 格式不合法")
        return await run_in_threadpool(service.report, client, upload_id, number, file_id)

    @app.post("/api/direct/uploads/{upload_id}/complete")
    async def complete(upload_id: str, client=Depends(trusted)):
        return await run_in_threadpool(service.complete, client, upload_id)

    @app.delete("/api/direct/uploads/{upload_id}")
    async def abort(upload_id: str, client=Depends(trusted)):
        return await run_in_threadpool(service.abort, client, upload_id)
