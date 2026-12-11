import base64
import hashlib
import hmac
import re
import secrets
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, quote

from .errors import GatewayError

SUBRESOURCES = set("acl location logging torrent lifecycle versioning versions versionId uploads uploadId partNumber delete website notification policy cors tagging restore response-content-type response-content-language response-expires response-cache-control response-content-disposition response-content-encoding storageClass storagePolicy storageinfo quota append position rename name modify metadata".lower().split())


def password_hash(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return base64.b64encode(salt + digest).decode()


def password_matches(password, encoded):
    raw = base64.b64decode(encoded)
    digest = hashlib.scrypt(password.encode(), salt=raw[:16], n=16384, r=8, p=1)
    return hmac.compare_digest(digest, raw[16:])


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _fail(code="SignatureDoesNotMatch", message="The request signature is invalid.", status=403):
    raise GatewayError(code, message, status)


def _check_time(stamp, expires=None):
    try:
        parsed = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        _fail("AccessDenied", "Invalid request date.")
    age = time.time() - parsed.timestamp()
    if expires is None:
        if abs(age) > 900:
            _fail("RequestTimeTooSkewed", "Request time differs by more than 15 minutes.")
    elif age < -900 or age > expires or not 1 <= expires <= 604800:
        _fail("AccessDenied", "The presigned request has expired or has an invalid expiry.")


def authenticate(request, access_key, secret):
    """Verify AWS SigV4, AWS SigV2, and Huawei OBS signatures."""
    authorization = request.headers.get("authorization", "")
    pairs = parse_qsl(request.scope["query_string"].decode("ascii"), keep_blank_values=True)
    query = dict(pairs)
    if len(query) != len(pairs):
        _fail("InvalidArgument", "Duplicate query parameters are not supported.", 400)
    if authorization.startswith("AWS4-HMAC-SHA256 ") or "X-Amz-Algorithm" in query:
        return _v4(request, authorization, pairs, query, access_key, secret)
    if authorization.startswith(("AWS ", "OBS ")) or "Signature" in query:
        return _v2(request, authorization, pairs, query, access_key, secret)
    _fail("AccessDenied", "A valid S3/OBS signature is required.")


def _v4(request, authorization, pairs, query, access_key, secret):
    presigned = "X-Amz-Algorithm" in query
    if presigned:
        if query["X-Amz-Algorithm"] != "AWS4-HMAC-SHA256":
            _fail()
        credential = query.get("X-Amz-Credential", "")
        signed = query.get("X-Amz-SignedHeaders", "")
        signature = query.get("X-Amz-Signature", "")
        stamp = query.get("X-Amz-Date", "")
        try:
            expires = int(query.get("X-Amz-Expires", "0"))
        except ValueError:
            _fail()
        _check_time(stamp, expires)
    else:
        fields = dict(re.findall(r"(Credential|SignedHeaders|Signature)=([^, ]+)", authorization))
        credential, signed, signature = (fields.get(k, "") for k in ("Credential", "SignedHeaders", "Signature"))
        stamp = request.headers.get("x-amz-date", "")
        _check_time(stamp)
    parts = credential.split("/")
    if len(parts) != 5 or parts[0] != access_key:
        _fail("InvalidAccessKeyId", "Unknown access key.")
    if parts[1] != stamp[:8] or parts[3:] != ["s3", "aws4_request"]:
        _fail()
    names = signed.split(";")
    if "host" not in names or names != sorted(set(names)) or any(n != n.lower() for n in names):
        _fail()
    if not presigned and "x-amz-date" not in names:
        _fail()
    try:
        canonical_headers = "".join(name + ":" + " ".join(request.headers[name].split()) + "\n" for name in names)
    except KeyError:
        _fail()
    payload = request.headers.get("x-amz-content-sha256", "UNSIGNED-PAYLOAD" if presigned else hashlib.sha256(b"").hexdigest())
    if payload.startswith("STREAMING-") or "aws-chunked" in request.headers.get("content-encoding", ""):
        _fail("NotImplemented", "AWS chunked signing is unsupported. Disable request checksum streaming in your client.", 501)
    if payload != "UNSIGNED-PAYLOAD" and not re.fullmatch(r"[a-fA-F0-9]{64}", payload):
        _fail("InvalidArgument", "Invalid payload hash.", 400)
    canonical_query = "&".join(k + "=" + v for k, v in sorted(
        (quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in pairs if k != "X-Amz-Signature"))
    # ASGI path is decoded once; S3 keys must not be normalized or double encoded.
    path = quote(request.scope["path"], safe="/-_.~")
    canonical = "\n".join([request.method, path, canonical_query, canonical_headers, signed, payload])
    scope = "/".join(parts[1:])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + secret).encode()
    for value in parts[1:]:
        key = hmac.new(key, value.encode(), hashlib.sha256).digest()
    expected = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        _fail()
    return payload


def _v2(request, authorization, pairs, query, access_key, secret):
    presigned = "Signature" in query
    if presigned:
        prefix = "x-obs-" if "AccessKeyId" in query else "x-amz-"
        given_key = query.get("AccessKeyId", query.get("AWSAccessKeyId", ""))
        signature = query["Signature"]
        date = query.get("Expires", "")
        try:
            ttl = int(date) - time.time()
        except ValueError:
            _fail()
        if ttl < 0 or ttl > 604800:
            _fail("AccessDenied", "The presigned request has expired or exceeds seven days.")
    else:
        scheme, _, credentials = authorization.partition(" ")
        given_key, _, signature = credentials.partition(":")
        prefix = "x-obs-" if scheme == "OBS" else "x-amz-"
        stamp = request.headers.get(prefix + "date", request.headers.get("date", ""))
        try:
            when = parsedate_to_datetime(stamp).timestamp()
        except (ValueError, TypeError):
            try:
                when = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                _fail()
        if abs(time.time() - when) > 900:
            _fail("RequestTimeTooSkewed", "Request time differs by more than 15 minutes.")
        date = "" if prefix + "date" in request.headers else stamp
    if given_key != access_key:
        _fail("InvalidAccessKeyId", "Unknown access key.")
    headers = "".join(k + ":" + " ".join(v.split()) + "\n"
                       for k, v in sorted(request.headers.items()) if k.startswith(prefix))
    resource = quote(request.scope["path"], safe="/-_.~")
    subresources = [(k, v) for k, v in pairs if k.lower() in SUBRESOURCES or k.lower().startswith(prefix)]
    if subresources:
        resource += "?" + "&".join(quote(k, safe="/-_.~") + ("=" + v if v else "") for k, v in sorted(subresources))
    canonical = "\n".join([request.method, request.headers.get("content-md5", ""),
                            request.headers.get("content-type", ""), date, headers + resource])
    expected = base64.b64encode(hmac.new(secret.encode(), canonical.encode(), hashlib.sha1).digest()).decode()
    if not hmac.compare_digest(expected, signature):
        _fail()
    return request.headers.get("x-amz-content-sha256", "UNSIGNED-PAYLOAD")
