'use strict';
const $ = (id) => document.getElementById(id);
let csrf = '', config = {}, offset = 0, total = 0, uploadBusy = false, deleteKey = '', currentBucket = '';
let filesRequest = 0, deleteObjectBucket = '', bucketToDelete = '';
let activeUpload = null, sessionGeneration = 0;
let syncBusy = false;
const pageSize = 50;
let toastTimer, searchTimer;
function toast(message, error = false) {
  $('toast').textContent = message; $('toast').hidden = false;
  $('toast').classList.toggle('error-toast', error);
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { $('toast').hidden = true; }, error ? 9000 : 3500);
}
async function api(path, options = {}) {
  const generation = sessionGeneration;
  const headers = { 'X-CSRF-Token': csrf, ...options.headers };
  if (options.json) { headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(options.json); delete options.json; }
  const response = await fetch('/api/' + path, { ...options, headers, credentials: 'same-origin' });
  let data; try { data = await response.json(); } catch { throw new Error('服务返回了无法识别的响应'); }
  if (generation !== sessionGeneration) throw new Error('会话已变化，请重新操作');
  if (response.status === 401 && path !== 'login') showLogin();
  if (!response.ok) throw new Error(typeof data.message === 'string' ? data.message : '请求失败，请检查输入参数');
  return data;
}
function showLogin() {
  sessionGeneration++; filesRequest++; activeUpload?.abort();
  csrf = ''; $('app-view').hidden = true; $('login-view').hidden = false;
  for (const id of ['lanzou-password', 'cookie', 'gateway-link', 'direct-link', 'share-link', 'manifest-link']) $(id).value = '';
  document.querySelectorAll('dialog[open]').forEach((dialog) => dialog.close());
  $('secret-key').value = ''; $('secret-key').type = 'password'; $('reveal-secret').textContent = '显示';
  $('direct-token').value = ''; $('direct-token-panel').hidden = true; $('direct-client-list').replaceChildren();
}
async function enter() {
  $('login-view').hidden = true; $('app-view').hidden = false;
  offset = 0; $('search').value = ''; setPage('files');
  try { await loadConfig('all'); await loadFiles(); } catch (error) { toast(error.message, true); }
}
function size(bytes) {
  if (!bytes) return '0 B'; const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return (bytes / 1024 ** i).toLocaleString('zh-CN', { maximumFractionDigits: i ? 2 : 0 }) + ' ' + units[i];
}
async function loadConfig(forms = '') {
  config = await api('config');
  const previous = currentBucket;
  currentBucket = config.buckets.some((b) => b.name === previous) ? previous : (config.buckets.find((b) => b.name === config.bucket)?.name || config.buckets[0]?.name || config.bucket);
  if (previous !== currentBucket) { offset = 0; $('search').value = ''; }
  $('bucket-select').replaceChildren();
  if (!config.buckets.length) { const option = node('option', '', '尚未创建存储桶'); option.value = ''; $('bucket-select').append(option); }
  for (const bucket of config.buckets) { const option = node('option', '', bucket.name + ' · ' + bucket.objects + ' 个文件 · ' + size(bucket.bytes) + (bucket.name === config.bucket ? '（默认）' : '')); option.value = bucket.name; option.title = '蓝奏云目录 ID：' + bucket.folder_id; $('bucket-select').append(option); }
  updateBucketSelection();
  $('stat-count').textContent = config.objects.toLocaleString('zh-CN'); $('stat-size').textContent = size(config.bytes);
  $('endpoint-label').textContent = config.endpoint; $('client-endpoint').textContent = config.endpoint;
  if (forms === 'all' || forms === 'gateway') {
    $('bucket').value = config.bucket; $('folder-id').value = config.folder_id; $('max-size').value = config.max_size_mb;
    $('chunk-size').value = config.chunk_size_mb; $('folder-file-limit').value = config.folder_file_limit;
    $('access-key').value = config.access_key;
  }
  if (forms === 'all' || forms === 'account') {
    $('username').value = config.username; $('user-agent').value = config.user_agent || '';
    $('password-status').textContent = config.password_saved ? '密码已加密保存，同一账号留空可重新登录；更换账号时需重新输入密码。' : '保存后立即尝试登录，登录成功才会更新配置。';
  }
  const health = config.account_health || {};
  $('stat-connection').textContent = ({ connected: '已连接', expired: '登录失效', error: '检测失败' })[health.state] || (config.cookie_saved || config.password_saved ? '待检测' : '待配置');
  $('connection-detail').textContent = health.error || (health.last_success_at ? '最近成功：' + new Date(health.last_success_at).toLocaleString('zh-CN', { hour12: false }) : config.username || '前往设置连接账号');
  $('account-health').textContent = (config.account_keepalive_interval ? '空闲约 ' + Math.ceil(Math.max(60, config.account_keepalive_interval) / 60) + ' 分钟后检查会话' : '自动保活已关闭') + (config.password_saved ? '；失效时尝试密码重登。' : '；仅 Cookie 登录失效后需重新导入。') + (health.error ? ' 最近失败：' + health.error : '');
  $('storage-policy').textContent = '索引数据库：' + ({ sqlite: 'SQLite', mysql: 'MySQL', postgresql: 'PostgreSQL' })[config.database_backend] + ' · ' + (config.remote_sync_interval ? '自动核对间隔至少 ' + Math.max(60, config.remote_sync_interval) + ' 秒' : '自动核对已关闭，点击「核对网盘」时检查文件');
  $('cleanup-notice').hidden = !config.pending_cleanup; $('cleanup-text').textContent = '有 ' + config.pending_cleanup + ' 个网盘文件等待清理。';
  $('direct-policy').textContent = config.direct_upload_enabled ? 'SDK 直传已启用，文件内容不经过网关。' : 'SDK 直传已关闭。设置 DIRECT_UPLOAD_ENABLED=true 并重启后启用。';
  $('pair-direct-client').disabled = !config.direct_upload_enabled || !config.buckets.length;
  const selectedDirectBucket = $('direct-client-bucket').value;
  $('direct-client-bucket').replaceChildren();
  for (const bucket of config.buckets) { const option = node('option', '', bucket.name); option.value = bucket.name; $('direct-client-bucket').append(option); }
  if (config.buckets.some((b) => b.name === selectedDirectBucket)) $('direct-client-bucket').value = selectedDirectBucket;
  if (forms === 'all') await loadDirectClients();
}
async function loadDirectClients() {
  const result = await api('direct-clients'); $('direct-client-list').replaceChildren();
  for (const client of result.items) {
    const row = node('p', 'help'); row.append(node('span', '', client.name + ' · ' + (client.bucket || '全部桶') + ' · 到期 ' + new Date(client.expires * 1000).toLocaleString('zh-CN') + ' '));
    const revoke = node('button', 'text-button', '撤销'); revoke.type = 'button';
    revoke.addEventListener('click', () => action(revoke, async () => { await api('direct-clients/' + encodeURIComponent(client.id), { method: 'DELETE' }); $('direct-token').value = ''; $('direct-token-panel').hidden = true; await loadDirectClients(); toast('网关直传凭证已撤销；已下发 Cookie 仍由蓝奏云控制有效期'); }));
    row.append(revoke); $('direct-client-list').append(row);
  }
}
$('direct-client-form').addEventListener('submit', (event) => { event.preventDefault(); action(event.submitter, async () => {
  const result = await api('direct-clients', { method: 'POST', json: { name: $('direct-client-name').value, bucket: $('direct-client-bucket').value, days: Number($('direct-client-days').value) } });
  $('direct-token').value = result.token; $('direct-token-panel').hidden = false; await loadDirectClients(); toast('直传凭证已配发，请复制到可信客户端');
}); });
$('copy-direct-token').addEventListener('click', () => copy($('direct-token').value));
$('clear-direct-token').addEventListener('click', () => { $('direct-token').value = ''; $('direct-token-panel').hidden = true; });
function updateBucketSelection() {
  const bucket = config.buckets.find((item) => item.name === currentBucket);
  $('bucket-count').textContent = config.buckets.length + ' 个';
  $('bucket-select').value = bucket ? currentBucket : ''; $('bucket-select').disabled = !config.buckets.length;
  $('bucket-badge').textContent = bucket ? currentBucket : '未选择存储桶';
  $('bucket-detail').textContent = bucket ? bucket.objects + ' 个文件 · ' + size(bucket.bytes) + ' · ' + bucket.folders + ' 个网盘目录 · 主目录 ID：' + bucket.folder_id + (bucket.name === config.bucket ? ' · 默认桶' : '') : '按项目创建多个桶，客户端使用各自的桶名。';
  $('upload-button').disabled = !bucket || uploadBusy; $('delete-bucket').disabled = !bucket;
  $('sync-remote').disabled = !bucket || syncBusy;
  const checked = bucket?.remote_checked_at;
  $('remote-sync-detail').textContent = bucket ? (checked ? '最近核对：' + new Date(checked).toLocaleString('zh-CN', { hour12: false }) + ' · 缓存 ' + bucket.cached_remote_files + ' 个网盘文件' : '尚未完成网盘核对') + (bucket.remote_sync_error ? ' · 核对失败，保留上次结果：' + bucket.remote_sync_error : '') : '创建存储桶后可核对网盘';
}
function setPage(page) {
  const files = page === 'files'; $('files-page').hidden = !files; $('settings-page').hidden = files;
  $('page-title').textContent = $('main-title').textContent = files ? '文件管理' : '连接设置';
  $('main-description').textContent = files ? '通过统一接口，管理存放在蓝奏云中的对象。' : '连接你的蓝奏云账号，配置客户端访问方式。';
  $('go-settings').hidden = !files;
  document.querySelectorAll('[data-page]').forEach((button) => button.classList.toggle('active', button.dataset.page === page));
}
function node(tag, className, text) { const el = document.createElement(tag); if (className) el.className = className; if (text !== undefined) el.textContent = text; return el; }
async function loadFiles() {
  const request = ++filesRequest, bucket = currentBucket, prefix = $('search').value, start = offset;
  $('file-rows').replaceChildren(); $('file-count').textContent = '正在加载…'; $('empty-state').hidden = true;
  $('previous').disabled = $('next').disabled = true;
  const data = config.buckets.length ? await api('objects?bucket=' + encodeURIComponent(bucket) + '&prefix=' + encodeURIComponent(prefix) + '&offset=' + start + '&limit=' + pageSize) : { items: [], total: 0 };
  if (request !== filesRequest || bucket !== currentBucket || prefix !== $('search').value || start !== offset) return;
  if (data.total && start >= data.total) { offset = Math.floor((data.total - 1) / pageSize) * pageSize; return loadFiles(); }
  total = data.total; $('file-count').textContent = '共 ' + total + ' 个对象'; $('file-rows').replaceChildren();
  $('empty-state').hidden = data.items.length > 0;
  if (!data.items.length) {
    $('empty-state').querySelector('h3').textContent = prefix ? '没有匹配的文件' : config.buckets.length ? '当前桶还没有文件' : '为项目创建第一个桶';
    $('empty-state').querySelector('p').textContent = prefix ? '试试其他对象路径前缀。' : config.buckets.length ? '上传文件将保存到 ' + bucket + '，也可以使用 S3 / OBS 客户端上传。' : '连接蓝奏云账号后，为不同项目分别创建存储桶，再上传文件。';
    $('empty-settings').hidden = Boolean(prefix) || Boolean(config.buckets.length);
    $('empty-settings').textContent = config.cookie_saved || config.password_saved ? '创建存储桶 →' : '配置连接 →';
  }
  for (const item of data.items) {
    const row = node('tr'), nameCell = node('td'), name = node('div', 'file-name');
    name.append(node('span', 'file-icon', '▤'));
    const title = node('span', 'key-text', item.key); title.title = item.key;
    title.append(node('span', 'key-subtitle', item.content_type + (item.part_count > 1 ? ' · ' + item.part_count + ' 个分卷' : ''))); name.append(title); nameCell.append(name);
    row.append(nameCell, node('td', '', size(item.size)), node('td', '', new Date(item.modified).toLocaleString('zh-CN', { hour12: false })));
    const state = item.status || 'available', stateCell = node('td');
    const badge = node('span', 'object-status ' + state, state === 'missing' ? '缺失 / 已移出' : state === 'suspect' ? '待复核' : item.checked_at ? '正常' : '待核对');
    badge.title = state === 'missing' ? '连续两次完整扫描未找到全部分卷，保留本地映射，重新出现后自动恢复。' : state === 'suspect' ? '一次完整扫描未找到全部分卷，请再次核对网盘。' : '客户端对象路径与蓝奏云物理文件的映射保存在本地数据库。';
    stateCell.append(badge, node('span', 'key-subtitle', item.checked_at ? new Date(item.checked_at).toLocaleString('zh-CN', { hour12: false }) : '上传已完成，等待远端核对')); row.append(stateCell);
    const actions = node('td');
    const link = node('button', '', '获取链接 ↗'); link.addEventListener('click', () => getLink(item.key, link, bucket));
    link.disabled = state !== 'available';
    const remove = node('button', 'delete', '删除'); remove.addEventListener('click', () => { deleteKey = item.key; deleteObjectBucket = bucket; $('delete-key').textContent = bucket + '/' + item.key; $('delete-dialog').showModal(); });
    actions.append(link, remove); row.append(actions); $('file-rows').append(row);
  }
  $('pagination-label').textContent = total ? (offset + 1) + '–' + Math.min(offset + data.items.length, total) + ' / ' + total : '暂无文件';
  $('previous').disabled = offset === 0; $('next').disabled = offset + pageSize >= total;
}
async function copy(value) {
  try { await navigator.clipboard.writeText(value); toast('已复制到剪贴板'); }
  catch { const input = node('textarea'); input.value = value; document.body.append(input); input.select(); const ok = document.execCommand('copy'); input.remove(); toast(ok ? '已复制到剪贴板' : '请手动选择链接并复制', !ok); }
}
async function getLink(key, button, bucket) {
  button.disabled = true; button.textContent = '正在解析…';
  try { const result = await api('objects/link?bucket=' + encodeURIComponent(bucket) + '&key=' + encodeURIComponent(key));
    $('link-key').textContent = bucket + '/' + key; $('gateway-link').value = result.download_url; $('direct-link').value = result.url;
    $('single-links').hidden = result.split; $('manifest-link').value = result.manifest_url; $('link-note').textContent = result.note;
    $('download-mode').textContent = result.split ? '分卷下载清单 · 1 小时有效' : '直链跳转地址 · 1 小时有效';
    $('share-link').value = result.share_url + (result.password ? ' 密码：' + result.password : ''); $('link-dialog').showModal();
  } catch (error) { toast(error.message, true); } finally { button.disabled = false; button.textContent = '获取链接 ↗'; }
}
async function action(button, operation) {
  button.disabled = true; try { await operation(); } catch (error) { toast(error.message, true); } finally { button.disabled = false; if (config.buckets) updateBucketSelection(); }
}
$('login-form').addEventListener('submit', async (event) => {
  event.preventDefault(); $('login-error').textContent = '';
  const button = event.submitter; button.disabled = true;
  try { const result = await api('login', { method: 'POST', json: { password: $('admin-password').value } }); csrf = result.csrf; $('admin-password').value = ''; await enter(); }
  catch (error) { $('login-error').textContent = error.message; } finally { button.disabled = false; }
});
$('logout').addEventListener('click', () => action($('logout'), async () => { await api('logout', { method: 'POST' }); showLogin(); }));
document.querySelectorAll('[data-page]').forEach((button) => button.addEventListener('click', () => setPage(button.dataset.page)));
$('go-settings').addEventListener('click', () => setPage('settings'));
$('empty-settings').addEventListener('click', () => { if (!config.buckets.length && (config.cookie_saved || config.password_saved)) openBucketDialog(); else setPage('settings'); });
$('copy-endpoint').addEventListener('click', () => copy(config.endpoint));
$('refresh').addEventListener('click', () => action($('refresh'), async () => { await loadConfig(); await loadFiles(); toast('列表已刷新'); }));
$('sync-remote').addEventListener('click', () => action($('sync-remote'), async () => {
  const bucket = currentBucket; syncBusy = true; $('sync-remote').textContent = '正在核对…';
  try {
    const result = await api('remote/sync?bucket=' + encodeURIComponent(bucket), { method: 'POST' });
    toast(bucket + ' 核对完成：' + result.file_count + ' 个网盘文件，' + result.suspect + ' 个待复核，' + result.missing + ' 个缺失', Boolean(result.suspect || result.missing));
  } finally {
    syncBusy = false; $('sync-remote').textContent = '核对网盘'; await loadConfig(); await loadFiles();
  }
}));
$('search').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => { offset = 0; loadFiles().catch((error) => toast(error.message, true)); }, 250); });
$('previous').addEventListener('click', () => { offset = Math.max(0, offset - pageSize); loadFiles().catch((error) => toast(error.message, true)); });
$('next').addEventListener('click', () => { offset += pageSize; loadFiles().catch((error) => toast(error.message, true)); });
$('account-form').addEventListener('submit', (event) => { event.preventDefault(); action(event.submitter, async () => {
  await api('account', { method: 'POST', json: { username: $('username').value, password: $('lanzou-password').value, cookie: $('cookie').value, user_agent: $('user-agent').value } });
  $('lanzou-password').value = ''; $('cookie').value = ''; await loadConfig('account'); $('stat-connection').textContent = '已连接'; toast('蓝奏云登录成功');
}); });
$('check-connection').addEventListener('click', () => action($('check-connection'), async () => {
  try { await api('account/check', { method: 'POST' }); await loadConfig(); toast('蓝奏云连接正常'); }
  catch (error) { $('stat-connection').textContent = '连接失败'; $('connection-detail').textContent = '请检查账号配置或重新登录'; throw error; }
}));
$('gateway-form').addEventListener('submit', (event) => { event.preventDefault(); action(event.submitter, async () => {
  await api('config', { method: 'PUT', json: { bucket: $('bucket').value, folder_id: Number($('folder-id').value), max_size_mb: Number($('max-size').value), chunk_size_mb: Number($('chunk-size').value), folder_file_limit: Number($('folder-file-limit').value), access_key: $('access-key').value, secret_key: $('secret-key').value } });
  $('secret-key').value = ''; $('secret-key').type = 'password'; $('reveal-secret').textContent = '显示'; await loadConfig('gateway'); toast('网关设置已保存');
}); });
$('reveal-secret').addEventListener('click', () => action($('reveal-secret'), async () => {
  if ($('secret-key').type === 'text') { $('secret-key').type = 'password'; $('reveal-secret').textContent = '显示'; return; }
  if (!$('secret-key').value) $('secret-key').value = (await api('credentials')).secret_key;
  $('secret-key').type = 'text'; $('reveal-secret').textContent = '隐藏';
}));
$('close-dialog').addEventListener('click', () => $('link-dialog').close());
document.querySelectorAll('.copy-link').forEach((button) => button.addEventListener('click', () => copy($(button.dataset.target).value)));
$('cancel-delete').addEventListener('click', () => $('delete-dialog').close());
$('confirm-delete').addEventListener('click', () => action($('confirm-delete'), async () => {
  await api('objects?bucket=' + encodeURIComponent(deleteObjectBucket) + '&key=' + encodeURIComponent(deleteKey), { method: 'DELETE' }); $('delete-dialog').close();
  if (offset >= total - 1) offset = Math.max(0, offset - pageSize); await loadFiles(); await loadConfig(); toast('文件已删除');
}));
$('cleanup').addEventListener('click', () => action($('cleanup'), async () => { const result = await api('cleanup', { method: 'POST' }); await loadConfig(); toast(result.pending ? '部分文件仍未清理，请检查蓝奏云连接' : '清理完成', !!result.pending); }));
$('upload-button').addEventListener('click', () => { if (!uploadBusy) $('file-picker').click(); });
function upload(file, bucket) { return new Promise((resolve, reject) => {
  const xhr = new XMLHttpRequest(); activeUpload = xhr; xhr.open('PUT', '/api/objects/upload?bucket=' + encodeURIComponent(bucket) + '&key=' + encodeURIComponent(file.name));
  xhr.setRequestHeader('X-CSRF-Token', csrf); xhr.setRequestHeader('Content-Type', file.type || 'application/octet-stream');
  xhr.upload.addEventListener('progress', (event) => { if (event.lengthComputable) {
    const percent = Math.round(event.loaded / event.total * 100); $('progress').value = percent;
    $('upload-percent').textContent = percent === 100 ? '正在写入蓝奏云…' : percent + '%';
  } });
  xhr.addEventListener('load', () => { let result; try { result = JSON.parse(xhr.responseText); } catch { result = {}; }
    if (xhr.status >= 200 && xhr.status < 300) resolve(result); else { if (xhr.status === 401) showLogin(); reject(new Error(result.message || '上传失败')); }
  }); xhr.addEventListener('error', () => reject(new Error('网络中断，上传失败'))); xhr.addEventListener('abort', () => reject(new Error('上传已取消'))); xhr.send(file);
}); }
$('file-picker').addEventListener('change', async () => {
  if (uploadBusy) return; const files = [...$('file-picker').files]; if (!files.length) return;
  const uploadBucket = currentBucket;
  uploadBusy = true; $('upload-button').disabled = true; $('upload-progress').hidden = false; let completed = 0;
  try { for (const file of files) {
    if (file.size > config.max_size_mb * 1024 * 1024) throw new Error(file.name + ' 超出 ' + config.max_size_mb + ' MiB 上传上限');
    $('upload-label').textContent = '上传到 ' + uploadBucket + '：' + file.name + '（' + (completed + 1) + '/' + files.length + '）'; $('progress').value = 0;
    await upload(file, uploadBucket); completed++;
  } toast('已上传 ' + completed + ' 个文件'); }
  catch (error) { toast(error.message + (completed ? '；已完成 ' + completed + ' 个文件' : ''), true); }
  finally { activeUpload = null; uploadBusy = false; updateBucketSelection(); $('upload-progress').hidden = true; $('file-picker').value = ''; offset = 0;
    try { if (csrf) { await loadConfig(); await loadFiles(); } } catch (error) { toast(error.message, true); }
  }
});
$('bucket-select').addEventListener('change', () => { currentBucket = $('bucket-select').value; updateBucketSelection(); offset = 0; $('search').value = ''; loadFiles().catch((error) => toast(error.message, true)); });
function openBucketDialog() { $('new-bucket-name').value = config.buckets.length ? '' : config.bucket; $('bucket-dialog').showModal(); $('new-bucket-name').focus(); }
$('new-bucket').addEventListener('click', openBucketDialog);
$('cancel-bucket').addEventListener('click', () => $('bucket-dialog').close());
$('bucket-form').addEventListener('submit', (event) => { event.preventDefault(); action(event.submitter, async () => {
  const result = await api('buckets', { method: 'POST', json: { name: $('new-bucket-name').value } }); currentBucket = result.name;
  $('bucket-dialog').close(); await loadConfig(); offset = 0; $('search').value = ''; await loadFiles(); toast('存储桶已创建，对应蓝奏云目录 ID：' + result.folder_id);
}); });
$('delete-bucket').addEventListener('click', () => { bucketToDelete = currentBucket; $('delete-bucket-name').textContent = bucketToDelete; $('delete-bucket-dialog').showModal(); });
$('cancel-delete-bucket').addEventListener('click', () => $('delete-bucket-dialog').close());
$('confirm-delete-bucket').addEventListener('click', () => action($('confirm-delete-bucket'), async () => {
  await api('buckets?name=' + encodeURIComponent(bucketToDelete), { method: 'DELETE' }); $('delete-bucket-dialog').close();
  currentBucket = ''; await loadConfig(); offset = 0; $('search').value = ''; await loadFiles(); toast('空桶及对应网盘目录已删除');
}));
(async () => { try { const result = await api('session'); csrf = result.csrf; await enter(); } catch { showLogin(); } })();
