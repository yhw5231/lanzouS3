import pytest
from botocore.exceptions import ClientError

from app.config import Settings
from app.db import Database
from app.errors import GatewayError, LanzouError
from app.storage import Storage
from conftest import FakeLanzou


@pytest.fixture
def indexed(tmp_path):
    remote = FakeLanzou()
    db = Database(tmp_path)
    db.set('gateway', {'folder_file_limit': 1})
    storage = Storage(db, remote, Settings(data_dir=tmp_path)).scope('project')
    storage.create_bucket('project')
    source = tmp_path / 'source'
    source.write_bytes(b'data')
    for key in ('images/one.txt', 'two.txt'):
        storage.put(key, source, 'text/plain', {})
    try:
        yield storage, remote, source
    finally:
        remote.close()


def test_remote_inventory_and_mapping_survive_reopen(indexed, tmp_path):
    storage, remote, _ = indexed
    result = storage.sync_remote()
    assert (result['folder_count'], result['file_count'], result['suspect'], result['missing']) == (2, 2, 0, 0)
    expected = storage.db.all('SELECT * FROM object_segments ORDER BY key')
    reopened = Storage(Database(tmp_path), remote, storage.settings).scope('project')
    assert reopened.db.all('SELECT * FROM object_segments ORDER BY key') == expected
    assert len(reopened.db.all('SELECT * FROM remote_files')) == 2
    assert reopened.buckets()[0]['remote_checked_at'] == result['checked_at']
    assert reopened.get('images/one.txt')['status'] == 'available'


def test_external_delete_needs_two_complete_scans_and_restores(indexed):
    storage, remote, _ = indexed
    storage.sync_remote()
    row = storage.get('images/one.txt')
    deleted = remote.files.pop(row['file_id'])
    first = storage.sync_remote()
    assert (first['suspect'], first['missing']) == (1, 0)
    with pytest.raises(GatewayError) as error:
        storage.get(row['key'])
    assert error.value.status == 503
    assert storage.sync_remote()['missing'] == 1
    with pytest.raises(GatewayError) as error:
        storage.get(row['key'])
    assert error.value.code == 'NoSuchKey'
    remote.files[row['file_id']] = deleted
    assert storage.sync_remote()['missing'] == 0
    restored = storage.get(row['key'])
    assert (restored['etag'], restored['modified'], restored['status'], restored['missing_scans']) == (row['etag'], row['modified'], 'available', 0)


def test_partial_scan_failure_preserves_cache_mapping_and_confirmation_count(indexed, monkeypatch):
    storage, remote, _ = indexed
    storage.sync_remote()
    removed = storage.get('images/one.txt')['file_id']
    remote.files.pop(removed)
    storage.sync_remote()
    snapshot = {table: storage.db.all('SELECT * FROM ' + table)
                for table in ('objects', 'object_segments', 'remote_files')}
    last_success = storage.buckets()[0]['remote_checked_at']
    real_list, calls = remote.list_files, []

    def fail_second(folder):
        calls.append(folder)
        if len(calls) == 2:
            raise LanzouError('second folder failed')
        return real_list(folder)

    monkeypatch.setattr(remote, 'list_files', fail_second)
    with pytest.raises(LanzouError):
        storage.sync_remote()
    for table, expected in snapshot.items():
        assert storage.db.all('SELECT * FROM ' + table) == expected
    bucket = storage.buckets()[0]
    assert bucket['remote_checked_at'] == last_success
    assert bucket['remote_sync_error'] == 'second folder failed'
    monkeypatch.setattr(remote, 'list_files', real_list)
    assert storage.sync_remote()['missing'] == 1
    assert storage.buckets()[0]['remote_sync_error'] == ''


def test_external_move_updates_physical_folder_without_changing_key(indexed):
    storage, remote, _ = indexed
    before = storage.get('images/one.txt')
    destination = storage.segments(storage.get('two.txt'))[0]['folder_id']
    remote.files[before['file_id']]['folder_id'] = destination
    assert storage.sync_remote()['missing'] == 0
    assert storage.segments(storage.get(before['key']))[0]['folder_id'] == destination
    assert storage.get(before['key'])['etag'] == before['etag']
    unmanaged = remote.create_folder('manual', -1)
    remote.files[before['file_id']]['folder_id'] = unmanaged
    storage.sync_remote()
    assert storage.sync_remote()['missing'] == 1
    assert storage.db.one('SELECT status FROM objects WHERE key=?', (before['key'],))['status'] == 'missing'


def test_split_object_partial_loss_is_one_unavailable_object(indexed):
    storage, remote, source = indexed
    storage.db.set('gateway', {'chunk_size_mb': 1, 'folder_file_limit': 2})
    source.write_bytes(b'x' * (1048576 + 5))
    row = storage.put('large.bin', source, 'application/octet-stream', {})
    parts = storage.segments(row)
    remote.files.pop(parts[1]['file_id'])
    storage.sync_remote()
    assert storage.sync_remote()['missing'] == 1
    cached = storage.db.one('SELECT * FROM objects WHERE key=?', ('large.bin',))
    assert cached['status'] == 'missing' and cached['size'] == source.stat().st_size
    assert [part['present'] for part in storage.segments(cached)] == [1, 0]
    replacement = storage.put('large.bin', source, 'application/octet-stream', {})
    assert replacement['status'] == storage.get('large.bin')['status'] == 'available'
    assert all(part['present'] for part in storage.segments(replacement))


def test_cached_unindexed_files_count_toward_capacity_and_block_bucket_delete(indexed):
    storage, remote, source = indexed
    first = storage.bucket_info()['folder_id']
    remote.files['manual'] = dict(data=b'manual', key='manual', folder_id=first)
    storage.sync_remote()
    storage.delete('images/one.txt')
    storage.delete('two.txt')
    assert storage.db.one('SELECT count(*) AS n FROM remote_files')['n'] == 1
    with pytest.raises(GatewayError, match='Unindexed remote files'):
        storage.delete_bucket()
    row = storage.put('new.txt', source, 'text/plain', {})
    assert storage.segments(row)[0]['folder_id'] != first
    storage.delete('new.txt')
    remote.files.pop('manual')
    storage.sync_remote()
    storage.delete_bucket()
    assert not storage.db.all('SELECT * FROM remote_syncs')


def test_bucket_delete_checks_remote_files_even_without_prior_sync(indexed):
    storage, remote, _ = indexed
    storage.delete('images/one.txt')
    storage.delete('two.txt')
    remote.files['manual'] = dict(data=b'manual', key='manual', folder_id=storage.bucket_info()['folder_id'])
    with pytest.raises(GatewayError, match='Unindexed remote files'):
        storage.delete_bucket()
    assert remote.files['manual']['data'] == b'manual'


def test_missing_cleanup_files_also_require_two_complete_scans(indexed):
    storage, remote, _ = indexed
    row = storage.get('images/one.txt')
    remote.fail_delete = True
    storage.delete(row['key'])
    remote.files.pop(row['file_id'])
    storage.sync_remote()
    assert storage.db.one('SELECT * FROM garbage')['missing_scans'] == 1
    remote.fail_list = True
    with pytest.raises(LanzouError):
        storage.sync_remote()
    assert storage.db.one('SELECT * FROM garbage')['missing_scans'] == 1
    remote.fail_list = False
    storage.sync_remote()
    assert not storage.db.all('SELECT * FROM garbage')


@pytest.mark.parametrize('items', [[{}], [None], [{'id': 'same'}, {'file_id': 'same'}]])
def test_invalid_remote_inventory_does_not_replace_cache(indexed, monkeypatch, items):
    storage, remote, _ = indexed
    storage.sync_remote()
    before = storage.db.all('SELECT * FROM remote_files')
    monkeypatch.setattr(remote, 'list_files', lambda _: items)
    with pytest.raises(GatewayError):
        storage.sync_remote()
    assert storage.db.all('SELECT * FROM remote_files') == before
    assert all(row['status'] == 'available' for row in storage.db.all('SELECT * FROM objects'))


def test_maintenance_refreshes_expired_inventory_and_fairly_retries_buckets(indexed, monkeypatch):
    storage, remote, _ = indexed
    storage.settings.remote_sync_interval = 3600
    storage.create_bucket('second')
    storage.sync_remote()
    calls, real_list = [], remote.list_files

    def listing(folder):
        calls.append(folder)
        return real_list(folder)

    monkeypatch.setattr(remote, 'list_files', listing)
    storage.maintain()  # Only second is stale.
    assert len(calls) == 1
    storage.maintain()
    assert len(calls) == 1
    with storage.db.connect() as db:
        db.execute("UPDATE remote_syncs SET checked_at='2000-01-01T00:00:00Z',attempted_at=''")
    remote.fail_list = True
    storage.maintain()  # Failure in project must not starve second.
    storage.maintain()
    assert len(calls) == 3
    assert all(row['error'] for row in storage.db.all('SELECT * FROM remote_syncs'))


def test_maintenance_does_not_reconcile_inventory_by_default(indexed, monkeypatch):
    storage, remote, _ = indexed
    assert storage.settings.remote_sync_interval == 0
    monkeypatch.setattr(remote, 'list_files', lambda _: pytest.fail('Automatic inventory scan must be disabled'))
    for _ in range(3):
        storage.maintain()
    assert not storage.db.all('SELECT * FROM remote_syncs')
    assert all(row['status'] == 'available' for row in storage.db.all('SELECT * FROM objects'))


def test_admin_sync_and_s3_listing_use_local_cache(gateway, admin, monkeypatch):
    storage, remote, s3 = gateway['app'].state.storage, gateway['backend'], gateway['client']
    s3.create_bucket(Bucket='cache-test')
    s3.put_object(Bucket='cache-test', Key='nested/file.txt', Body=b'payload')
    real_list, calls = remote.list_files, []

    def listing(folder):
        calls.append(folder)
        return real_list(folder)

    monkeypatch.setattr(remote, 'list_files', listing)
    for _ in range(3):
        assert s3.list_objects_v2(Bucket='cache-test')['KeyCount'] == 1
        assert admin.get('/api/objects', params={'bucket': 'cache-test'}).json()['total'] == 1
    assert not calls
    assert admin.post('/api/remote/sync?bucket=cache-test').status_code == 200
    assert len(calls) == 1
    file_id = next(iter(remote.files))
    remote.files.pop(file_id)
    result = admin.post('/api/remote/sync?bucket=cache-test').json()
    assert result['suspect'] == 1
    assert s3.list_objects_v2(Bucket='cache-test')['KeyCount'] == 1
    admin.post('/api/remote/sync?bucket=cache-test')
    assert s3.list_objects_v2(Bucket='cache-test')['KeyCount'] == 0
    assert s3.list_objects(Bucket='cache-test').get('Contents', []) == []
    with pytest.raises(ClientError) as exc:
        s3.head_object(Bucket='cache-test', Key='nested/file.txt')
    assert exc.value.response['ResponseMetadata']['HTTPStatusCode'] == 404
    items = admin.get('/api/objects?bucket=cache-test').json()['items']
    assert items[0]['status'] == 'missing' and items[0]['checked_at']
    remote.fail_list = True
    assert admin.post('/api/remote/sync?bucket=cache-test').status_code == 503
    assert admin.get('/api/objects?bucket=cache-test').json()['items'] == items
    assert len(calls) == 4
