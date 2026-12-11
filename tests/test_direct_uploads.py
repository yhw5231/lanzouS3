import hashlib
import json
import time
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from app.db import Database
from app.errors import GatewayError
from app.lanzou import LanzouClient
from app.uploader import DirectUploadError, LanzouSDK, fingerprint
from conftest import AK, SK


@pytest.fixture
def direct(gateway, admin):
    gateway["settings"].direct_upload_enabled = True
    storage, remote = gateway["app"].state.storage, gateway["backend"]
    storage.create_bucket("direct")
    storage.db.set("gateway", {"chunk_size_mb": 1, "folder_file_limit": 1})
    scans = []
    def listing(folder):
        scans.append(folder)
        if remote.fail_list:
            raise GatewayError("ServiceUnavailable", "listing unavailable", 503)
        return [dict(id=fid, name_all=value.get("remote_name", "remote_" + fid + ".zip"), size_bytes=len(value["data"]))
                for fid, value in remote.files.items() if value["folder_id"] == folder]
    remote.list_files = listing
    remote.upload_parameters = lambda: {"url": "https://up.woozooo.com/html5up.php", "file_field": "upload_file",
                                        "headers": {"Cookie": "phpdisk_info=test-account-authority", "User-Agent": "SDK-test", "Referer": "https://up.woozooo.com/mydisk.php"}}
    paired = admin.post("/api/direct-clients", json={"name": "test node", "bucket": "direct"}).json()
    uploads = []
    def upload(request):
        assert request.url == "https://up.woozooo.com/html5up.php"
        assert request.headers["cookie"] == "phpdisk_info=test-account-authority"
        assert "authorization" not in request.headers
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + request.content)
        fields = {part.get_param("name", header="content-disposition"): part.get_payload(decode=True) for part in message.iter_parts()}
        assert fields["folder_id"] == fields["folder_id_bb_n"]
        assert int(fields["size"]) == len(fields["upload_file"])
        fid = "direct-file-" + str(len(uploads) + 1)
        remote.files[fid] = dict(data=fields["upload_file"], key="", folder_id=fields["folder_id"].decode(), remote_name=fields["name"].decode())
        uploads.append(fid)
        return httpx.Response(200, json={"zt": 1, "text": [{"id": fid}]})
    yield dict(gateway, token=paired["token"], client_id=paired["id"], storage=storage, scans=scans,
               uploads=uploads, transport=httpx.MockTransport(upload))


def sdk_for(direct, transport=None):
    return LanzouSDK(direct["url"], direct["token"], upload_transport=transport or direct["transport"])


def body(data=b"hello", key="file.txt", request_id="request-1"):
    digest = hashlib.md5(data).hexdigest()
    return dict(request_id=request_id, bucket="direct", key=key, size=len(data), etag=digest,
                content_type="text/plain", metadata={"source": "direct"}, parts=[dict(size=len(data), md5=digest)])


def test_pairing_disabled_s3_key_rejected_revocation_and_cookie_export(gateway, admin):
    assert admin.post("/api/direct-clients", json={"name": "node"}).status_code == 403
    assert httpx.get(gateway["url"] + "/api/direct/config", headers={"Authorization": "Bearer " + AK + "." + SK}).status_code == 403
    gateway["settings"].direct_upload_enabled = True
    paired = admin.post("/api/direct-clients", json={"name": "node"}).json()
    assert "token" not in admin.get("/api/direct-clients").text
    with LanzouSDK(gateway["url"], paired["token"]) as sdk:
        assert sdk._api("GET", "config")["bucket"] == ""
        assert admin.delete("/api/direct-clients/" + paired["id"]).status_code == 200
        with pytest.raises(DirectUploadError, match="凭证"):
            sdk._api("GET", "config")
    with LanzouSDK(gateway["url"], AK + "." + SK) as sdk:
        with pytest.raises(DirectUploadError) as exc:
            sdk._api("GET", "config")
        assert exc.value.code == "Unauthorized"


def test_sdk_split_bytes_bypass_gateway_index_and_idempotent_complete(direct, tmp_path):
    data = b"first" * 250000 + b"last"
    path = tmp_path / "source.bin"
    path.write_bytes(data)
    progress = []
    with sdk_for(direct) as sdk:
        result = sdk.upload_file(path, "direct", "nested/source.bin", metadata={"kind": "backup"}, progress=lambda *v: progress.append(v))
        task = direct["storage"].db.one("SELECT * FROM direct_uploads")
        assert sdk._api("POST", f"uploads/{task['id']}/complete") == result
    storage = direct["storage"].scope("direct")
    row = storage.get("nested/source.bin")
    parts = storage.segments(row)
    assert result["etag"] == hashlib.md5(data).hexdigest() and result["part_count"] == 2
    assert b"".join(direct["backend"].files[p["file_id"]]["data"] for p in parts) == data
    assert len({p["folder_id"] for p in parts}) == 2
    assert json.loads(row["metadata"]) == {"kind": "backup"}
    assert progress[-1] == (len(data), len(data))
    assert not list(tmp_path.glob("*.lanzou-upload.json"))
    assert not list(storage.tmp.iterdir())
    assert direct["client"].head_object(Bucket="direct", Key="nested/source.bin")["ContentLength"] == len(data)
    assert direct["client"].list_objects_v2(Bucket="direct")["KeyCount"] == 1
    assert direct["storage"].db.all("SELECT * FROM remote_syncs") == []


def test_sdk_lost_upload_response_recovers_without_resending(direct, tmp_path):
    source, state = tmp_path / "source", tmp_path / "resume.json"
    source.write_bytes(b"lost response bytes")
    def lost(request):
        direct["transport"].handle_request(request)
        raise httpx.ReadError("response lost", request=request)
    with sdk_for(direct, httpx.MockTransport(lost)) as sdk:
        with pytest.raises(DirectUploadError) as exc:
            sdk.upload_file(source, "direct", "lost", state_file=state)
        assert exc.value.upload_id and exc.value.code == "RemoteUploadUncertain"
    assert "test-account-authority" not in state.read_text()
    assert direct["token"] not in state.read_text()
    assert len(direct["uploads"]) == 1
    with sdk_for(direct) as sdk:
        result = sdk.upload_file(source, "direct", "lost", state_file=state)
    assert result["size"] == source.stat().st_size and len(direct["uploads"]) == 1


def test_uncertain_missing_upload_requires_explicit_retry(direct, tmp_path):
    source, state = tmp_path / "source", tmp_path / "state.json"
    source.write_bytes(b"network failure")
    def failed(request):
        raise httpx.ConnectError("failed", request=request)
    with sdk_for(direct, httpx.MockTransport(failed)) as sdk:
        with pytest.raises(DirectUploadError):
            sdk.upload_file(source, "direct", "uncertain", state_file=state)
    with sdk_for(direct) as sdk:
        with pytest.raises(DirectUploadError) as exc:
            sdk.upload_file(source, "direct", "uncertain", state_file=state)
        assert exc.value.code == "RemoteUploadUncertain" and direct["uploads"] == []
        sdk.upload_file(source, "direct", "uncertain", state_file=state, retry_missing=True)
    assert len(direct["uploads"]) == 1


def test_source_mutation_during_send_blocks_later_recovery(direct, tmp_path):
    source, state = tmp_path / "source", tmp_path / "state.json"
    original = b"original file"
    source.write_bytes(original)
    class MutatingTransport(httpx.BaseTransport):
        def handle_request(self, request):
            source.write_bytes(b"modified file")
            try:
                return direct["transport"].handle_request(request)
            finally:
                source.write_bytes(original)
    with sdk_for(direct, MutatingTransport()) as sdk:
        with pytest.raises(DirectUploadError) as exc:
            sdk.upload_file(source, "direct", "mutating", state_file=state)
        assert exc.value.code == "SourceChanged"
        upload_id = exc.value.upload_id
    assert json.loads(state.read_text())["invalid_source"] is True
    assert len(direct["uploads"]) == 1
    assert direct["storage"].db.one("SELECT * FROM objects WHERE key=?", ("mutating",)) is None
    with sdk_for(direct) as sdk:
        with pytest.raises(DirectUploadError) as exc:
            sdk.upload_file(source, "direct", "mutating", state_file=state, retry_missing=True)
        assert exc.value.code == "SourceChanged" and exc.value.upload_id == upload_id
        assert len(direct["uploads"]) == 1
        sdk.abort(upload_id)


def test_reservations_include_standard_upload_and_conflicting_plans(direct, tmp_path):
    with sdk_for(direct) as sdk:
        first = sdk._api("POST", "uploads", json=body())
        again = sdk._api("POST", "uploads", json=body())
        assert first == again
        second = sdk._api("POST", "uploads", json=body(request_id="request-2"))
        assert first["parts"][0]["folder_id"] != second["parts"][0]["folder_id"]
        with pytest.raises(DirectUploadError) as exc:
            sdk._api("POST", "uploads", json=body(b"different"))
        assert exc.value.code == "IdempotencyConflict"
        with pytest.raises(DirectUploadError):
            sdk._api("POST", "uploads", json=dict(body(), bucket="another"))
    source = tmp_path / "ordinary"
    source.write_bytes(b"normal upload")
    scoped = direct["storage"].scope("direct")
    row = scoped.put("ordinary", source, "text/plain", {})
    assert scoped.segments(row)[0]["folder_id"] not in {first["parts"][0]["folder_id"], second["parts"][0]["folder_id"]}
    with pytest.raises(GatewayError, match="contains objects"):
        scoped.delete_bucket()


def test_verification_rejects_wrong_file_id_size_and_failed_overwrite(direct, tmp_path):
    source = tmp_path / "old"
    source.write_bytes(b"old version")
    scoped = direct["storage"].scope("direct")
    original = scoped.put("file.txt", source, "text/plain", {})
    with sdk_for(direct) as sdk:
        plan = sdk._api("POST", "uploads", json=body())
        prefix = "uploads/" + plan["upload_id"]
        part = plan["parts"][0]
        remote = direct["backend"]
        remote.files["wrong"] = dict(data=b"hello", folder_id="other", remote_name=part["remote_name"])
        with pytest.raises(DirectUploadError) as exc:
            sdk._api("POST", prefix + "/complete")
        assert exc.value.code == "RemotePartNotFound"
        remote.files["new"] = dict(data=b"hello", folder_id=part["folder_id"], remote_name=part["remote_name"])
        with pytest.raises(DirectUploadError) as exc:
            sdk._api("POST", prefix + "/parts/1", json={"file_id": "wrong"})
        assert exc.value.code == "RemotePartMismatch"
        remote.files["new"]["data"] = b"bad size"
        with pytest.raises(DirectUploadError):
            sdk._api("POST", prefix + "/complete")
        remote.fail_list = True
        with pytest.raises(DirectUploadError):
            sdk._api("POST", prefix + "/complete")
        assert scoped.get("file.txt")["file_id"] == original["file_id"]
        remote.fail_list = False
        remote.files["new"]["data"] = b"hello"
        sdk._api("POST", prefix + "/complete")
        assert scoped.get("file.txt")["file_id"] == "new" and original["file_id"] not in remote.files


def test_abort_expiry_grace_cleanup_and_restart_persistence(direct):
    with sdk_for(direct) as sdk:
        plan = sdk._api("POST", "uploads", json=body())
        part, upload_id = plan["parts"][0], plan["upload_id"]
        direct["backend"].files["orphan"] = dict(data=b"hello", folder_id=part["folder_id"], remote_name=part["remote_name"])
        sdk.abort(upload_id)
        with pytest.raises(DirectUploadError):
            sdk._api("POST", f"uploads/{upload_id}/credentials")
        assert direct["storage"].scope("direct").upload_folder() != part["folder_id"]
        reopened = Database(direct["settings"].data_dir)
        try:
            assert reopened.one("SELECT * FROM direct_uploads WHERE id=?", (upload_id,))["state"] == "aborted"
        finally:
            reopened.close()
        direct["storage"].maintain()
        assert "orphan" in direct["backend"].files
        with direct["storage"].db.connect() as db:
            db.execute("UPDATE direct_uploads SET cleanup_after=? WHERE id=?", (time.time() - 1, upload_id))
        direct["storage"].maintain()
        assert "orphan" not in direct["backend"].files
        assert sdk.status(upload_id)["state"] == "cleaned"
        assert direct["storage"].db.all("SELECT * FROM remote_syncs") == []


def test_export_current_cookie_for_upload_host_only(tmp_path):
    db = Database(tmp_path)
    db.set("lanzou_cookies", [dict(name="phpdisk_info", value="account", domain=".woozooo.com", path="/"),
                              dict(name="other", value="private", domain="accounts.woozooo.com", path="/")], secret=True)
    def remote(request):
        assert request.url.path == "/doupload.php"
        assert "pg=" not in request.content.decode()
        return httpx.Response(200, json={"zt": 1, "text": []})
    client = LanzouClient(db, httpx.MockTransport(remote))
    try:
        result = client.upload_parameters()
        assert "phpdisk_info=account" in result["headers"]["Cookie"]
        assert "private" not in result["headers"]["Cookie"]
    finally:
        client.close()
        db.close()


def test_direct_json_limit_and_target_origin_protection(direct, tmp_path):
    response = httpx.post(direct["url"] + "/api/direct/uploads", headers={"Authorization": "Bearer " + direct["token"]}, content=b"x" * (2 * 1024 * 1024 + 1))
    assert response.status_code == 413
    with pytest.raises(ValueError, match="HTTPS"):
        LanzouSDK("http://example.com", "secret")
    path = tmp_path / "source"
    path.write_bytes(b"x")
    with sdk_for(direct) as sdk:
        with pytest.raises(DirectUploadError) as exc:
            sdk._transfer(path, {}, {"url": "https://evil.example/html5up.php", "file_field": "upload_file"})
        assert exc.value.code == "UntrustedUploadURL"


def test_zero_and_exact_boundary_fingerprints(tmp_path):
    source = tmp_path / "file"
    source.write_bytes(b"")
    assert fingerprint(source, 4)[1] == [{"size": 0, "md5": hashlib.md5(b"").hexdigest()}]
    source.write_bytes(b"12345678")
    etag, parts = fingerprint(source, 4)
    assert [p["size"] for p in parts] == [4, 4] and etag == hashlib.md5(b"12345678").hexdigest()
