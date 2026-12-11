import socket
import threading
import time
import uuid

import boto3
import httpx
import pytest
import uvicorn
from botocore.config import Config

from app.config import Settings
from app.main import create_app

AK = "TESTACCESSKEY1234"
SK = "test-secret-key-for-sdk-validation-123456"
PASSWORD = "test-admin-password-123"


class FakeLanzou:
    """Only the remote disk is replaced; HTTP, auth, XML, SQLite and SDKs are real."""
    def __init__(self):
        self.files = {}
        self.folders_by_id = {}
        self.next_folder_id = 100
        self.fail_upload = False
        self.fail_delete = False
        self.fail_list = False
        self.public = httpx.Client(transport=httpx.MockTransport(self._download))

    def _download(self, request):
        data = self.files[request.url.path.rsplit("/", 1)[-1]]["data"]
        if "range" not in request.headers:
            return httpx.Response(200, content=data, headers={"content-type": "application/octet-stream"})
        start, end = request.headers["range"][6:].split("-")
        if not start:
            start, end = max(0, len(data) - int(end)), len(data) - 1
        else:
            start, end = int(start), min(int(end), len(data) - 1) if end else len(data) - 1
        return httpx.Response(206, content=data[start:end + 1], headers={
            "content-range": f"bytes {start}-{end}/{len(data)}", "content-type": "application/octet-stream"})

    def create_folder(self, name, parent_id):
        folder_id = str(self.next_folder_id)
        self.next_folder_id += 1
        self.folders_by_id[folder_id] = dict(name=name, parent_id=parent_id)
        return folder_id

    def delete_folder(self, folder_id):
        del self.folders_by_id[str(folder_id)]

    def upload(self, path, key, folder_id):
        if self.fail_upload:
            from app.errors import LanzouError
            raise LanzouError("模拟蓝奏云上传失败")
        assert str(folder_id) in self.folders_by_id
        file_id = uuid.uuid4().hex
        self.files[file_id] = dict(data=path.read_bytes(), key=key, folder_id=str(folder_id))
        return file_id, "remote_" + file_id + ".zip"

    def delete(self, file_id):
        if self.fail_delete:
            from app.errors import LanzouError
            raise LanzouError("模拟蓝奏云删除失败")
        self.files.pop(file_id, None)

    def list_files(self, folder_id=-1):
        if self.fail_list:
            from app.errors import LanzouError
            raise LanzouError("模拟蓝奏云列表请求失败")
        return [dict(id=file_id, name="remote_" + file_id + ".zip")
                for file_id, item in self.files.items() if item["folder_id"] == str(folder_id)]

    def direct(self, file_id):
        return dict(url="https://download.lanzou.com/file/" + file_id,
                    share_url="https://ww.lanzou.com/i" + file_id, password="")

    def login(self, username, password):
        return {"connected": True}

    def import_cookie(self, cookie, user_agent=""):
        return {"connected": True}

    def status(self):
        return {"connected": True}

    def folders(self, parent=-1):
        return [dict(fol_id=key, name=row["name"]) for key, row in self.folders_by_id.items()]

    def close(self):
        self.public.close()


@pytest.fixture
def gateway(tmp_path):
    backend = FakeLanzou()
    settings = Settings(data_dir=tmp_path, admin_password=PASSWORD)
    app = create_app(settings, backend)
    app.state.db.set("credentials", dict(access_key=AK, secret_key=SK), secret=True)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(.025)
    assert server.started
    url = f"http://127.0.0.1:{port}"
    client = boto3.client("s3", endpoint_url=url, aws_access_key_id=AK, aws_secret_access_key=SK,
                          config=Config(signature_version="s3v4", region_name="us-east-1",
                                        s3={"addressing_style": "path"},
                                        request_checksum_calculation="when_required",
                                        response_checksum_validation="when_required",
                                        retries={"max_attempts": 0}))
    try:
        yield dict(app=app, backend=backend, client=client, url=url, settings=settings)
    finally:
        client.close()
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


@pytest.fixture
def admin(gateway):
    client = httpx.Client(base_url=gateway["url"])
    response = client.post("/api/login", json={"password": PASSWORD})
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    try:
        yield client
    finally:
        client.close()
