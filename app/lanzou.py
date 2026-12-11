"""Lanzou web adapter; no JavaScript from remote pages is executed."""
import html
import json
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .errors import LanzouError

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SAFE_EXTENSIONS = set("zip rar apk ipa txt exe 7z db tar pdf epub mobi azw azw3 lua jar dmg ppt pptx xls xlsx mp3 iso img ttf dll crx conf deb rpm flac pkg cfg doc docx".split())


def upload_fields(name, size, folder_id):
    return {"task": "1", "vie": "2", "ve": "2", "id": "WU_FILE_0",
            "folder_id_bb_n": str(folder_id), "folder_id": str(folder_id),
            "name": name, "size": str(size), "type": "application/octet-stream"}


def challenge_cookie(page: str):
    match = re.search(r"var\s+arg1\s*=\s*['\"]([0-9a-f]{40})", page, re.I)
    if not match:
        return None
    positions = [15, 35, 29, 24, 33, 16, 1, 38, 10, 9, 19, 31, 40, 27, 22, 23, 25, 13, 6, 11,
                 39, 18, 20, 8, 14, 21, 32, 26, 2, 30, 7, 4, 17, 5, 3, 28, 34, 37, 12, 36]
    value = bytes.fromhex("".join(match[1][i - 1] for i in positions))
    mask = bytes.fromhex("3000176000856006061501533003690027800375")
    return bytes(a ^ b for a, b in zip(value, mask)).hex()


def trusted_url(url: str):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme not in {"https", "http"} or parsed.username or parsed.password
            or parsed.port not in (None, 80, 443)
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)*(?:lanzou[a-z]*\.com|woozooo\.com)", host, re.I)):
        raise LanzouError("蓝奏云返回了不受信任的地址")
    return url


def text(response):
    try:
        return response.content.decode("utf-8")
    except UnicodeDecodeError:
        return response.content.decode("gb18030", errors="replace")


class LanzouClient:
    base = "https://up.woozooo.com"

    def __init__(self, db, transport=None):
        self.db = db
        self.lock = threading.RLock()
        self._last_activity = 0.0
        self._last_keepalive = 0.0
        self._next_relogin = 0.0
        self._relogin_failures = 0
        agent = db.get("account", {}, secret=True).get("user_agent") or USER_AGENT
        self.client = httpx.Client(headers={"User-Agent": agent}, timeout=120,
                                   follow_redirects=False, transport=transport)
        # Keep authentication cookies away from public download hosts.
        self.public = httpx.Client(headers={"User-Agent": agent}, timeout=60,
                                   follow_redirects=False, transport=transport)
        for c in db.get("lanzou_cookies", [], secret=True):
            self.client.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])

    def close(self):
        self.client.close()
        self.public.close()

    def _persist(self):
        self.db.set("lanzou_cookies", [dict(name=c.name, value=c.value, domain=c.domain, path=c.path)
                                           for c in self.client.cookies.jar], secret=True)

    def _health(self, state, error="", **fields):
        health = self.db.get("account_health", {})
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        health.update(state=state, checked_at=timestamp, error=error, **fields)
        if state == "connected":
            health["last_success_at"] = timestamp
            self._last_activity = time.monotonic()
        self.db.set("account_health", health)

    def _relogin(self):
        account = self.db.get("account", {}, secret=True)
        if not account.get("username") or not account.get("password"):
            raise LanzouError("蓝奏云登录已失效，请重新登录或导入 Cookie")
        if time.monotonic() < self._next_relogin:
            raise LanzouError("蓝奏云自动重登暂缓，请稍后重试；如需验证，请在网页完成后重新导入 Cookie")
        # Retry authentication only after an explicit session-expired response.
        # Back off failed logins to avoid a burst of password requests.
        self._relogin_failures += 1
        self._next_relogin = time.monotonic() + min(300 * 2 ** min(self._relogin_failures - 1, 3), 1800)
        self.login(account["username"], account["password"])

    def _request(self, method, url, *, public=False, **kwargs):
        client = self.public if public else self.client
        trusted_url(url)
        try:
            for _ in range(6):
                response = client.request(method, url, **kwargs)
                if response.is_redirect:
                    url = trusted_url(urljoin(str(response.url), response.headers["location"]))
                    if response.status_code in (301, 302, 303):
                        method, kwargs = "GET", {}
                    continue
                token = challenge_cookie(text(response))
                if token:
                    client.cookies.set("acw_sc__v2", token, domain=urlsplit(url).hostname)
                    continue
                response.raise_for_status()
                return response
        except httpx.HTTPError as exc:
            raise LanzouError("蓝奏云网络请求失败，请检查网络后重试") from exc
        raise LanzouError("蓝奏云要求额外验证，请在浏览器登录后导入 Cookie")

    def _json(self, response):
        try:
            return response.json()
        except ValueError as exc:
            raise LanzouError("蓝奏云返回非 JSON 数据，可能需要重新登录或完成验证") from exc

    def _check(self, result):
        if str(result.get("zt")) not in ("1", "2"):
            detail = result.get("info") or result.get("msgs") or result.get("text")
            if not isinstance(detail, str):
                detail = "操作失败"
            detail = re.sub(r"<[^>]+>", "", detail)[:200]
            raise LanzouError(f"蓝奏云：{detail}")
        return result

    def _rpc(self, task, **fields):
        with self.lock:
            data = {"task": str(task), **{k: str(v) for k, v in fields.items()}}
            expired = False
            try:
                result = self._json(self._request("POST", self.base + "/doupload.php", data=data,
                                                  headers={"Referer": self.base + "/mydisk.php"}))
                if str(result.get("zt")) == "9":
                    expired = True
                    self._relogin()
                    result = self._json(self._request("POST", self.base + "/doupload.php", data=data,
                                                      headers={"Referer": self.base + "/mydisk.php"}))
                    if str(result.get("zt")) == "9":
                        self._next_relogin = time.monotonic() + 300
                        raise LanzouError("蓝奏云重新登录后会话仍不可用，请在网页完成验证并导入 Cookie")
                result = self._check(result)
                self._persist()
                self._health("connected")
                return result
            except LanzouError as exc:
                self._health("expired" if expired else "error", str(exc))
                raise

    def keepalive_if_due(self, interval=1800):
        if interval <= 0:
            return False
        with self.lock:
            if time.monotonic() - max(self._last_activity, self._last_keepalive) < max(60, interval):
                return False
            account = self.db.get("account", {}, secret=True)
            if not self.client.cookies and not (account.get("username") and account.get("password")):
                return False
            self._last_keepalive = time.monotonic()
            # Root folders are sufficient to check the session. No task=5 file scans.
            self._rpc(47, folder_id=-1)
            return True

    def login(self, username: str, password: str):
        with self.lock:
            previous = list(self.client.cookies.jar)
            self.client.cookies.clear()
            try:
                page = self._request("GET", self.base + "/account.php?action=login")
                markup = text(page)
                modern = re.search(r"(?:document\.location\.href|window\.location\.href)\s*=\s*['\"](https://accounts\.woozooo\.com/[^'\"]+)", markup)
                if modern or page.url.host == "accounts.woozooo.com":
                    login_url = html.unescape(modern[1]) if modern else str(page.url)
                    if modern:
                        self._request("GET", login_url)
                    result = self._check(self._json(self._request(
                        "POST", "https://accounts.woozooo.com/accounts.php",
                        data={"task": "uselogin", "username": username, "password": password, "ref": "up.woozooo.com"},
                        headers={"Referer": login_url})))
                    redirect = result.get("msgs", "")
                    if not redirect.startswith(("http://", "https://", "/")):
                        raise LanzouError("蓝奏云登录需要额外验证，请使用 Cookie 登录")
                    response = self._request("GET", urljoin(login_url, redirect))
                    for _ in range(4):
                        jump = re.search(r"(?:window\.|document\.)?location(?:\.href)?\s*=\s*['\"]([^'\"]+)", text(response))
                        if not jump:
                            break
                        response = self._request("GET", urljoin(str(response.url), html.unescape(jump[1])))
                else:
                    formhash = re.search(r"name=['\"]formhash['\"]\s+value=['\"]([^'\"]+)", markup)
                    if not formhash:
                        raise LanzouError("无法识别蓝奏云登录页面，请使用 Cookie 登录")
                    self._request("POST", self.base + "/account.php", data={
                        "action": "login", "task": "login", "formhash": formhash[1],
                        "username": username, "password": password,
                    })
                self._validate_session()
            except Exception:
                self.client.cookies.clear()
                for c in previous:
                    self.client.cookies.jar.set_cookie(c)
                raise
            self._persist()
            self._relogin_failures = 0
            self._next_relogin = 0.0
            self._health("connected", login_at=datetime.now(timezone.utc).isoformat())
            return {"connected": True}

    def _validate_session(self):
        result = self._json(self._request("POST", self.base + "/doupload.php",
                                          data={"task": "47", "folder_id": "-1"}))
        self._check(result)
        # Confirm existing bucket folders belong to this login before committing
        # replacement credentials. Folder IDs are global and survive renewals.
        folders = {-1: result.get("text", []) or []}
        for bucket in self.db.all("SELECT folder_id,parent_id FROM buckets UNION SELECT folder_id,parent_id FROM bucket_folders"):
            parent = bucket["parent_id"]
            if parent not in folders:
                listing = self._check(self._json(self._request("POST", self.base + "/doupload.php",
                    data={"task": "47", "folder_id": str(parent)})))
                folders[parent] = listing.get("text", []) or []
            visible = {str(f.get("fol_id", f.get("folder_id", f.get("id"))))
                       for f in folders[parent] if isinstance(f, dict)}
            if bucket["folder_id"] not in visible:
                raise LanzouError("新会话无法访问已有桶目录，请使用原蓝奏云账号，并确认目录未被移动或删除")

    def import_cookie(self, cookie, user_agent=""):
        with self.lock:
            previous = list(self.client.cookies.jar)
            previous_agent = self.client.headers["User-Agent"]
            self.client.cookies.clear()
            try:
                if user_agent:
                    if any(ord(c) < 32 or ord(c) > 126 for c in user_agent):
                        raise LanzouError("User-Agent 必须为有效的 ASCII 请求头")
                    self.client.headers["User-Agent"] = user_agent
                for pair in cookie.split(";"):
                    if "=" not in pair:
                        continue
                    name, value = pair.strip().split("=", 1)
                    self.client.cookies.set(name, value, domain=".woozooo.com")
                self._validate_session()
            except Exception:
                self.client.headers["User-Agent"] = previous_agent
                self.client.cookies.clear()
                for c in previous:
                    self.client.cookies.jar.set_cookie(c)
                raise
            self._persist()
            self.public.headers["User-Agent"] = self.client.headers["User-Agent"]
            self._relogin_failures = 0
            self._next_relogin = 0.0
            self._health("connected")
            return {"connected": True}

    def status(self):
        with self.lock:
            self._rpc(47, folder_id=-1)
            return {"connected": True}

    def folders(self, folder_id=-1):
        return self._rpc(47, folder_id=folder_id).get("text", []) or []

    def create_folder(self, name, parent_id=-1):
        result = self._rpc(2, parent_id=parent_id, folder_name=name, folder_description="Lanzou S3/OBS gateway bucket")
        folder_id = result.get("text")
        if isinstance(folder_id, dict):
            folder_id = folder_id.get("folder_id") or folder_id.get("id")
        if not str(folder_id).isdigit():
            # Some web versions only return a message after creating the folder.
            matches = [f for f in self.folders(parent_id) if f.get("name") == name]
            if len(matches) != 1:
                raise LanzouError("蓝奏云建目录成功但无法确认目录 ID，请在网盘检查目录")
            folder_id = matches[0].get("fol_id") or matches[0].get("folder_id")
        return str(folder_id)

    def delete_folder(self, folder_id):
        self._rpc(3, folder_id=folder_id)

    def list_files(self, folder_id=-1):
        files, seen_pages, seen_files = [], set(), set()
        for page in range(1, 10001):
            result = self._rpc(5, folder_id=folder_id, pg=page)
            items = result.get("text")
            if not isinstance(items, list):
                raise LanzouError("蓝奏云文件列表格式异常，未返回不完整列表")
            if not items:
                return files
            signature = json.dumps(items, sort_keys=True, ensure_ascii=False)
            if signature in seen_pages:
                raise LanzouError("蓝奏云文件列表重复分页，未返回不完整列表")
            seen_pages.add(signature)
            for item in items:
                if not isinstance(item, dict):
                    raise LanzouError("蓝奏云文件列表条目异常，未返回不完整列表")
                file_id = next((item.get(name) for name in ("id", "file_id", "fid", "f_id")
                                if item.get(name) not in (None, "")), None)
                if (not isinstance(file_id, (str, int)) or isinstance(file_id, bool)
                        or not str(file_id).strip() or str(file_id) in seen_files):
                    raise LanzouError("蓝奏云文件列表 ID 缺失或分页重叠，未返回不完整列表")
                seen_files.add(str(file_id))
            files.extend(items)
        raise LanzouError("蓝奏云文件列表超过分页安全上限，未返回不完整列表")

    def upload_parameters(self):
        """Export broad account authority only for an explicitly paired trusted SDK."""
        with self.lock:
            self._rpc(47, folder_id=-1)
            request = self.client.build_request("POST", self.base + "/html5up.php")
            return {"url": str(request.url), "file_field": "upload_file",
                    "headers": {"User-Agent": self.client.headers["User-Agent"],
                                "Referer": self.base + "/mydisk.php",
                                "Cookie": request.headers.get("cookie", "")}}

    def upload(self, path: Path, key: str, folder_id=-1):
        with self.lock:
            # Validate/refresh the session before a non-idempotent upload.
            self._rpc(47, folder_id=folder_id)
            suffix = Path(key).suffix.lower().lstrip(".")
            suffix = suffix if suffix in SAFE_EXTENSIONS else "zip"
            name = f"s3_{uuid.uuid4().hex}.{suffix}"
            with path.open("rb") as f:
                response = self._request("POST", self.base + "/html5up.php",
                    data=upload_fields(name, path.stat().st_size, folder_id),
                    files={"upload_file": (name, f, "application/octet-stream")},
                    headers={"Referer": self.base + "/mydisk.php"})
            result = self._check(self._json(response))
            items = result.get("text", [])
            if isinstance(items, list) and items:
                file_id = items[0].get("id") or items[0].get("file_id")
            else:
                file_id = result.get("id")
            if not file_id:
                raise LanzouError("蓝奏云上传响应缺少文件 ID")
            self._persist()
            return str(file_id), name

    def delete(self, file_id):
        self._rpc(6, file_id=file_id)

    def share(self, file_id):
        info = self._rpc(22, file_id=file_id).get("info", {})
        url = info.get("new_url") or (str(info.get("is_newd", "")).rstrip("/") + "/" + str(info.get("f_id", "")))
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return trusted_url(url), info.get("pwd", "") if str(info.get("onof")) == "1" else ""

    def direct(self, file_id):
        with self.lock:
            share, password = self.share(file_id)
            response = self._request("GET", share, public=True)
            page = text(response)
            source = str(response.url)
            if not password:
                frame = re.search(r"<iframe[^>]+src\s*=\s*['\"]([^'\"]+)", page, re.I)
                if frame:
                    source = urljoin(source, html.unescape(frame[1]))
                    page = text(self._request("GET", source, public=True))
            page = re.sub(r"^\s*//.*$", "", page, flags=re.M)
            variables = {k: v for k, v in re.findall(r"(?:var\s+)?([a-zA-Z_$][\w$]*)\s*=\s*['\"]([^'\"]*)['\"]\s*;", page) if v}
            def value(name, default=""):
                values = re.findall(r"['\"]?" + re.escape(name) + r"['\"]?\s*:\s*(?:['\"]([^'\"]*)['\"]|([a-zA-Z_$][\w$]*))", page)
                for literal, variable in reversed(values):
                    candidate = literal or variables.get(variable, "")
                    if candidate:
                        return candidate
                return variables.get(name, default)
            api = re.search(r"(?:https?://[^/'\"\s]+)?/?ajax(?:m|file)\.php\?file=\d+", page)
            sign = value("sign") or variables.get("wp_sign", "") or value("wp_sign")
            if not api or not sign:
                raise LanzouError("分享页参数解析失败，蓝奏云页面可能已更新或需要验证")
            data = {"action": "downprocess", "sign": sign, "kd": "1", "ves": "1"}
            if password:
                data["p"] = password
            else:
                data.update(signs=value("signs", variables.get("ajaxdata", "")),
                            websignkey=value("websignkey", variables.get("ajaxdata", "")),
                            websign=value("websign", variables.get("aihidcms", "")))
            result = self._check(self._json(self._request("POST", urljoin(source, api[0]),
                public=True, data=data, headers={"Referer": source})))
            domain, token = result.get("dom"), result.get("url")
            if not domain or not token or str(token) == "0":
                raise LanzouError("蓝奏云未返回下载地址")
            url = trusted_url(str(domain).rstrip("/") + "/file/" + str(token).lstrip("/"))
            # Probe a single byte, resolving CDN redirects/challenges without buffering the file.
            for _ in range(6):
                with self.public.stream("GET", url, headers={"Range": "bytes=0-0", "Referer": share}) as r:
                    if r.is_redirect:
                        url = trusted_url(urljoin(url, r.headers["location"]))
                        continue
                    if r.status_code >= 400:
                        raise LanzouError("蓝奏云下载地址暂不可用")
                    if "text/html" in r.headers.get("content-type", ""):
                        body = bytearray()
                        for chunk in r.iter_bytes():
                            body.extend(chunk)
                            if len(body) > 262144:
                                break
                        cookie = challenge_cookie(body.decode(errors="replace"))
                        if cookie:
                            self.public.cookies.set("acw_sc__v2", cookie, domain=urlsplit(url).hostname)
                            continue
                        raise LanzouError("下载地址需要浏览器验证")
                    return {"url": url, "share_url": share, "password": password}
            raise LanzouError("下载地址验证失败，请稍后重试")
