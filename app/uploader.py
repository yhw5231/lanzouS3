"""Native Python SDK: gateway metadata, direct Lanzou file transfer."""
import argparse
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .lanzou import challenge_cookie


class DirectUploadError(RuntimeError):
    def __init__(self, code, message, upload_id="", state_file=""):
        self.code, self.upload_id, self.state_file = code, upload_id, str(state_file)
        super().__init__(message)


class FileSlice:
    """Seekable, length-bounded view used by httpx multipart without copying a part."""
    def __init__(self, stream, offset, length):
        self.stream, self.offset, self.length, self.position = stream, offset, length, 0
        self.digest = hashlib.md5()
        self.seek(0)

    def seek(self, offset, whence=0):
        target = offset if whence == 0 else self.position + offset if whence == 1 else self.length + offset
        if not 0 <= target <= self.length:
            raise ValueError("Seek outside upload part")
        self.position = target
        if target == 0:
            self.digest = hashlib.md5()
        self.stream.seek(self.offset + target)
        return target

    def tell(self):
        return self.position

    def read(self, length=-1):
        remaining = self.length - self.position
        data = self.stream.read(remaining if length < 0 else min(remaining, length))
        self.position += len(data)
        self.digest.update(data)
        return data


def fingerprint(path, chunk_size):
    parts, full = [], hashlib.md5()
    with path.open("rb") as source:
        while True:
            part, size = hashlib.md5(), 0
            while size < chunk_size:
                data = source.read(min(1024 * 1024, chunk_size - size))
                if not data:
                    break
                size += len(data)
                part.update(data)
                full.update(data)
            if size or not parts:
                parts.append({"size": size, "md5": part.hexdigest()})
            if size < chunk_size:
                break
    return full.hexdigest(), parts


def save_state(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as target:
            json.dump(value, target, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class LanzouSDK:
    """Use a separately paired direct-upload token, never a regular S3 key."""
    def __init__(self, endpoint, token, *, allow_http=False, gateway_transport=None, upload_transport=None):
        parsed = urlsplit(endpoint)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
            raise ValueError("endpoint 必须是网关根地址")
        if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"} and not allow_http:
            raise ValueError("直传会接收账号 Cookie，请使用 HTTPS；可信专网 HTTP 需显式 allow_http=True")
        self.endpoint, self.token = endpoint.rstrip("/"), token
        # Separate clients ensure gateway Authorization never reaches Lanzou, and
        # account Cookie never reaches the gateway API or another origin by redirect.
        self.gateway = httpx.Client(base_url=self.endpoint, headers={"Authorization": "Bearer " + token},
                                    timeout=180, follow_redirects=False, transport=gateway_transport)
        self.remote = httpx.Client(timeout=httpx.Timeout(600, connect=30), follow_redirects=False,
                                   transport=upload_transport)

    def close(self):
        self.gateway.close()
        self.remote.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _api(self, method, path, **kwargs):
        for attempt in range(3):
            try:
                response = self.gateway.request(method, "/api/direct/" + path, **kwargs)
                if response.status_code in {502, 503, 504} and attempt < 2:
                    time.sleep(attempt + 1)
                    continue
                try:
                    result = response.json()
                except ValueError:
                    raise DirectUploadError("InvalidResponse", "网关返回无法识别的响应") from None
                if response.is_error or response.is_redirect:
                    raise DirectUploadError(result.get("code", "GatewayError"), result.get("message", "网关请求失败"))
                return result
            except httpx.HTTPError:
                if attempt == 2:
                    raise DirectUploadError("GatewayUnavailable", "连接网关失败，可使用相同状态文件恢复") from None
                time.sleep(attempt + 1)

    def status(self, upload_id):
        return self._api("GET", "uploads/" + upload_id)

    def abort(self, upload_id):
        return self._api("DELETE", "uploads/" + upload_id)

    def _transfer(self, path, part, credentials):
        # Account credentials are accepted only for the known HTTPS web endpoint.
        if credentials.get("url") != "https://up.woozooo.com/html5up.php" or credentials.get("file_field") != "upload_file":
            raise DirectUploadError("UntrustedUploadURL", "网关返回了不受支持的直传地址")
        allowed = {"cookie", "user-agent", "referer"}
        headers = {k: v for k, v in credentials["headers"].items() if k.lower() in allowed}
        with path.open("rb") as source:
            view = FileSlice(source, part["byte_offset"], part["size"])
            digest = hashlib.md5()
            while data := view.read(1024 * 1024):
                digest.update(data)
            if digest.hexdigest() != part["md5"]:
                raise DirectUploadError("SourceChanged", "源文件已变化，停止上传；请取消原任务后重建计划")
            # Retry only the explicit WAF challenge, never ambiguous network
            # failures or upload responses which may already have created a file.
            for _ in range(3):
                view.seek(0)
                response = self.remote.post(credentials["url"], headers=headers, data=part["fields"],
                                            files={"upload_file": (part["remote_name"], view, "application/octet-stream")})
                cookie = challenge_cookie(response.text)
                if cookie:
                    existing = headers.get("Cookie", headers.get("cookie", ""))
                    headers = {k: v for k, v in headers.items() if k.lower() != "cookie"}
                    headers["Cookie"] = existing + "; acw_sc__v2=" + cookie
                    continue
                if response.status_code != 200:
                    raise DirectUploadError("RemoteUploadUncertain", "蓝奏云未确认上传结果，保留任务后重试以核验是否已上传")
                try:
                    result = response.json()
                except ValueError:
                    raise DirectUploadError("RemoteUploadUncertain", "蓝奏云响应无法识别，保留任务后重试") from None
                if str(result.get("zt")) not in {"1", "2"}:
                    code = "SessionExpired" if str(result.get("zt")) == "9" else "RemoteUploadRejected"
                    raise DirectUploadError(code, "蓝奏云未接受上传，请检查账号会话；使用相同状态文件重试")
                items = result.get("text")
                file_id = (items[0].get("id") or items[0].get("file_id")) if isinstance(items, list) and items else result.get("id")
                if not file_id:
                    raise DirectUploadError("RemoteUploadUncertain", "蓝奏云响应缺少文件 ID，可恢复任务核验结果")
                if view.position != part["size"] or view.digest.hexdigest() != part["md5"]:
                    raise DirectUploadError("SourceChanged", "发送时读取的文件内容与计划不同，停止提交；请取消原任务")
                return str(file_id)
        raise DirectUploadError("RemoteChallenge", "蓝奏云要求额外验证，请完成网页验证后重试")

    def upload_file(self, filename, bucket, key, *, content_type="application/octet-stream", metadata=None,
                    state_file=None, progress=None, retry_missing=False):
        """Plan, send directly, register, commit. Reuse state_file after a failure.

        progress(completed_bytes, total_bytes) is called after confirmed volumes.
        A state file contains identifiers/checksums only, never Cookie or token.
        """
        path = Path(filename).resolve()
        config = self._api("GET", "config")
        if path.stat().st_size > config["max_size"]:
            raise DirectUploadError("EntityTooLarge", "文件超过网关完整对象上限")
        if config["bucket"] and config["bucket"] != bucket:
            raise DirectUploadError("AccessDenied", "此直传凭证仅允许指定桶")
        identity = hashlib.sha256((self.endpoint + "\n" + config["client_id"] + "\n" + bucket + "\n" + key).encode()).hexdigest()[:16]
        state_path = Path(state_file) if state_file else path.with_name(path.name + "." + identity + ".lanzou-upload.json")
        prior = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None
        # Keep the original plan's chunking across gateway configuration changes.
        chunk_size = prior["chunk_size"] if prior else config["chunk_size"]
        etag, parts = fingerprint(path, chunk_size)
        if len(parts) > config["max_parts"]:
            raise DirectUploadError("TooManyParts", "分卷数量超过上限，请调大每卷大小")
        body = dict(request_id=prior["request_id"] if prior else uuid.uuid4().hex, bucket=bucket, key=key,
                    size=sum(p["size"] for p in parts), etag=etag, content_type=content_type, metadata=metadata or {}, parts=parts)
        state = dict(endpoint=self.endpoint, client_id=config["client_id"], source=str(path),
                     chunk_size=chunk_size, request_id=body["request_id"], body=body)
        if prior and any(prior[k] != state[k] for k in state):
            raise DirectUploadError("StateMismatch", "状态文件属于其他源文件、内容、客户端或参数；请使用原参数恢复或取消旧任务", state_file=state_path)
        uncertain = set(prior.get("uncertain_parts", [])) if prior else set()
        invalid_source = bool(prior and prior.get("invalid_source"))
        def checkpoint():
            save_state(state_path, dict(state, upload_id=upload_id, uncertain_parts=sorted(uncertain),
                                        invalid_source=invalid_source))
        upload_id = prior.get("upload_id", "") if prior else ""
        checkpoint()
        try:
            if invalid_source:
                raise DirectUploadError("SourceChanged", "此前发送时源文件发生变化，此任务禁止恢复提交；请取消原任务后重建计划")
            plan = self.status(upload_id) if upload_id else self._api("POST", "uploads", json=body)
            upload_id = plan["upload_id"]
            checkpoint()
            if plan["state"] == "completed":
                state_path.unlink(missing_ok=True)
                return plan["result"]
            if plan["state"] != "pending":
                raise DirectUploadError("UploadNotActive", "原任务已过期或取消；请更换状态文件以创建新任务")
            if len(plan["parts"]) != len(parts):
                raise DirectUploadError("IncompletePlan", "任务计划不完整，请取消原任务后重新创建")
            credentials, completed = None, 0
            for part in plan["parts"]:
                recovered = False
                if prior or part["file_id"]:
                    try:
                        self._api("POST", f"uploads/{upload_id}/parts/{part['number']}", json={})
                        recovered = True
                    except DirectUploadError as exc:
                        if exc.code != "RemotePartNotFound" or part["file_id"]:
                            raise
                        if part["number"] in uncertain and not retry_missing:
                            raise DirectUploadError("RemoteUploadUncertain", "上次发送结果未确认且远端暂不可见，请稍后恢复；确认未上传后可显式 retry_missing=True") from None
                if not recovered:
                    if credentials is None:
                        credentials = self._api("POST", f"uploads/{upload_id}/credentials")
                    uncertain.add(part["number"])
                    checkpoint()
                    try:
                        file_id = self._transfer(path, part, credentials)
                    except DirectUploadError as exc:
                        if exc.code == "SourceChanged":
                            invalid_source = True
                            checkpoint()
                        if exc.code in {"SessionExpired", "RemoteUploadRejected", "SourceChanged", "RemoteChallenge", "UntrustedUploadURL"}:
                            uncertain.discard(part["number"])
                            checkpoint()
                        raise
                    except httpx.HTTPError:
                        raise DirectUploadError("RemoteUploadUncertain", "直传连接中断，使用同一状态文件重试以核验已上传分卷") from None
                    self._api("POST", f"uploads/{upload_id}/parts/{part['number']}", json={"file_id": file_id})
                uncertain.discard(part["number"])
                checkpoint()
                completed += part["size"]
                if progress:
                    progress(completed, body["size"])
            result = self._api("POST", f"uploads/{upload_id}/complete")
            state_path.unlink(missing_ok=True)
            return result
        except DirectUploadError as exc:
            exc.upload_id, exc.state_file = upload_id, str(state_path)
            raise


def main():
    parser = argparse.ArgumentParser(description="文件直接上传蓝奏云，网关仅协调元数据")
    parser.add_argument("file")
    parser.add_argument("--endpoint", default=os.getenv("LANZOU_ENDPOINT", "http://localhost:8000"))
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--key")
    parser.add_argument("--state-file")
    parser.add_argument("--allow-http", action="store_true")
    parser.add_argument("--retry-missing", action="store_true", help="确认上次未上传成功后，允许重发远端仍不可见的分卷")
    args = parser.parse_args()
    token = os.getenv("LANZOU_DIRECT_TOKEN", "")
    if not token:
        parser.error("请设置环境变量 LANZOU_DIRECT_TOKEN（后台单独配发的直传凭证）")
    try:
        with LanzouSDK(args.endpoint, token, allow_http=args.allow_http) as sdk:
            result = sdk.upload_file(args.file, args.bucket, args.key or Path(args.file).name, state_file=args.state_file,
                                     retry_missing=args.retry_missing,
                                     progress=lambda done, total: print(f"已确认 {done}/{total} 字节"))
        print(json.dumps(result, ensure_ascii=False))
    except DirectUploadError as exc:
        parser.exit(1, f"{exc.code}: {exc}\n任务: {exc.upload_id}\n恢复状态: {exc.state_file}\n")


if __name__ == "__main__":
    main()
