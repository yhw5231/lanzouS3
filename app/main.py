import asyncio
import json
import logging
import re
import secrets
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
from cryptography.fernet import InvalidToken
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .auth import password_hash, password_matches, token_hash
from .config import Settings
from .db import Database
from .direct_uploads import register_routes as register_direct_routes
from .downloads import describe, manifest as download_manifest, part_link
from .errors import GatewayError
from .lanzou import LanzouClient
from .s3 import download, handle, spool, xml_error
from .storage import Storage, now, validate_key

log = logging.getLogger("uvicorn.error")


class Login(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class Account(BaseModel):
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)
    cookie: str = Field(default="", max_length=16384)
    user_agent: str = Field(default="", max_length=512)


class GatewayConfig(BaseModel):
    bucket: str = Field(default="lanzou", pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    folder_id: int = Field(default=-1, ge=-1)
    max_size_mb: int = Field(default=4096, ge=1, le=1048576)
    chunk_size_mb: int = Field(default=100, ge=1, le=4096)
    folder_file_limit: int = Field(default=500, ge=1, le=10000)
    access_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    secret_key: str = Field(default="", max_length=256)


class BucketConfig(BaseModel):
    name: str = Field(min_length=3, max_length=63)


def create_app(settings=None, backend=None):
    settings = settings or Settings()
    db = Database(settings.data_dir, settings.database_url)
    initial_password = None
    if settings.admin_password:
        if len(settings.admin_password) < 12:
            raise ValueError("ADMIN_PASSWORD must be at least 12 characters")
        saved_hash = db.get("admin_hash")
        if not saved_hash or not password_matches(settings.admin_password, saved_hash):
            db.set("admin_hash", password_hash(settings.admin_password))
            with db.connect() as connection:
                connection.execute("DELETE FROM sessions")
    elif not db.get("admin_hash"):
        initial_password = secrets.token_urlsafe(18)
        db.set("admin_hash", password_hash(initial_password))
    if not db.get("credentials", secret=True):
        db.set("credentials", {"access_key": "LZ" + secrets.token_hex(10).upper(),
                               "secret_key": secrets.token_urlsafe(32)}, secret=True)
    if not db.get("created"):
        db.set("created", now())
    storage = Storage(db, backend or LanzouClient(db), settings)
    failures = defaultdict(deque)

    @asynccontextmanager
    async def lifespan(app):
        if initial_password:
            log.warning("First startup administrator password: %s", initial_password)
        await run_in_threadpool(storage.expire_uploads)
        stop = asyncio.Event()

        async def maintenance():
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.maintenance_interval)
                except TimeoutError:
                    try:
                        keepalive = getattr(storage.backend, "keepalive_if_due", None)
                        if keepalive:
                            await run_in_threadpool(keepalive, settings.account_keepalive_interval)
                    except Exception:
                        log.exception("Account keepalive failed; see account connection status for details")
                    try:
                        await run_in_threadpool(storage.maintain)
                    except Exception:
                        log.exception("Gateway maintenance failed; will retry on the next interval")

        task = asyncio.create_task(maintenance())
        try:
            yield
        finally:
            stop.set()
            await task
            if hasattr(storage.backend, "close"):
                storage.backend.close()
            db.close()

    app = FastAPI(title="蓝奏云 S3 / OBS 网关", version="0.1.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.storage = storage
    app.state.db = db

    @app.middleware("http")
    async def headers(request, call_next):
        request.state.request_id = uuid.uuid4().hex
        origin = request.headers.get("origin")
        if request.method not in ("GET", "HEAD", "OPTIONS") and origin:
            if origin.rstrip("/") not in {str(request.base_url).rstrip("/"), settings.public_url}:
                return JSONResponse({"message": "不允许跨域写入"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["x-amz-request-id"] = request.state.request_id
        response.headers["x-obs-request-id"] = request.state.request_id
        if request.url.path.startswith(("/api/", "/admin", "/d/")):
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path.startswith("/assets/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(GatewayError)
    async def gateway_error(request, exc):
        if request.url.path.startswith(("/api/", "/d/")):
            return JSONResponse({"code": exc.code, "message": exc.message}, status_code=exc.status, headers=exc.headers)
        return xml_error(exc, request.state.request_id)

    @app.exception_handler(httpx.HTTPError)
    async def network_error(request, exc):
        return await gateway_error(request, GatewayError("ServiceUnavailable", "蓝奏云网络请求失败，请稍后重试", 503))

    async def admin(request: Request):
        token = request.cookies.get("lanzou_admin", "")
        row = db.one("SELECT * FROM sessions WHERE token=? AND expires>?", (token_hash(token), time.time()))
        if not row:
            raise GatewayError("Unauthorized", "请先登录管理后台", 401)
        if request.method not in ("GET", "HEAD"):
            csrf = request.headers.get("x-csrf-token", "")
            if not secrets.compare_digest(csrf, row["csrf"]):
                raise GatewayError("Forbidden", "会话验证失败，请刷新页面后重试", 403)
        return row

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/", include_in_schema=False)
    async def page():
        return FileResponse(Path(__file__).parent / "static" / "index.html", headers={
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"})

    app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "static"), name="assets")

    @app.post("/api/login")
    async def login(body: Login, request: Request):
        ip = request.client.host if request.client else "unknown"
        recent = failures[ip]
        while recent and recent[0] < time.time() - 300:
            recent.popleft()
        if len(recent) >= 10:
            raise GatewayError("TooManyRequests", "尝试次数过多，请五分钟后重试", 429)
        if not await run_in_threadpool(password_matches, body.password, db.get("admin_hash")):
            recent.append(time.time())
            raise GatewayError("Unauthorized", "管理密码不正确", 401)
        failures.pop(ip, None)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with db.connect() as connection:
            connection.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
            connection.execute("INSERT INTO sessions VALUES (?,?,?)",
                               (token_hash(token), csrf, time.time() + settings.session_hours * 3600))
        response = JSONResponse({"csrf": csrf})
        response.set_cookie("lanzou_admin", token, httponly=True, secure=settings.secure_cookie,
                            samesite="strict", max_age=settings.session_hours * 3600, path="/")
        return response

    @app.get("/api/session")
    async def session(row=Depends(admin)):
        return {"csrf": row["csrf"]}

    @app.post("/api/logout")
    async def logout(row=Depends(admin)):
        with db.connect() as connection:
            connection.execute("DELETE FROM sessions WHERE token=?", (row["token"],))
        response = JSONResponse({"ok": True})
        response.delete_cookie("lanzou_admin")
        return response

    @app.get("/api/config", dependencies=[Depends(admin)])
    def config(request: Request):
        creds = db.get("credentials", secret=True)
        account = db.get("account", {}, secret=True)
        buckets = storage.buckets()
        gateway = db.get("gateway", {})
        return {"bucket": gateway.get("bucket", "lanzou"), "folder_id": gateway.get("folder_id", -1),
                "max_size_mb": gateway.get("max_size_mb", 4096), "access_key": creds["access_key"],
                "chunk_size_mb": gateway.get("chunk_size_mb", 100),
                "folder_file_limit": gateway.get("folder_file_limit", 500),
                "username": account.get("username", ""), "password_saved": bool(account.get("password")),
                "user_agent": account.get("user_agent", ""),
                "cookie_saved": bool(db.get("lanzou_cookies", [], secret=True)),
                "database_backend": db.dialect,
                "remote_sync_interval": settings.remote_sync_interval,
                "account_keepalive_interval": settings.account_keepalive_interval,
                "direct_upload_enabled": settings.direct_upload_enabled,
                "account_health": db.get("account_health", {}),
                "endpoint": settings.public_url or str(request.base_url).rstrip("/"),
                "objects": sum(b["objects"] for b in buckets), "bytes": sum(b["bytes"] for b in buckets),
                "buckets": buckets,
                "pending_cleanup": db.one("SELECT count(*) AS n FROM garbage")["n"]}

    @app.get("/api/credentials", dependencies=[Depends(admin)])
    async def credentials():
        return db.get("credentials", secret=True)

    @app.put("/api/config", dependencies=[Depends(admin)])
    async def save_config(body: GatewayConfig):
        if body.bucket in {"admin", "assets", "healthz", "api"} or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", body.bucket) or ".." in body.bucket:
            raise GatewayError("InvalidArgument", "存储桶名称不合法或与系统路径冲突")
        if body.secret_key and len(body.secret_key) < 16:
            raise GatewayError("InvalidArgument", "Secret Key 至少需要 16 个字符")
        def save():
            with storage.lock:
                # The configured folder is the parent for newly created buckets.
                creds = db.get("credentials", secret=True)
                db.set("credentials", dict(access_key=body.access_key, secret_key=body.secret_key or creds["secret_key"]), secret=True)
                db.set("gateway", body.model_dump(exclude={"access_key", "secret_key"}))
        await run_in_threadpool(save)
        return {"ok": True}

    @app.post("/api/account", dependencies=[Depends(admin)])
    async def account(body: Account):
        def connect():
            with storage.lock:
                saved = db.get("account", {}, secret=True)
                username = body.username.strip() or saved.get("username", "")
                if body.cookie:
                    agent = body.user_agent.strip() or saved.get("user_agent", "")
                    storage.backend.import_cookie(body.cookie, user_agent=agent)
                    db.set("account", {"username": username, "password": body.password or (saved.get("password", "") if username == saved.get("username", "") else ""), "user_agent": agent}, secret=True)
                else:
                    password = body.password or (saved.get("password", "") if username == saved.get("username", "") else "")
                    if not username or not password:
                        raise GatewayError("InvalidArgument", "请输入蓝奏云账号和密码，或提供 Cookie；更换账号时需重新输入密码")
                    storage.backend.login(username, password)
                    db.set("account", {"username": username, "password": password, "user_agent": saved.get("user_agent", "")}, secret=True)
        await run_in_threadpool(connect)
        return {"connected": True, "message": "登录成功"}

    @app.post("/api/account/check", dependencies=[Depends(admin)])
    async def check():
        return await run_in_threadpool(storage.backend.status)

    @app.get("/api/folders", dependencies=[Depends(admin)])
    async def folders(parent: int = -1):
        return {"items": await run_in_threadpool(storage.backend.folders, parent)}

    @app.get("/api/objects", dependencies=[Depends(admin)])
    def objects(bucket: str = "", prefix: str = "", offset: int = 0, limit: int = 100,
                status: Literal["all", "unchecked", "normal", "suspect", "missing"] = "all",
                sort: Literal["key", "-key", "modified", "-modified", "size", "-size"] = "key"):
        bucket = bucket or storage.bucket
        storage.scope(bucket).bucket_info()
        limit, offset = min(max(limit, 1), 500), max(offset, 0)
        conditions, args = ["bucket=?"], [bucket]
        if prefix:
            conditions.append("substr(key,1,?)=?")
            args.extend([len(prefix), prefix])
        if status in ("normal", "unchecked"):
            conditions.append("status='available'")
            conditions.append("checked_at=''" if status == "unchecked" else "checked_at!=''")
        elif status != "all":
            conditions.append("status=?")
            args.append(status)
        where = " AND ".join(conditions)
        # A stable key tie-breaker keeps equal sizes/timestamps on distinct pages.
        order = {"key": "key", "-key": "key DESC", "size": "size, key", "-size": "size DESC, key",
                 "modified": "modified, key", "-modified": "modified DESC, key"}[sort]
        rows = db.all(f"""SELECT bucket,key,size,etag,content_type,modified,remote_name,file_id,status,checked_at,
                          (SELECT CASE WHEN count(*)=0 THEN 1 ELSE count(*) END FROM object_segments s
                           WHERE s.bucket=objects.bucket AND s.key=objects.key) AS part_count
                          FROM objects WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?""", [*args, limit, offset])
        total = db.one(f"SELECT count(*) AS n FROM objects WHERE {where}", args)["n"]
        return {"items": rows, "total": total, "offset": offset, "limit": limit}

    @app.post("/api/remote/sync", dependencies=[Depends(admin)])
    async def sync_remote(bucket: str = ""):
        return await run_in_threadpool(storage.sync_remote, bucket or storage.bucket)

    @app.put("/api/objects/upload", dependencies=[Depends(admin)])
    async def admin_upload(request: Request, key: str, bucket: str = ""):
        scoped = storage.scope(bucket or storage.bucket)
        scoped.bucket_info()
        validate_key(key)
        with storage.temporary() as path:
            etag = await spool(request, path, storage.limit, "UNSIGNED-PAYLOAD")
            row = await run_in_threadpool(scoped.put, key, path, request.headers.get("content-type", "application/octet-stream"), {}, etag)
        return {"key": row["key"], "etag": row["etag"], "size": row["size"], "part_count": row["part_count"]}

    @app.delete("/api/objects", dependencies=[Depends(admin)])
    async def remove(key: str, bucket: str = ""):
        await run_in_threadpool(storage.scope(bucket or storage.bucket).delete, key)
        return {"ok": True}

    @app.get("/api/objects/link", dependencies=[Depends(admin)])
    async def link(request: Request, key: str, bucket: str = "", expires: int = 3600):
        bucket = bucket or storage.bucket
        row = storage.scope(bucket).get(key)
        endpoint = settings.public_url or str(request.base_url).rstrip("/")
        return await run_in_threadpool(describe, storage.scope(bucket), row, endpoint, expires)

    @app.post("/api/cleanup", dependencies=[Depends(admin)])
    async def cleanup():
        await run_in_threadpool(storage.maintain)
        return {"pending": db.one("SELECT count(*) AS n FROM garbage")["n"]}

    @app.api_route("/d/{token}", methods=["GET", "HEAD"])
    async def public_download(token: str, request: Request, part: int = 0, manifest: bool = False):
        try:
            item = json.loads(db.cipher.decrypt(token.encode(), ttl=604800))
            if item["expires"] < time.time():
                raise ValueError
            row = storage.scope(item["bucket"]).get(item["key"])
            if (item.get("modified", row["modified"]) != row["modified"]
                    or item.get("etag", row["etag"]) != row["etag"]):
                raise ValueError
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise GatewayError("AccessDenied", "下载链接已失效", 403)
        scoped = storage.scope(item["bucket"])
        if part:
            return await run_in_threadpool(part_link, scoped, row, part)
        if request.method == "GET" and (manifest or len(scoped.segments(row)) > 1):
            result = await run_in_threadpool(download_manifest, scoped, row, str(request.url).split("?")[0])
            return JSONResponse(result, headers={"Content-Disposition": "attachment; filename=download.lanzou.json"})
        return await run_in_threadpool(download, scoped, row, request)

    @app.get("/api/buckets", dependencies=[Depends(admin)])
    async def buckets():
        return {"items": storage.buckets()}

    @app.post("/api/buckets", dependencies=[Depends(admin)])
    async def create_bucket(body: BucketConfig):
        return await run_in_threadpool(storage.create_bucket, body.name)

    @app.delete("/api/buckets", dependencies=[Depends(admin)])
    async def remove_bucket(name: str):
        await run_in_threadpool(storage.scope(name).delete_bucket)
        return {"ok": True}

    register_direct_routes(app, storage, admin)

    @app.api_route("/", methods=["GET", "PUT", "POST", "DELETE", "HEAD"])
    async def root(request: Request):
        if request.method == "GET" and not request.headers.get("authorization") and not request.query_params:
            return RedirectResponse("/admin", status_code=302)
        return await handle(request)

    @app.api_route("/{path:path}", methods=["GET", "PUT", "POST", "DELETE", "HEAD", "OPTIONS"])
    async def s3(request: Request):
        return await handle(request)

    return app
