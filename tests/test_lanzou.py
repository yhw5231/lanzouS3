from urllib.parse import parse_qs

import httpx
import pytest

from app.db import Database
from app.errors import LanzouError
from app.lanzou import LanzouClient, challenge_cookie, trusted_url


@pytest.mark.parametrize("modern", [True, False, "redirect"])
def test_account_login_and_encrypted_cookie_persistence(tmp_path, modern):
    requests = []

    def remote(request):
        requests.append(request)
        form = parse_qs(request.content.decode())
        if request.url.path == "/account.php" and request.method == "GET":
            if modern == "redirect":
                return httpx.Response(302, headers={"location": "https://accounts.woozooo.com/accounts.php?action=login&ref=up.woozooo.com"})
            content = ("<script>document.location.href='https://accounts.woozooo.com/accounts.php?action=login&amp;ref=up.woozooo.com';</script>"
                       if modern else '<input name="formhash" value="form-token">')
            return httpx.Response(200, text=content)
        if request.url.host == "accounts.woozooo.com":
            if request.method == "GET":
                return httpx.Response(200, text="login")
            assert form["task"] == ["uselogin"]
            assert form["password"] == ["test-password"]
            return httpx.Response(200, json={"zt": 1, "msgs": "https://up.woozooo.com/callback"})
        if request.url.path == "/callback":
            return httpx.Response(200, text="done", headers={"set-cookie": "phpdisk_info=verified-session; Domain=.woozooo.com; Path=/"})
        if request.url.path == "/account.php" and request.method == "POST":
            assert form["formhash"] == ["form-token"]
            return httpx.Response(200, headers={"set-cookie": "phpdisk_info=verified-session; Domain=.woozooo.com; Path=/"})
        assert request.url.path == "/doupload.php"
        assert "phpdisk_info=verified-session" in request.headers["cookie"]
        return httpx.Response(200, json={"zt": 1, "text": []})

    db = Database(tmp_path)
    client = LanzouClient(db, httpx.MockTransport(remote))
    try:
        client.login("test-user", "test-password")
        assert db.get("lanzou_cookies", secret=True)[0]["value"] == "verified-session"
        assert b"verified-session" not in db.path.read_bytes()
        assert len(requests) >= 3
    finally:
        client.close()


def test_cookie_renewal_checks_all_bucket_parents_and_rolls_back(tmp_path):
    db = Database(tmp_path)
    db.set("lanzou_cookies", [dict(name="phpdisk_info", value="old", domain=".woozooo.com", path="/")], secret=True)
    with db.connect() as connection:
        connection.execute("INSERT INTO buckets VALUES ('rootbucket','101','2026-12-10T00:00:00Z',-1)")
        connection.execute("INSERT INTO buckets VALUES ('nested','102','2026-12-10T00:00:00Z',50)")

    def remote(request):
        parent = parse_qs(request.content.decode())["folder_id"][0]
        valid = "phpdisk_info=renewed" in request.headers["cookie"]
        folders = [{"fol_id": "101" if parent == "-1" else "102"}] if valid else []
        return httpx.Response(200, json={"zt": 1, "text": folders})

    client = LanzouClient(db, httpx.MockTransport(remote))
    try:
        with pytest.raises(LanzouError, match="已有桶目录"):
            client.import_cookie("phpdisk_info=another-account", user_agent="OtherBrowser/1.0")
        assert client.client.cookies.get("phpdisk_info") == "old"
        assert client.client.headers["user-agent"] != "OtherBrowser/1.0"
        assert db.get("lanzou_cookies", secret=True)[0]["value"] == "old"
        client.import_cookie("phpdisk_info=renewed", user_agent="MyBrowser/1.0")
        assert client.client.cookies.get("phpdisk_info") == "renewed"
        assert client.public.headers["user-agent"] == "MyBrowser/1.0"
    finally:
        client.close()


def test_real_multipart_upload_keeps_bytes_and_targets_bucket_folder(tmp_path):
    db = Database(tmp_path / "db")
    path = tmp_path / "source.bin"
    payload = b"arbitrary-binary\x00\xff\xfe"
    path.write_bytes(payload)
    called = []

    def remote(request):
        called.append(request.url.path)
        if request.url.path == "/doupload.php":
            return httpx.Response(200, json={"zt": 1, "text": []})
        assert request.url.path == "/html5up.php"
        assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
        assert b'name="folder_id_bb_n"\r\n\r\n777' in request.content
        assert b'name="upload_file"; filename="s3_' in request.content
        assert payload in request.content
        assert b'.zip"' in request.content
        return httpx.Response(200, json={"zt": 1, "text": [{"id": "123456"}]})

    client = LanzouClient(db, httpx.MockTransport(remote))
    try:
        file_id, name = client.upload(path, "folder/original.bin", 777)
        assert file_id == "123456" and name.endswith(".zip")
        assert called == ["/doupload.php", "/html5up.php"]
    finally:
        client.close()


@pytest.mark.parametrize("password", ["", "abc1"])
def test_share_direct_link_frames_password_challenge_and_redirects(tmp_path, password):
    posts = []
    challenge = "var arg1='0123456789abcdef0123456789abcdef01234567';"

    def remote(request):
        if request.url.path == "/doupload.php":
            return httpx.Response(200, json={"zt": 1, "info": dict(is_newd="https://ww.lanzou.com", f_id="i123", onof="1" if password else "0", pwd=password)})
        assert "phpdisk_info" not in request.headers.get("cookie", "")
        markup = """
            var wp_sign = 'actual-sign'; var ajaxdata = 'browser-sign';
            //data: {'sign':'comment-decoy'}
            $.ajax({url:'https://apifile.woozooo.com/ajaxfile.php?file=123',
            data: {'sign':wp_sign,'signs':ajaxdata,'websignkey':ajaxdata,'websign':''}});
        """
        if request.url.path == "/i123":
            if "acw_sc__v2" not in request.headers.get("cookie", ""):
                return httpx.Response(403, text=challenge, headers={"content-type": "text/html"})
            return httpx.Response(200, text=markup if password else '<iframe src="/frame123"></iframe>')
        if request.url.path == "/frame123":
            return httpx.Response(200, text=markup)
        if request.url.path == "/ajaxfile.php":
            form = parse_qs(request.content.decode())
            posts.append(form)
            assert form["sign"] == ["actual-sign"]
            if password:
                assert form["p"] == [password]
            else:
                assert form["signs"] == form["websignkey"] == ["browser-sign"]
            return httpx.Response(200, json={"zt": 1, "dom": "https://download.lanzou.com", "url": "download-token"})
        if request.url.path == "/file/download-token":
            return httpx.Response(302, headers={"location": "https://cdn.lanzou.com/payload"})
        assert request.url.path == "/payload"
        assert request.headers["range"] == "bytes=0-0"
        if "acw_sc__v2" not in request.headers.get("cookie", ""):
            return httpx.Response(200, text=challenge, headers={"content-type": "text/html"})
        return httpx.Response(206, content=b"a", headers={"content-type": "application/octet-stream"})

    db = Database(tmp_path)
    client = LanzouClient(db, httpx.MockTransport(remote))
    client.client.cookies.set("phpdisk_info", "sensitive-auth", domain=".woozooo.com")
    try:
        result = client.direct("123")
        assert result == dict(url="https://cdn.lanzou.com/payload", share_url="https://ww.lanzou.com/i123", password=password)
        assert len(posts) == 1
    finally:
        client.close()


def test_expired_session_refreshes_once_using_saved_credentials(tmp_path, monkeypatch):
    db = Database(tmp_path)
    db.set("account", dict(username="original", password="saved"), secret=True)
    calls = []

    def remote(request):
        calls.append(request)
        return httpx.Response(200, json={"zt": 9} if len(calls) == 1 else {"zt": 1, "text": []})

    client = LanzouClient(db, httpx.MockTransport(remote))
    logins = []
    monkeypatch.setattr(client, "login", lambda username, password: logins.append((username, password)))
    try:
        assert client.folders() == []
        assert logins == [("original", "saved")]
        assert len(calls) == 2
    finally:
        client.close()


@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "https://evil.com", "https://woozooo.com.evil.com",
                                 "file:///etc/passwd", "https://user:secret@lanzou.com", "https://lanzou.com:8080"])
def test_untrusted_upstream_hosts_are_rejected(url):
    with pytest.raises(LanzouError):
        trusted_url(url)


def test_challenge_decoder_is_deterministic():
    assert challenge_cookie("no challenge") is None
    assert len(challenge_cookie("var arg1='0123456789abcdef0123456789abcdef01234567';")) == 40


def test_remote_listing_keeps_paging_after_a_short_page(tmp_path):
    pages = [[{"id": "first"}], [{"id": str(n)} for n in range(18)], [{"id": "last"}], []]
    requested = []

    def remote(request):
        fields = parse_qs(request.content.decode())
        assert fields["task"] == ["5"] and fields["folder_id"] == ["777"]
        page = int(fields["pg"][0])
        requested.append(page)
        return httpx.Response(200, json={"zt": 1, "text": pages[page - 1]})

    client = LanzouClient(Database(tmp_path), httpx.MockTransport(remote))
    try:
        assert client.list_files(777) == sum(pages, [])
        assert requested == [1, 2, 3, 4]
    finally:
        client.close()


@pytest.mark.parametrize("items", [[{"id": "same"}], "invalid"])
def test_remote_listing_rejects_repeated_or_invalid_pages(tmp_path, items):
    client = LanzouClient(Database(tmp_path), httpx.MockTransport(
        lambda _: httpx.Response(200, json={"zt": 1, "text": items})))
    try:
        with pytest.raises(LanzouError, match="未返回不完整列表"):
            client.list_files()
    finally:
        client.close()


@pytest.mark.parametrize('pages', [
    [{'zt': 1}],
    [{'zt': 1, 'text': [None]}],
    [{'zt': 1, 'text': [{}]}],
    [{'zt': 1, 'text': [{'id': 'a'}, {'id': 'b'}]},
     {'zt': 1, 'text': [{'id': 'b'}, {'id': 'c'}]}],
    [{'zt': 1, 'text': [{'id': 'a'}]}, {'zt': 9}],
])
def test_remote_listing_never_treats_missing_fields_or_overlapping_pages_as_complete(tmp_path, pages):
    def remote(request):
        page = int(parse_qs(request.content.decode())['pg'][0])
        return httpx.Response(200, json=pages[page - 1])

    client = LanzouClient(Database(tmp_path), httpx.MockTransport(remote))
    try:
        with pytest.raises(LanzouError):
            client.list_files(777)
    finally:
        client.close()


def test_cookie_renewal_also_requires_all_rotated_folders(tmp_path):
    db = Database(tmp_path)
    with db.connect() as connection:
        connection.execute("INSERT INTO buckets VALUES ('project','101','2026-12-10T00:00:00Z',-1)")
        connection.execute("INSERT INTO bucket_folders VALUES ('project','102',-1,'2026-12-10T00:00:00Z')")
    visible = [{"fol_id": "101"}]
    client = LanzouClient(db, httpx.MockTransport(
        lambda _: httpx.Response(200, json={"zt": 1, "text": visible})))
    try:
        with pytest.raises(LanzouError, match="已有桶目录"):
            client.import_cookie("phpdisk_info=wrong")
        visible.append({"fol_id": "102"})
        assert client.import_cookie("phpdisk_info=correct") == {"connected": True}
    finally:
        client.close()


def test_keepalive_is_lightweight_and_skips_recent_activity(tmp_path, monkeypatch):
    clock, requests = [10000.0], []
    monkeypatch.setattr('app.lanzou.time.monotonic', lambda: clock[0])
    def remote(request):
        requests.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={'zt': 1, 'text': []}, headers={
            'set-cookie': 'phpdisk_info=renewed; Domain=.woozooo.com; Path=/'})
    db = Database(tmp_path)
    client = LanzouClient(db, httpx.MockTransport(remote))
    try:
        assert client.keepalive_if_due(1800) is False  # No account configured.
        client.client.cookies.set('phpdisk_info', 'old', domain='.woozooo.com')
        assert client.keepalive_if_due(0) is False
        assert client.keepalive_if_due(1800) is True
        assert client.keepalive_if_due(1800) is False
        clock[0] += 1700
        client.folders()  # A successful business request defers idle probes.
        clock[0] += 200
        assert client.keepalive_if_due(1800) is False
        clock[0] += 1800
        assert client.keepalive_if_due(1800) is True
        assert all(item['task'] == ['47'] and item['folder_id'] == ['-1'] for item in requests)
        assert db.get('account_health')['state'] == 'connected'
        assert db.get('lanzou_cookies', secret=True)[0]['value'] == 'renewed'
    finally:
        client.close()


def test_cookie_only_expiry_is_reported_without_password_login(tmp_path):
    db = Database(tmp_path)
    client = LanzouClient(db, httpx.MockTransport(lambda _: httpx.Response(200, json={'zt': 9})))
    client.client.cookies.set('phpdisk_info', 'expired', domain='.woozooo.com')
    try:
        with pytest.raises(LanzouError, match='导入 Cookie'):
            client.keepalive_if_due(60)
        assert db.get('account_health')['state'] == 'expired'
        assert client.keepalive_if_due(60) is False
    finally:
        client.close()


def test_failed_relogin_backs_off_and_network_errors_do_not_login(tmp_path, monkeypatch):
    clock, logins = [10000.0], []
    monkeypatch.setattr('app.lanzou.time.monotonic', lambda: clock[0])
    db = Database(tmp_path)
    db.set('account', {'username': 'user', 'password': 'saved'}, secret=True)
    response = [9]
    def remote(request):
        if response[0] == 'network':
            raise httpx.ConnectError('offline', request=request)
        return httpx.Response(200, json={'zt': response[0], 'text': []})
    client = LanzouClient(db, httpx.MockTransport(remote))
    def login(*args):
        logins.append(args)
        raise LanzouError('需要验证')
    monkeypatch.setattr(client, 'login', login)
    try:
        for _ in range(2):
            with pytest.raises(LanzouError):
                client.status()
        assert len(logins) == 1
        clock[0] += 301
        with pytest.raises(LanzouError):
            client.status()
        assert len(logins) == 2
        response[0] = 'network'
        clock[0] += 1000
        with pytest.raises(LanzouError):
            client.status()
        assert len(logins) == 2
        assert db.get('account_health')['state'] == 'error'
        response[0] = 1
        assert client.status() == {'connected': True}
        assert db.get('account_health')['state'] == 'connected'
        assert db.get('account_health')['error'] == ''
    finally:
        client.close()
