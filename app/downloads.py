"""Download metadata only. File bytes travel from Lanzou to the client."""
import json
import time
from urllib.parse import quote

from .errors import GatewayError
from .lanzou import trusted_url


FORMAT = "lanzou-s3-manifest-v1"


def part_link(storage, row, number):
    parts = storage.segments(row)
    if not 1 <= number <= len(parts):
        raise GatewayError("InvalidArgument", "分卷编号不存在", 404)
    part = parts[number - 1]
    direct = storage.backend.direct(part["file_id"])
    return {**direct, "url": trusted_url(direct["url"]), "number": number, "size": part["size"],
            "md5": part["md5"], "headers": {"Referer": direct["share_url"],
            "User-Agent": storage.backend.public.headers.get("User-Agent", "")}}


def manifest(storage, row, url):
    parts, offset = [], 0
    for segment in storage.segments(row):
        parts.append({"number": segment["number"], "size": segment["size"], "offset": offset,
                      "md5": segment["md5"], "resolve_url": url + "?part=" + str(segment["number"])})
        offset += segment["size"]
    if offset != row["size"] or [p["number"] for p in parts] != list(range(1, len(parts) + 1)):
        raise GatewayError("InvalidObjectState", "文件分卷索引不完整，请检查数据备份", 503)
    return {"format": FORMAT, "bucket": row["bucket"], "key": row["key"], "size": row["size"],
            "etag": row["etag"], "modified": row["modified"], "part_count": len(parts), "parts": parts}


def describe(storage, row, endpoint, expires=3600):
    expires = min(max(expires, 60), 604800)
    token = storage.db.cipher.encrypt(json.dumps({"bucket": row["bucket"], "key": row["key"],
        "modified": row["modified"], "etag": row["etag"], "expires": time.time() + expires}).encode()).decode()
    url = endpoint.rstrip("/") + "/d/" + quote(token, safe="")
    result = manifest(storage, row, url)
    result.update(download_url=url, gateway_url=url, manifest_url=url + "?manifest=1", gateway_expires_in=expires,
                  split=result["part_count"] > 1, url="", share_url="", password="")
    if not result["split"]:
        result.update(part_link(storage, row, 1))
    result["note"] = ("分卷文件请使用下载清单，由客户端直连蓝奏云下载并合并；网关不转发文件流。" if result["split"] else
                      "优先使用蓝奏云原始直链；下载地址只解析并跳转，网关不转发文件流。原始直链可能过期或受 IP 限制。")
    return result
