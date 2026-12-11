"""Run external backend cases only against disposable TEST_*_URL databases."""
import hashlib
import os
import uuid

import pytest
from starlette.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.direct_uploads import UploadPlan
from app.main import create_app
from app.storage import Storage
from conftest import FakeLanzou, PASSWORD


@pytest.mark.parametrize('backend', ['sqlite', 'mysql', 'postgresql'])
def test_database_storage_admin_and_reopen(tmp_path, backend):
    url = '' if backend == 'sqlite' else os.getenv('TEST_' + backend.upper() + '_URL', '')
    if backend != 'sqlite' and not url:
        pytest.skip('Set TEST_' + backend.upper() + '_URL to a disposable database')
    settings = Settings(data_dir=tmp_path, database_url=url, admin_password=PASSWORD, direct_upload_enabled=True)
    remote = FakeLanzou()
    app = create_app(settings, remote)
    db, storage = app.state.db, app.state.storage
    token = uuid.uuid4().hex[:8]
    name, other = 'db-' + token, 'other-' + token
    source = tmp_path / 'source'
    source.write_bytes(b'content')
    keys = ['A', 'a', 'a ', '中文/' + '卷' * 300, 'x' * 1024, 'quote:?!key']
    with TestClient(app) as client:
        assert db.dialect == backend
        storage.create_bucket(name)
        storage.create_bucket(other)
        scoped = storage.scope(name)
        for key in keys:
            row = scoped.put(key, source, 'text/plain', {'name': key})
            assert row['key_hash'] == hashlib.sha256(key.encode()).hexdigest()
        assert len(db.all('SELECT * FROM objects WHERE bucket=?', (name,))) == len(keys)
        old_id = scoped.get('a')['file_id']
        source.write_bytes(b'replacement')
        scoped.put('a', source, 'text/plain', {})
        assert scoped.get('a')['file_id'] != old_id
        assert scoped.get('a ')['size'] == 7
        storage.scope(other).put('a', source, 'text/plain', {})
        upload = scoped.create_upload('multipart', 'application/octet-stream', {})
        scoped.part(upload, 'multipart', 1, source, hashlib.md5(source.read_bytes()).hexdigest())
        source.write_bytes(b'replacement')
        scoped.part(upload, 'multipart', 1, source, hashlib.md5(source.read_bytes()).hexdigest())
        scoped.complete(upload, 'multipart', [(1, hashlib.md5(b'replacement').hexdigest())])
        scoped.sync_remote()
        db.set('test-' + token, {'secret': 'encrypted'}, secret=True)
        assert db.get('test-' + token, secret=True) == {'secret': 'encrypted'}
        with pytest.raises(RuntimeError):
            with db.connect() as connection:
                connection.execute('DELETE FROM objects WHERE bucket=?', (name,))
                raise RuntimeError('rollback')
        assert scoped.get('a')['size'] == len(b'replacement')
        login = client.post('/api/login', json={'password': PASSWORD})
        client.headers['X-CSRF-Token'] = login.json()['csrf']
        config = client.get('/api/config').json()
        assert config['database_backend'] == backend and config['remote_sync_interval'] == 0
        items = client.get('/api/objects', params={'bucket': name, 'prefix': 'a'}).json()['items']
        assert [row['key'] for row in items] == ['a', 'a ']
        assert all(row['part_count'] == 1 for row in items)
        reopened = Database(tmp_path, url)
        try:
            assert reopened.one('SELECT size FROM objects WHERE bucket=? AND key=?', (name, 'a'))['size'] == len(b'replacement')
            assert reopened.get('test-' + token, secret=True) == {'secret': 'encrypted'}
        finally:
            reopened.close()
        # Direct task tables and commits use the same backend and longest keys.
        service = storage.direct
        paired = service.pair('database-test', name)
        direct_client = db.one('SELECT * FROM direct_clients WHERE id=?', (paired['id'],))
        digest = hashlib.md5(b'direct').hexdigest()
        for index, key in enumerate(keys):
            plan = service.prepare(direct_client, UploadPlan(
                request_id='db-direct-' + str(index), bucket=name, key=key, size=6, etag=digest,
                parts=[{'size': 6, 'md5': digest}]))
            part = plan['parts'][0]
            file_id = 'direct-db-' + uuid.uuid4().hex
            remote.files[file_id] = dict(data=b'direct', key=key, folder_id=part['folder_id'])
            original_listing = remote.list_files
            remote.list_files = lambda folder, p=part, fid=file_id: [dict(id=fid, name_all=p['remote_name'], size_bytes=6)] if folder == p['folder_id'] else original_listing(folder)
            service.report(direct_client, plan['upload_id'], 1, file_id)
            result = service.complete(direct_client, plan['upload_id'])
            assert result['etag'] == digest and scoped.get(key)['file_id'] == file_id
            assert service.complete(direct_client, plan['upload_id']) == result
            remote.list_files = original_listing
        service.revoke(paired['id'])
        for key in keys + ['multipart']:
            scoped.delete(key)
        storage.scope(other).delete('a')
        scoped.delete_bucket()
        storage.scope(other).delete_bucket()
        assert not remote.files
