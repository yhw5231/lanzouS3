'use strict';
const $ = (id) => document.getElementById(id);
const pageSize = 50;
let csrf = '', config = {}, currentBucket = '', offset = 0;
let sessionGeneration = 0, filesRequest = 0, configRequest = 0;
let toastTimer, searchTimer, activeUpload, pendingDelete, bucketToDelete;
let uploadBusy = false, syncBusy = false;

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', '/assets/icons.svg#' + name);
  svg.append(use);
  return svg;
}

function toast(message, error = false) {
  const notice = $('toast');
  // Native modal dialogs place the rest of the document outside the top layer.
  (document.querySelector('dialog[open]') || document.body).append(notice);
  notice.textContent = message;
  notice.hidden = false;
  notice.classList.toggle('error-toast', error);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { notice.hidden = true; }, error ? 9000 : 3500);
}

for (const dialog of document.querySelectorAll('dialog')) {
  dialog.addEventListener('close', () => {
    if (dialog.contains($('toast'))) $('toast').hidden = true;
  });
}

async function api(path, options = {}) {
  const generation = sessionGeneration;
  const headers = { 'X-CSRF-Token': csrf };
  const { json, ...request } = options;
  if (json) {
    headers['Content-Type'] = 'application/json';
    request.body = JSON.stringify(json);
  }
  const response = await fetch('/api/' + path, { ...request, headers, credentials: 'same-origin' });
  const data = await response.json().catch(() => null);
  if (generation !== sessionGeneration) throw new Error('会话已变化，请重新操作');
  if (response.status === 401 && path !== 'login') showLogin();
  if (!data) throw new Error('服务返回了无法识别的响应');
  if (!response.ok) throw new Error(data.message || '请求失败，请检查输入参数');
  return data;
}

async function action(button, operation) {
  const generation = sessionGeneration;
  if (button.disabled) return;
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  try {
    await operation();
  } catch (error) {
    if (generation === sessionGeneration) toast(error.message, true);
  } finally {
    button.removeAttribute('aria-busy');
    button.disabled = false;
    if (config.buckets && ['sync-remote', 'pair-direct-client'].includes(button.id)) updateBucketSelection();
  }
}

function setPasswordVisibility(visible) {
  $('admin-password').type = visible ? 'text' : 'password';
  $('show-password').setAttribute('aria-pressed', String(visible));
  $('show-password').setAttribute('aria-label', visible ? '隐藏管理密码' : '显示管理密码');
  $('show-password').replaceChildren(icon(visible ? 'eye-off' : 'eye'));
}

function showLogin() {
  sessionGeneration++;
  filesRequest++;
  configRequest++;
  clearTimeout(searchTimer);
  activeUpload?.abort();
  csrf = currentBucket = '';
  config = {};
  uploadBusy = syncBusy = false;
  $('app-view').hidden = $('dashboard').hidden = $('toast').hidden = true;
  $('login-view').hidden = false;
  $('copy-endpoint').disabled = true;
  $('endpoint-label').textContent = '—';
  $('upload-progress').hidden = $('upload-result').hidden = true;
  $('sync-remote').querySelector('span').textContent = '核对网盘';
  for (const form of document.forms) form.reset();
  for (const id of ['gateway-link', 'direct-link', 'share-link', 'manifest-link', 'direct-token']) $(id).value = '';
  for (const id of ['file-rows', 'direct-client-list', 'upload-failures', 'direct-client-bucket']) $(id).replaceChildren();
  document.querySelectorAll('dialog[open]').forEach((dialog) => dialog.close());
  $('secret-key').type = 'password';
  $('reveal-secret').textContent = '显示';
  $('direct-token-panel').hidden = true;
  setPasswordVisibility(false);
}

async function enter() {
  $('login-view').hidden = true;
  $('app-view').hidden = false;
  $('config-error').hidden = true;
  $('sort').value = 'key';
  clearFilters();
  setPage('files');
  try {
    await loadConfig({ forms: 'all', refreshFiles: true });
  } catch (error) {
    if (!csrf) return;
    $('config-error').querySelector('span').textContent = '无法加载网关设置。' + error.message;
    $('config-error').hidden = false;
  }
}

function setPage(page) {
  const files = page === 'files';
  $('files-page').hidden = !files;
  $('settings-page').hidden = files;
  $('main-title').textContent = files ? '文件管理' : '连接设置';
  for (const button of document.querySelectorAll('[data-page]')) {
    if (button.dataset.page === page) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  if (!files && csrf) loadDirectClients().catch((error) => toast(error.message, true));
  window.scrollTo(0, 0);
}

function size(bytes) {
  if (!bytes) return '0 B';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return (bytes / 1024 ** i).toLocaleString('zh-CN', { maximumFractionDigits: i ? 2 : 0 }) + ' ' + units[i];
}

const dateTime = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
});
function formatTime(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '—' : dateTime.format(date);
}

async function loadConfig({ forms = '', selectBucket = '', refreshFiles = false } = {}) {
  const request = ++configRequest;
  const result = await api('config');
  if (request !== configRequest) return;
  config = result;
  const buckets = config.buckets;
  const previousBucket = currentBucket;
  currentBucket = buckets.find((b) => b.name === (selectBucket || currentBucket))?.name
    || buckets.find((b) => b.name === config.bucket)?.name || buckets[0]?.name || '';
  if (currentBucket !== previousBucket) clearFilters();
  $('bucket-select').replaceChildren();
  if (!buckets.length) $('bucket-select').add(new Option('暂无存储桶', ''));
  for (const bucket of buckets) {
    const option = new Option(bucket.name + (bucket.name === config.bucket ? '（默认）' : ''), bucket.name);
    option.title = `${bucket.objects} 个文件 · ${size(bucket.bytes)} · 目录 ID ${bucket.folder_id}`;
    $('bucket-select').add(option);
  }
  updateBucketSelection();
  $('bucket-count').textContent = buckets.length;
  $('stat-count').textContent = config.objects.toLocaleString('zh-CN');
  $('stat-size').textContent = size(config.bytes);
  $('endpoint-label').textContent = $('client-endpoint').textContent = config.endpoint;
  $('copy-endpoint').disabled = false;
  if (forms === 'all' || forms === 'gateway') {
    for (const [id, value] of Object.entries({
      bucket: config.bucket, 'folder-id': config.folder_id, 'max-size': config.max_size_mb,
      'chunk-size': config.chunk_size_mb, 'folder-file-limit': config.folder_file_limit, 'access-key': config.access_key,
    })) $(id).value = value;
  }
  if (forms === 'all' || forms === 'account') {
    $('username').value = config.username;
    $('user-agent').value = config.user_agent || '';
    $('password-status').textContent = config.password_saved
      ? '密码已加密保存，同一账号可留空。更换账号时需重新输入密码。' : '登录成功后才会更新账号配置。';
  }
  const health = config.account_health || {};
  const state = { connected: '已连接', expired: '登录失效', error: '检测失败' }[health.state]
    || (config.cookie_saved || config.password_saved ? '待检测' : '待配置');
  $('stat-connection').textContent = state;
  $('connection-detail').textContent = state + (health.error ? ' · ' + health.error
    : health.last_success_at ? ' · 最近成功连接 ' + formatTime(health.last_success_at) : '');
  $('account-health').textContent = (config.account_keepalive_interval
    ? `空闲约 ${Math.ceil(Math.max(60, config.account_keepalive_interval) / 60)} 分钟后检查会话。` : '自动保活已关闭。')
    + (config.password_saved ? '失效时尝试密码重登。' : '仅使用 Cookie 登录时，失效后需重新导入。');
  const database = { sqlite: 'SQLite', mysql: 'MySQL', postgresql: 'PostgreSQL' }[config.database_backend];
  $('storage-policy').textContent = database + ' 本地索引 · ' + (config.remote_sync_interval
    ? `自动核对间隔至少 ${Math.max(60, config.remote_sync_interval)} 秒` : '自动核对已关闭');
  $('cleanup-notice').hidden = !config.pending_cleanup;
  $('cleanup-text').textContent = `有 ${config.pending_cleanup} 个网盘文件等待清理。`;
  $('direct-policy').textContent = config.direct_upload_enabled ? 'SDK 直传已启用，文件内容不经过网关。'
    : 'SDK 直传已关闭。设置 DIRECT_UPLOAD_ENABLED=true 并重启后启用。';
  const picker = $('direct-client-bucket');
  const selected = picker.value;
  picker.replaceChildren(...buckets.map(({ name }) => new Option(name, name)));
  picker.value = buckets.some((b) => b.name === selected) ? selected : currentBucket;
  if (forms === 'all') $('dashboard').hidden = false;
  // A settings refresh can also discover that another client removed the selected bucket.
  if (refreshFiles || currentBucket !== previousBucket) return loadFiles();
}

function updateBucketSelection() {
  const bucket = config.buckets.find((item) => item.name === currentBucket);
  $('bucket-select').value = currentBucket;
  $('bucket-select').disabled = !bucket;
  $('bucket-detail').textContent = bucket
    ? `${bucket.objects} 个文件 · ${size(bucket.bytes)} · ${bucket.folders} 个网盘目录 · 主目录 ID ${bucket.folder_id}`
    : '按项目创建存储桶，每个桶使用独立的蓝奏云目录。';
  $('upload-button').disabled = !bucket || uploadBusy;
  $('delete-bucket').disabled = !bucket || bucket.objects > 0 || uploadBusy || syncBusy;
  $('delete-bucket').title = bucket?.objects ? '仅可删除空桶' : '删除空桶';
  $('sync-remote').disabled = !bucket || syncBusy || $('sync-remote').hasAttribute('aria-busy');
  const pair = $('pair-direct-client');
  pair.disabled = !config.direct_upload_enabled || !bucket || pair.hasAttribute('aria-busy');
  for (const id of ['search', 'status-filter', 'sort']) $(id).disabled = !bucket;
  const checked = bucket?.remote_checked_at;
  $('remote-sync-detail').textContent = !bucket ? '仅展示通过网关管理的文件' : (checked
    ? `最近核对 ${formatTime(checked)} · 缓存 ${bucket.cached_remote_files} 个网盘文件` : '尚未完成网盘核对')
    + (bucket.remote_sync_error ? ' · 核对失败，保留上次结果：' + bucket.remote_sync_error : '');
}

// Keep filtering and paging on the server, including the count shown in the footer.
function clearFilters() {
  clearTimeout(searchTimer);
  offset = 0;
  $('search').value = '';
  $('status-filter').value = 'all';
  $('reset-filters').hidden = true;
}

function emptyState(title, detail, label, onClick) {
  const panel = $('empty-state');
  panel.querySelector('h2').textContent = title;
  panel.querySelector('p').textContent = detail;
  $('empty-settings').textContent = label;
  $('empty-settings').onclick = onClick;
  panel.hidden = false;
}

function renderEmpty(filtered) {
  if (filtered) {
    emptyState('没有匹配的文件', '请检查对象路径前缀和网盘状态。', '清除筛选', resetFilters);
  } else if (currentBucket) {
    emptyState('当前桶还没有文件', '可在这里上传文件，也可以使用 S3 / OBS 客户端上传。', '选择文件', () => $('upload-button').click());
  } else if (config.cookie_saved || config.password_saved) {
    emptyState('创建第一个存储桶', '每个桶对应一组独立的蓝奏云目录。', '创建存储桶', openBucketDialog);
  } else {
    emptyState('先连接蓝奏云账号', '登录蓝奏云后，创建存储桶即可上传文件。', '配置连接', () => setPage('settings'));
  }
}

function fileRow(item, bucket) {
  const row = node('tr');
  const nameCell = node('td');
  const name = node('div', 'file-name');
  const picture = item.content_type.startsWith('image/') || /\.(jpe?g|gif|png|webp|svg)$/i.test(item.key);
  const archive = /\.(zip|rar|gz|tar|7z)$/i.test(item.key);
  const tile = node('span', 'tile ' + (picture ? 'purple' : archive ? 'amber' : 'blue'));
  tile.append(icon(picture ? 'picture' : archive ? 'box' : 'file'));
  const title = node('span', 'key-text');
  title.title = item.key;
  const type = item.content_type + (item.part_count > 1 ? ` · ${item.part_count} 个分卷` : '');
  title.append(node('span', 'key-title', item.key), node('span', 'key-subtitle', type));
  name.append(tile, title);
  nameCell.append(name);
  row.append(nameCell, node('td', '', size(item.size)), node('td', '', formatTime(item.modified)));

  const state = item.status === 'available' && !item.checked_at ? 'unchecked' : item.status;
  const labels = { available: '正常', unchecked: '待核对', suspect: '待复核', missing: '缺失 / 已移出' };
  const badge = node('span', 'object-status ' + state, labels[state]);
  const description = {
    available: '全部分卷已找到。', unchecked: '上传已完成，等待核对网盘。',
    suspect: '扫描未找到全部分卷，请再次核对网盘。', missing: '连续两次扫描未找到全部分卷，保留本地映射。',
  };
  badge.title = description[state] + (item.checked_at ? ' 核对时间 ' + formatTime(item.checked_at) : '');
  const status = node('td');
  status.append(badge);
  const actions = node('td');
  const link = node('button', 'text-button');
  link.append(icon('link'), node('span', '', '获取链接'));
  link.disabled = item.status !== 'available';
  link.addEventListener('click', () => getLink(item.key, link, bucket));
  const remove = node('button', 'icon-button delete');
  remove.title = '删除文件';
  remove.setAttribute('aria-label', '删除 ' + item.key);
  remove.append(icon('trash'));
  remove.addEventListener('click', () => {
    pendingDelete = { bucket, key: item.key };
    $('delete-key').textContent = bucket + '/' + item.key;
    $('delete-dialog').showModal();
  });
  actions.append(link, remove);
  row.append(status, actions);
  return row;
}

async function loadFiles() {
  clearTimeout(searchTimer);
  const request = ++filesRequest;
  const bucket = currentBucket;
  const prefix = $('search').value;
  const status = $('status-filter').value;
  const filtered = Boolean(prefix) || status !== 'all';
  const query = new URLSearchParams({ bucket, prefix, status, sort: $('sort').value, offset, limit: pageSize });
  $('reset-filters').hidden = !filtered;
  $('file-rows').replaceChildren();
  $('file-count').classList.remove('unfiltered-total');
  $('file-count').textContent = '正在加载…';
  $('pagination-label').textContent = '';
  $('empty-state').hidden = true;
  $('previous').disabled = $('next').disabled = true;
  try {
    const data = bucket ? await api('objects?' + query) : { items: [], total: 0 };
    if (request !== filesRequest || bucket !== currentBucket) return;
    const { items, total } = data;
    if (total && offset >= total) {
      offset = Math.floor((total - 1) / pageSize) * pageSize;
      return loadFiles();
    }
    if (!total) offset = 0;
    $('file-count').textContent = `${filtered ? '匹配' : '共'} ${total} 个文件`;
    $('file-rows').replaceChildren(...items.map((item) => fileRow(item, bucket)));
    $('file-count').classList.toggle('unfiltered-total', !filtered);
    if (!items.length) renderEmpty(filtered);
    $('pagination-label').textContent = total ? `${offset + 1}–${offset + items.length} / ${total}` : '暂无文件';
    $('previous').disabled = offset === 0;
    $('next').disabled = offset + pageSize >= total;
    return true;
  } catch (error) {
    if (request !== filesRequest || bucket !== currentBucket) return;
    $('file-count').textContent = '加载失败';
    emptyState('文件列表加载失败', error.message, '重新加载', () => $('refresh').click());
    return false;
  }
}

function resetFilters() {
  clearFilters();
  loadFiles();
}

$('reset-filters').addEventListener('click', resetFilters);
$('search').addEventListener('input', () => {
  filesRequest++;
  clearTimeout(searchTimer);
  offset = 0;
  searchTimer = setTimeout(loadFiles, 250);
});
for (const id of ['status-filter', 'sort']) {
  $(id).addEventListener('change', () => { offset = 0; loadFiles(); });
}
$('previous').addEventListener('click', () => { offset = Math.max(0, offset - pageSize); loadFiles(); });
$('next').addEventListener('click', () => { offset += pageSize; loadFiles(); });
$('bucket-select').addEventListener('change', () => {
  currentBucket = $('bucket-select').value;
  updateBucketSelection();
  resetFilters();
});

$('refresh').addEventListener('click', () => action($('refresh'), async () => {
  if (await loadConfig({ refreshFiles: true })) toast('列表已刷新');
}));
$('sync-remote').addEventListener('click', () => action($('sync-remote'), async () => {
  const bucket = currentBucket;
  const generation = sessionGeneration;
  syncBusy = true;
  updateBucketSelection();
  $('sync-remote').querySelector('span').textContent = '正在核对…';
  try {
    const result = await api('remote/sync?bucket=' + encodeURIComponent(bucket), { method: 'POST' });
    toast(`${bucket} 核对完成，${result.file_count} 个网盘文件，${result.suspect} 个待复核，${result.missing} 个缺失`,
      Boolean(result.suspect || result.missing));
  } finally {
    if (generation === sessionGeneration) {
      syncBusy = false;
      $('sync-remote').querySelector('span').textContent = '核对网盘';
      await loadConfig({ refreshFiles: true });
    }
  }
}));

async function copy(value) {
  try {
    await navigator.clipboard.writeText(value);
    toast('已复制到剪贴板');
  } catch {
    const input = node('textarea');
    input.value = value;
    (document.querySelector('dialog[open]') || document.body).append(input);
    try {
      input.select();
      if (!document.execCommand('copy')) throw new Error();
      toast('已复制到剪贴板');
    } catch {
      toast('复制失败，请手动选择并复制', true);
    } finally {
      input.remove();
    }
  }
}

async function getLink(key, button, bucket) {
  const label = button.querySelector('span');
  label.textContent = '解析中…';
  await action(button, async () => {
    const result = await api('objects/link?' + new URLSearchParams({ bucket, key }));
    if (!button.isConnected || $('files-page').hidden || document.querySelector('dialog[open]')) return;
    $('link-key').textContent = bucket + '/' + key;
    $('gateway-link').value = result.download_url;
    $('direct-link').value = result.url;
    $('single-links').hidden = result.split;
    $('manifest-link').value = result.manifest_url;
    $('link-note').textContent = result.note;
    $('download-mode').textContent = result.split ? '分卷下载清单 · 1 小时有效' : '直链跳转地址 · 1 小时有效';
    $('share-link').value = result.share_url + (result.password ? ' 密码：' + result.password : '');
    $('link-dialog').showModal();
  });
  label.textContent = '获取链接';
}

$('copy-endpoint').addEventListener('click', () => copy(config.endpoint));
$('close-dialog').addEventListener('click', () => $('link-dialog').close());
for (const button of document.querySelectorAll('.copy-link')) {
  button.addEventListener('click', () => copy($(button.dataset.target).value));
}
$('cancel-delete').addEventListener('click', () => $('delete-dialog').close());
$('confirm-delete').addEventListener('click', () => action($('confirm-delete'), async () => {
  await api('objects?' + new URLSearchParams(pendingDelete), { method: 'DELETE' });
  $('delete-dialog').close();
  await loadConfig({ refreshFiles: true });
  toast('文件已删除');
}));

// Upload sequentially to the selected bucket. A failed file does not discard the rest of the batch.
function upload(file, bucket) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    activeUpload = xhr;
    xhr.open('PUT', '/api/objects/upload?' + new URLSearchParams({ bucket, key: file.name }));
    xhr.setRequestHeader('X-CSRF-Token', csrf);
    xhr.setRequestHeader('Content-Type', file.type || 'application/octet-stream');
    xhr.upload.addEventListener('progress', (event) => {
      if (!event.lengthComputable || !event.total) return;
      const percent = Math.round(event.loaded / event.total * 100);
      $('progress').value = percent;
      $('upload-percent').textContent = percent === 100 ? '正在写入蓝奏云…' : percent + '%';
    });
    xhr.addEventListener('load', () => {
      if (xhr.status === 401) showLogin();
      let result;
      try { result = JSON.parse(xhr.responseText); } catch { result = {}; }
      if (xhr.status >= 200 && xhr.status < 300 && result.key === file.name) resolve();
      else reject(new Error(result.message || '上传失败，请刷新列表确认文件状态'));
    });
    xhr.addEventListener('error', () => reject(new Error('网络中断，上传失败')));
    xhr.addEventListener('abort', () => reject(new Error('上传已取消')));
    xhr.send(file);
  });
}

$('upload-button').addEventListener('click', () => $('file-picker').click());
$('close-result').addEventListener('click', () => { $('upload-result').hidden = true; });
$('file-picker').addEventListener('change', async () => {
  const files = [...$('file-picker').files];
  $('file-picker').value = '';
  if (uploadBusy || !files.length || !currentBucket) return;
  const bucket = currentBucket;
  const generation = sessionGeneration;
  const limit = config.max_size_mb;
  const failures = [];
  uploadBusy = true;
  updateBucketSelection();
  $('upload-result').hidden = true;
  $('upload-progress').hidden = false;
  for (const [index, file] of files.entries()) {
    $('upload-label').textContent = `上传到 ${bucket} · ${index + 1}/${files.length} · ${file.name}`;
    $('progress').value = 0;
    $('upload-percent').textContent = '0%';
    try {
      if (file.size > limit * 1024 * 1024) throw new Error(`超出 ${limit} MiB 上传上限`);
      await upload(file, bucket);
    } catch (error) {
      failures.push(node('li', '', `${file.name}：${error.message}`));
    }
    if (generation !== sessionGeneration) return;
  }
  activeUpload = null;
  uploadBusy = false;
  updateBucketSelection();
  $('upload-progress').hidden = true;
  if (failures.length) {
    $('upload-summary').textContent = `${bucket} · 成功 ${files.length - failures.length} 个，失败 ${failures.length} 个`;
    $('upload-failures').replaceChildren(...failures);
    $('upload-result').hidden = false;
  } else {
    toast(`已上传 ${files.length} 个文件到 ${bucket}`);
  }
  if (failures.length === files.length) return;
  try {
    if (bucket === currentBucket) offset = 0;
    await loadConfig({ refreshFiles: true });
  } catch (error) {
    toast(error.message, true);
  }
});

function openBucketDialog() {
  $('new-bucket-name').value = config.buckets.length ? '' : config.bucket;
  $('bucket-dialog').showModal();
  $('new-bucket-name').focus();
}

function onSubmit(form, operation) {
  $(form).addEventListener('submit', (event) => {
    event.preventDefault();
    const button = event.submitter || $(form).querySelector('button[type=submit]');
    action(button, operation);
  });
}

$('new-bucket').addEventListener('click', openBucketDialog);
$('cancel-bucket').addEventListener('click', () => $('bucket-dialog').close());
onSubmit('bucket-form', async () => {
  const name = $('new-bucket-name').value;
  if (config.buckets.some((bucket) => bucket.name === name)) throw new Error('存储桶已存在，请使用其他名称');
  const result = await api('buckets', { method: 'POST', json: { name } });
  $('bucket-dialog').close();
  await loadConfig({ selectBucket: result.name, refreshFiles: true });
  toast(`已创建存储桶 ${result.name}，蓝奏云目录 ID ${result.folder_id}`);
});
$('delete-bucket').addEventListener('click', () => {
  bucketToDelete = currentBucket;
  $('delete-bucket-name').textContent = bucketToDelete;
  $('delete-bucket-dialog').showModal();
});
$('cancel-delete-bucket').addEventListener('click', () => $('delete-bucket-dialog').close());
$('confirm-delete-bucket').addEventListener('click', () => action($('confirm-delete-bucket'), async () => {
  await api('buckets?name=' + encodeURIComponent(bucketToDelete), { method: 'DELETE' });
  $('delete-bucket-dialog').close();
  await loadConfig({ refreshFiles: true });
  toast('空桶及对应网盘目录已删除');
}));

// Account, gateway and client settings.
onSubmit('account-form', async () => {
  await api('account', { method: 'POST', json: {
    username: $('username').value, password: $('lanzou-password').value,
    cookie: $('cookie').value, user_agent: $('user-agent').value,
  } });
  $('lanzou-password').value = $('cookie').value = '';
  await loadConfig({ forms: 'account', refreshFiles: true });
  toast('蓝奏云登录成功');
});
$('check-connection').addEventListener('click', () => action($('check-connection'), async () => {
  try {
    await api('account/check', { method: 'POST' });
    await loadConfig();
    toast('蓝奏云连接正常');
  } catch (error) {
    $('stat-connection').textContent = '连接失败';
    $('connection-detail').textContent = '请检查账号配置或重新登录';
    throw error;
  }
}));
onSubmit('gateway-form', async () => {
  await api('config', { method: 'PUT', json: {
    bucket: $('bucket').value, folder_id: Number($('folder-id').value),
    max_size_mb: Number($('max-size').value), chunk_size_mb: Number($('chunk-size').value),
    folder_file_limit: Number($('folder-file-limit').value),
    access_key: $('access-key').value, secret_key: $('secret-key').value,
  } });
  $('secret-key').value = '';
  $('secret-key').type = 'password';
  $('reveal-secret').textContent = '显示';
  await loadConfig({ forms: 'gateway' });
  toast('网关设置已保存');
});
$('reveal-secret').addEventListener('click', () => action($('reveal-secret'), async () => {
  const field = $('secret-key');
  const show = field.type === 'password';
  if (show && !field.value) field.value = (await api('credentials')).secret_key;
  field.type = show ? 'text' : 'password';
  $('reveal-secret').textContent = show ? '隐藏' : '显示';
}));
$('cleanup').addEventListener('click', () => action($('cleanup'), async () => {
  const result = await api('cleanup', { method: 'POST' });
  await loadConfig();
  toast(result.pending ? '部分文件仍未清理，请检查蓝奏云连接' : '清理完成', !!result.pending);
}));

function clearDirectToken() {
  $('direct-token').value = '';
  $('direct-token-panel').hidden = true;
}
async function loadDirectClients() {
  const result = await api('direct-clients');
  $('direct-client-list').replaceChildren();
  for (const client of result.items) {
    const row = node('p', 'help');
    const expires = formatTime(client.expires * 1000);
    row.append(node('span', '', `${client.name} · ${client.bucket || '全部桶'} · 到期 ${expires}`));
    const revoke = node('button', 'text-button', '撤销');
    revoke.type = 'button';
    revoke.addEventListener('click', () => action(revoke, async () => {
      await api('direct-clients/' + encodeURIComponent(client.id), { method: 'DELETE' });
      clearDirectToken();
      await loadDirectClients();
      toast('网关直传凭证已撤销，已下发 Cookie 仍由蓝奏云控制有效期');
    }));
    row.append(revoke);
    $('direct-client-list').append(row);
  }
}
onSubmit('direct-client-form', async () => {
  const result = await api('direct-clients', { method: 'POST', json: {
    name: $('direct-client-name').value, bucket: $('direct-client-bucket').value,
    days: Number($('direct-client-days').value),
  } });
  $('direct-token').value = result.token;
  $('direct-token-panel').hidden = false;
  await loadDirectClients();
  toast('直传凭证已配发，请复制到可信客户端');
});
$('copy-direct-token').addEventListener('click', () => copy($('direct-token').value));
$('clear-direct-token').addEventListener('click', clearDirectToken);

for (const button of document.querySelectorAll('[data-page]')) {
  button.addEventListener('click', () => setPage(button.dataset.page));
}
$('go-settings').addEventListener('click', () => setPage('settings'));
$('retry-config').addEventListener('click', () => action($('retry-config'), enter));
$('show-password').addEventListener('click', () => setPasswordVisibility($('admin-password').type === 'password'));
onSubmit('login-form', async () => {
  $('login-error').textContent = '';
  try {
    const result = await api('login', { method: 'POST', json: { password: $('admin-password').value } });
    csrf = result.csrf;
    $('admin-password').value = '';
    setPasswordVisibility(false);
    await enter();
  } catch (error) {
    $('login-error').textContent = error.message;
  }
});
$('logout').addEventListener('click', () => action($('logout'), async () => {
  await api('logout', { method: 'POST' });
  showLogin();
}));

(async () => {
  try {
    const result = await api('session');
    csrf = result.csrf;
    await enter();
  } catch {
    showLogin();
  }
})();
