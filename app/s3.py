import base64
import hashlib
import hmac
import json
import re
import time
import zlib
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import quote
from xml.etree.ElementTree import Element, SubElement, tostring

from defusedxml.ElementTree import fromstring
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from .auth import authenticate
from .downloads import describe, part_link
from .errors import GatewayError
from .storage import validate_key

NS = "http://s3.amazonaws.com/doc/2006-03-01/"


def xml(tag, fields=None, status=200, headers=None):
    root = Element(tag, xmlns=NS)
    for name, value in (fields or {}).items():
        child(root, name, value)
    return xml_response(root, status, headers)


def child(root, name, value):
    node = SubElement(root, name)
    node.text = str(value).lower() if isinstance(value, bool) else str(value)
    return node


def xml_response(root, status=200, headers=None):
    return Response(tostring(root, encoding="utf-8", xml_declaration=True), status,
                    headers=headers, media_type="application/xml")


def xml_error(exc, request_id):
    # S3 error roots have no namespace; botocore distinguishes them by tag.
    root = Element("Error")
    for name, value in {"Code": exc.code, "Message": exc.message, "RequestId": request_id}.items():
        child(root, name, value)
    return xml_response(root, exc.status, {"x-amz-request-id": request_id, **exc.headers})


async def spool(request, path, limit, payload):
    size, md5, sha, crc = 0, hashlib.md5(), hashlib.sha256(), 0
    with path.open("wb") as stream:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise GatewayError("EntityTooLarge", "Request exceeds the configured upload limit.", 413)
            stream.write(chunk)
            md5.update(chunk)
            sha.update(chunk)
            crc = zlib.crc32(chunk, crc)
    if payload != "UNSIGNED-PAYLOAD" and not hmac.compare_digest(sha.hexdigest(), payload.lower()):
        raise GatewayError("XAmzContentSHA256Mismatch", "Payload SHA256 does not match.")
    content_md5 = request.headers.get("content-md5")
    if content_md5 and not hmac.compare_digest(base64.b64encode(md5.digest()).decode(), content_md5):
        raise GatewayError("BadDigest", "Content-MD5 does not match the request body.")
    for header, actual in [("x-amz-checksum-sha256", sha.digest()), ("x-amz-checksum-sha1", None)]:
        if header in request.headers:
            if actual is None:
                with path.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha1").digest()
            if not hmac.compare_digest(base64.b64encode(actual).decode(), request.headers[header]):
                raise GatewayError("BadDigest", "Object checksum does not match.")
    expected_crc = request.headers.get("x-amz-checksum-crc32")
    if expected_crc and not hmac.compare_digest(base64.b64encode(crc.to_bytes(4, "big")).decode(), expected_crc):
        raise GatewayError("BadDigest", "CRC32 does not match the request body.")
    if any(h in request.headers for h in ("x-amz-checksum-crc32c", "x-amz-checksum-crc64nvme")):
        raise GatewayError("NotImplemented", "Use SHA256 or disable optional client checksum calculation.", 501)
    return md5.hexdigest()


def metadata(request):
    return {k.split("-meta-", 1)[1]: v for k, v in request.headers.items()
            if k.startswith(("x-amz-meta-", "x-obs-meta-"))}


def integer(value, default, low, high):
    try:
        result = int(value if value is not None else default)
    except ValueError:
        raise GatewayError("InvalidArgument", "Invalid numeric parameter.")
    if not low <= result <= high:
        raise GatewayError("InvalidArgument", "Numeric parameter is out of range.")
    return result


def list_objects(storage, query):
    prefix, delimiter = query.get("prefix", ""), query.get("delimiter", "")
    v2 = query.get("list-type") == "2"
    if "list-type" in query and not v2:
        raise GatewayError("InvalidArgument", "Only ListObjectsV2 list-type=2 is supported.")
    encoding = query.get("encoding-type", "")
    if encoding not in ("", "url"):
        raise GatewayError("InvalidArgument", "Unsupported encoding type.")
    encode = (lambda s: quote(s, safe="/")) if encoding else (lambda s: s)
    marker = query.get("start-after", "") if v2 else query.get("marker", "")
    token = query.get("continuation-token")
    if token:
        try:
            decoded = json.loads(base64.urlsafe_b64decode(token.encode()).decode())
            if (decoded["prefix"] != prefix or decoded["delimiter"] != delimiter
                    or decoded.get("bucket", storage.bucket) != storage.bucket or not isinstance(decoded["marker"], str)):
                raise ValueError
            marker = decoded["marker"]
        except Exception:
            raise GatewayError("InvalidArgument", "Invalid continuation token.")
    maximum = integer(query.get("max-keys"), 1000, 0, 1000)
    entries, seen = [], set()
    with storage.db.connect() as db:
        rows = db.execute("SELECT * FROM objects WHERE bucket=? AND status!='missing' AND substr(key,1,?)=? AND key>? ORDER BY key", (storage.bucket, len(prefix), prefix, marker))
        for row in rows:
            rest = row["key"][len(prefix):]
            if delimiter and delimiter in rest:
                common = prefix + rest.split(delimiter, 1)[0] + delimiter
                if common <= marker or common in seen:
                    continue
                seen.add(common)
                entries.append((common, None))
            else:
                entries.append((row["key"], dict(row)))
            if len(entries) > maximum:
                break
    truncated = len(entries) > maximum and maximum > 0
    entries = entries[:maximum]
    root = Element("ListBucketResult", xmlns=NS)
    for k, v in {"Name": storage.bucket, "Prefix": encode(prefix), "MaxKeys": maximum,
                 "IsTruncated": truncated}.items():
        child(root, k, v)
    if delimiter:
        child(root, "Delimiter", encode(delimiter))
    if encoding:
        child(root, "EncodingType", encoding)
    if v2:
        child(root, "KeyCount", len(entries))
        if token:
            child(root, "ContinuationToken", token)
        if "start-after" in query:
            child(root, "StartAfter", encode(query["start-after"]))
        if truncated:
            next_token = base64.urlsafe_b64encode(json.dumps(dict(bucket=storage.bucket, marker=entries[-1][0], prefix=prefix, delimiter=delimiter)).encode()).decode()
            child(root, "NextContinuationToken", next_token)
    else:
        child(root, "Marker", encode(marker))
        if truncated:
            child(root, "NextMarker", encode(entries[-1][0]))
    for name, row in entries:
        if row is None:
            child(SubElement(root, "CommonPrefixes"), "Prefix", encode(name))
        else:
            node = SubElement(root, "Contents")
            for k, v in {"Key": encode(name), "LastModified": row["modified"],
                         "ETag": '"' + row["etag"] + '"', "Size": row["size"],
                         "StorageClass": "STANDARD"}.items():
                child(node, k, v)
    return xml_response(root)


def object_headers(row, obs=False):
    modified = datetime.fromisoformat(row["modified"].replace("Z", "+00:00"))
    headers = {"ETag": '"' + row["etag"] + '"', "Last-Modified": format_datetime(modified, usegmt=True),
               "Content-Length": str(row["size"]), "Content-Type": row["content_type"], "Accept-Ranges": "bytes",
               "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["key"].rsplit("/", 1)[-1] or "download", safe=""),
               "Content-Security-Policy": "sandbox; default-src 'none'"}
    prefix = "x-obs-meta-" if obs else "x-amz-meta-"
    headers.update({prefix + k: v for k, v in json.loads(row["metadata"]).items()})
    return headers


def byte_range(value, size):
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
    if not match or size == 0 or not any(match.groups()):
        raise GatewayError("InvalidRange", "The requested range is invalid.", 416)
    a, b = match.groups()
    if not a:
        if int(b) == 0:
            raise GatewayError("InvalidRange", "The requested range is invalid.", 416)
        return max(0, size - int(b)), size - 1
    start, end = int(a), min(int(b), size - 1) if b else size - 1
    if start >= size or start > end:
        raise GatewayError("InvalidRange", "The requested range is invalid.", 416)
    return start, end


def download(storage, row, request):
    headers = object_headers(row, request.headers.get("authorization", "").startswith("OBS "))
    tag = headers["ETag"]
    if request.headers.get("if-match") not in (None, "*", tag):
        raise GatewayError("PreconditionFailed", "If-Match precondition failed.", 412)
    if request.headers.get("if-none-match") in ("*", tag):
        return Response(status_code=304, headers={"ETag": tag})
    for header in ("if-modified-since", "if-unmodified-since"):
        if header in request.headers:
            try:
                when = parsedate_to_datetime(request.headers[header])
                modified = datetime.fromisoformat(row["modified"].replace("Z", "+00:00")).replace(microsecond=0)
                if header == "if-modified-since" and modified <= when and "if-none-match" not in request.headers:
                    return Response(status_code=304, headers={"ETag": tag})
                if header == "if-unmodified-since" and modified > when and "if-match" not in request.headers:
                    raise GatewayError("PreconditionFailed", "Object was modified.", 412)
            except (ValueError, TypeError):
                pass
    status, start, end = 200, 0, row["size"] - 1
    if "range" in request.headers and request.method != "HEAD":
        try:
            start, end = byte_range(request.headers["range"], row["size"])
        except GatewayError as exc:
            exc.headers["Content-Range"] = f"bytes */{row['size']}"
            raise
        status = 206
        headers.update({"Content-Range": f"bytes {start}-{end}/{row['size']}", "Content-Length": str(end - start + 1)})
    if request.method == "HEAD" or row["size"] == 0:
        return Response(status_code=status, headers=headers)
    parts = storage.segments(row)
    if len(parts) > 1:
        raise GatewayError("SplitObjectRequiresMerge",
                           "This object is split. Request the signed ?direct endpoint for a manifest and download/merge its parts on the client.",
                           409, {"x-lanzou-parts": str(len(parts))})
    direct = part_link(storage, row, 1)
    return RedirectResponse(direct["url"], status_code=307, headers={
        "ETag": headers["ETag"], "Last-Modified": headers["Last-Modified"], "x-lanzou-download-mode": "direct"})


async def handle(request: Request):
    storage = request.app.state.storage
    creds = storage.db.get("credentials", secret=True)
    payload = authenticate(request, creds["access_key"], creds["secret_key"])
    path = request.scope["path"].lstrip("/")
    bucket, sep, key = path.partition("/")
    query = dict(request.query_params)
    if not bucket and request.method == "GET":
        root = Element("ListAllMyBucketsResult", xmlns=NS)
        child(SubElement(root, "Owner"), "ID", "lanzou-s3")
        buckets = SubElement(root, "Buckets")
        for row in storage.db.all("SELECT * FROM buckets ORDER BY name"):
            node = SubElement(buckets, "Bucket")
            child(node, "Name", row["name"])
            child(node, "CreationDate", row["created"])
        return xml_response(root)
    storage = storage.scope(bucket)
    unsupported = {"acl", "policy", "versioning", "versions", "versionId", "tagging", "cors", "lifecycle", "website", "restore", "notification", "ownershipControls", "publicAccessBlock", "encryption", "object-lock", "retention", "legal-hold"}
    if unsupported.intersection(query) or "x-amz-copy-source" in request.headers or "x-obs-copy-source" in request.headers:
        raise GatewayError("NotImplemented", "This S3/OBS operation is not implemented.", 501)
    if not key and request.method == "PUT":
        with storage.temporary() as path:
            await spool(request, path, 65536, payload)
            if path.stat().st_size:
                body = parse_xml(path.read_bytes())
                region = body.findtext("{*}LocationConstraint")
                if region not in (None, "", "us-east-1"):
                    raise GatewayError("InvalidLocationConstraint", "Use region us-east-1.")
        await run_in_threadpool(storage.create_bucket, bucket)
        return Response(headers={"Location": "/" + bucket})
    storage.bucket_info()
    if not key:
        if request.method == "DELETE":
            await run_in_threadpool(storage.delete_bucket)
            return Response(status_code=204)
        if request.method == "HEAD":
            return Response(status_code=200, headers={"x-amz-bucket-region": "us-east-1"})
        if request.method == "GET" and "location" in query:
            return xml("LocationConstraint")
        if request.method == "GET" and "uploads" in query:
            root = Element("ListMultipartUploadsResult", xmlns=NS)
            child(root, "Bucket", bucket)
            child(root, "IsTruncated", False)
            for row in storage.db.all("SELECT * FROM uploads WHERE bucket=? AND created>? ORDER BY key,id",
                                      (bucket, time.time() - storage.settings.multipart_hours * 3600,)):
                if row["key"].startswith(query.get("prefix", "")):
                    node = SubElement(root, "Upload")
                    child(node, "Key", row["key"])
                    child(node, "UploadId", row["id"])
                    child(node, "Initiated", datetime.fromtimestamp(row["created"], timezone.utc).isoformat().replace("+00:00", "Z"))
            return xml_response(root)
        if request.method == "GET":
            return await run_in_threadpool(list_objects, storage, query)
        if request.method == "POST" and "delete" in query:
            with storage.temporary() as path:
                await spool(request, path, 1024 * 1024, payload)
                root = parse_xml(path.read_bytes())
            keys = [n.text or "" for n in root.findall("./{*}Object/{*}Key")]
            if len(keys) > 1000:
                raise GatewayError("MalformedXML", "At most 1000 objects may be deleted.")
            result = Element("DeleteResult", xmlns=NS)
            quiet = (root.findtext("{*}Quiet") or "").lower() == "true"
            for name in keys:
                try:
                    await run_in_threadpool(storage.delete, name)
                    if not quiet:
                        child(SubElement(result, "Deleted"), "Key", name)
                except GatewayError as exc:
                    node = SubElement(result, "Error")
                    for k, v in dict(Key=name, Code=exc.code, Message=exc.message).items():
                        child(node, k, v)
            return xml_response(result)
        raise GatewayError("NotImplemented", "Manage the bucket through the administration page.", 501)
    if request.method == "POST" and "uploads" in query:
        with storage.temporary() as path:
            await spool(request, path, 65536, payload)
            if path.stat().st_size:
                raise GatewayError("InvalidRequest", "Multipart initiation must have an empty body.")
        upload_id = await run_in_threadpool(storage.create_upload, key, request.headers.get("content-type", "application/octet-stream"), metadata(request))
        return xml("InitiateMultipartUploadResult", dict(Bucket=bucket, Key=key, UploadId=upload_id))
    upload_id = query.get("uploadId")
    if upload_id:
        storage.upload(upload_id, key)
        if request.method == "PUT" and "partNumber" in query:
            number = integer(query["partNumber"], 1, 1, 10000)
            with storage.temporary() as path:
                etag = await spool(request, path, storage.limit, payload)
                await run_in_threadpool(storage.part, upload_id, key, number, path, etag)
            return Response(headers={"ETag": '"' + etag + '"'})
        if request.method == "POST":
            with storage.temporary() as path:
                await spool(request, path, 2 * 1024 * 1024, payload)
                body = parse_xml(path.read_bytes())
            requested = [(integer(p.findtext("{*}PartNumber"), 0, 1, 10000), p.findtext("{*}ETag") or "")
                         for p in body.findall("{*}Part")]
            row = await run_in_threadpool(storage.complete, upload_id, key, requested)
            return xml("CompleteMultipartUploadResult", dict(Location=str(request.url).split("?")[0], Bucket=bucket, Key=key, ETag='"' + row["etag"] + '"'))
        if request.method == "DELETE":
            await run_in_threadpool(storage.abort, upload_id, key)
            return Response(status_code=204)
        if request.method == "GET":
            marker = integer(query.get("part-number-marker"), 0, 0, 10000)
            maximum = integer(query.get("max-parts"), 1000, 0, 1000)
            rows = storage.db.all("SELECT * FROM parts WHERE upload_id=? AND number>? ORDER BY number LIMIT ?", (upload_id, marker, maximum + 1))
            result = Element("ListPartsResult", xmlns=NS)
            for k, v in dict(Bucket=bucket, Key=key, UploadId=upload_id, PartNumberMarker=marker, MaxParts=maximum, IsTruncated=len(rows) > maximum).items():
                child(result, k, v)
            if len(rows) > maximum and maximum:
                child(result, "NextPartNumberMarker", rows[maximum - 1]["number"])
            for row in rows[:maximum]:
                node = SubElement(result, "Part")
                for k, v in dict(PartNumber=row["number"], ETag='"' + row["etag"] + '"', Size=row["size"]).items():
                    child(node, k, v)
            return xml_response(result)
        raise GatewayError("NotImplemented", "Unsupported multipart operation.", 501)
    if request.method == "PUT":
        validate_key(key)
        with storage.temporary() as path:
            etag = await spool(request, path, storage.limit, payload)
            row = await run_in_threadpool(storage.put, key, path, request.headers.get("content-type", "application/octet-stream"), metadata(request), etag)
        return Response(headers={"ETag": '"' + row["etag"] + '"'})
    if request.method == "DELETE":
        await run_in_threadpool(storage.delete, key)
        return Response(status_code=204)
    if request.method in ("GET", "HEAD"):
        row = storage.get(key)
        if "direct" in query and request.method == "GET":
            endpoint = storage.settings.public_url or str(request.base_url).rstrip("/")
            return JSONResponse(await run_in_threadpool(describe, storage, row, endpoint))
        return await run_in_threadpool(download, storage, row, request)
    raise GatewayError("NotImplemented", "Unsupported operation.", 501)


def parse_xml(body):
    try:
        return fromstring(body)
    except Exception as exc:
        raise GatewayError("MalformedXML", "The request contains invalid XML.") from exc
