'use strict';

const byId = (id) => document.getElementById(id);
const fragment = location.hash.slice(1);
if (fragment) {
  sessionStorage.setItem('sounder-session', fragment);
  history.replaceState(null, '', location.pathname);
}
const session = sessionStorage.getItem('sounder-session');
const form = byId('settings');
const secretFlags = {music_token: 'music_configured', voice_token: 'voice_configured', hub_key: 'hub_configured',
  openai_key: 'openai_configured', deepseek_key: 'deepseek_configured'};
const secrets = Object.keys(secretFlags);
const hubFields = ['hub_voice_model', 'hub_music_model'];
let hubModels = [];
const roomFields = ['dynamic_voice_trigger_channel_id', 'dynamic_voice_category_id', 'dynamic_voice_name_template'];
const promptFields = ['i401_prompt', 'u2501_prompt'];
let loaded = false;
let busy = false;
let runtime;
let edited = false;
let guilds = [];
let activeTrigger = null;
let savedTrigger = '';
let promptDefaults = {};

function notify(text, error = false) {
  byId('message').textContent = text;
  byId('message').dataset.error = error;
}

async function api(path, body) {
  const options = {headers: {Authorization: `Bearer ${session}`}, cache: 'no-store'};
  if (body !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 401) lock();
  const value = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(value.error || '本機操作失敗。');
  return value;
}

function lock() {
  loaded = false;
  sessionStorage.removeItem('sounder-session');
  for (const id of [...secrets, 'gemini']) byId(id).value = '';
  byId('dashboard').hidden = true;
  byId('locked').hidden = false;
}

function viewSettings(value) {
  byId('tts').value = value.tts;
  byId('hub_url').value = value.hub_url;
  renderHubModels(value);
  byId('panel_port').value = value.panel_port;
  byId('cookies_file').value = value.cookies_file;
  byId('cookie-state').textContent = value.cookies_file ? '已指定 Cookie' : '未登入';
  for (const id of roomFields) byId(id).value = value[id];
  savedTrigger = value.dynamic_voice_trigger_channel_id;
  updateChoices();
  updateRoomState();
  byId('ai').checked = value.ai;
  byId('u2501_ai').checked = value.u2501_ai;
  promptDefaults = value.prompt_defaults;
  for (const id of promptFields) byId(id).value = value[id] || promptDefaults[id];
  byId('key-count').textContent = value.gemini_count ? `已儲存 ${value.gemini_count} 組` : '';
  byId('clear-gemini').disabled = value.gemini_count === 0;
  for (const [id, flag] of Object.entries(secretFlags)) {
    byId(id).value = '';
    byId(id).placeholder = value[flag] ? '已儲存，留空保留' : '';
  }
  for (const button of document.querySelectorAll('[data-clear-ai-key]')) {
    button.disabled = !value[secretFlags[button.dataset.clearAiKey]];
  }
  byId('gemini').value = '';
  showFields();
}

function showFields() {
  byId('hub-fields').hidden = byId('hub-actions').hidden = byId('tts').value !== 'hub';
  byId('ai-fields').hidden = !byId('ai').checked;
}

function selectedHubModels() {
  return Object.fromEntries(hubFields.map(id => [id, byId(id).value]));
}

function renderHubModels(selected) {
  for (const id of hubFields) {
    const select = byId(id);
    const saved = selected[id] || '';
    select.replaceChildren(new Option('沿用原本聲線', ''));
    for (const model of hubModels) {
      const option = new Option(model.name + (model.online ? '' : '（離線）'), model.id);
      option.disabled = !model.online;
      select.add(option);
    }
    if (saved && !hubModels.some(model => model.id === saved)) {
      const option = new Option(`已選擇：${saved}（未確認）`, saved);
      option.disabled = true;
      select.add(option);
    }
    select.value = saved;
  }
}

function hubNotice(text, error = false) {
  const status = byId('hub-status');
  status.textContent = text;
  status.dataset.error = error;
}

function updateControls(value) {
  runtime = value;
  const state = value.state;
  const active = ['starting', 'ready', 'stopping'].includes(state);
  const updating = ['installing', 'restarting'].includes(value.update_install);
  const intentBot = state === 'failed' && value.error?.code === 'message_content_intent'
    ? {music: '音樂／管理 Bot', voice: '語音服務 Bot'}[value.error.bot]
    : null;
  byId('state').dataset.state = state;
  byId('state').textContent = {stopped: '未啟動', starting: '啟動中', ready: '雙 Bot 已就緒', stopping: '關閉中',
    failed: intentBot ? '啟動失敗' : '啟動失敗 · 請查看 logs/bot.log'}[state];
  byId('intent-help').hidden = !intentBot;
  byId('intent-title').textContent = intentBot ? `${intentBot} 未開啟 Message Content Intent` : '';
  form.inert = updating;
  byId('start').disabled = busy || active || updating || !loaded;
  byId('verify-hub').disabled = busy || updating || !loaded;
  byId('stop').disabled = busy || !active || state === 'stopping';
  const ready = value.panel_url && state === 'ready';
  byId('operations').hidden = !ready;
  if (ready) byId('operations').href = value.panel_url;
  byId('read-channels').disabled = busy || !ready;
  if (!ready) {
    activeTrigger = null;
    guilds = [];
    byId('channel-picker').hidden = true;
  }
  updateRoomState();
  if (value.release) {
    const update = value.release;
    const label = {checking: '正在檢查更新', available: `新版 ${update.latest} 可下載`,
      current: '已是最新版本', unpublished: '尚無公開版本', unavailable: '暫時無法檢查更新'}[update.state];
    const canInstall = Boolean(value.can_install_updates && update.state === 'available');
    const installLabel = {installing: '正在下載並驗證更新', restarting: '正在重新啟動設定台',
      failed: '未能安裝更新，仍使用目前版本'}[value.update_install];
    const constraint = canInstall && !updating
      ? active ? '，請先停止 Bot' : value.bge === 'installing' ? '，請等本機模型安裝完成' : ''
      : '';
    byId('release-status').textContent = `v${update.version} · ${installLabel || label}${constraint}`;
    byId('check-update').disabled = busy || updating || update.state === 'checking' || !loaded;
    byId('install-update').hidden = !canInstall;
    byId('install-update').disabled = busy || updating || active || value.bge === 'installing';
    byId('release-link').hidden = update.state !== 'available';
    if (update.state === 'available') byId('release-link').href = update.url;
  }
  byId('model-state').textContent = {available: '未安裝', installing: '下載中', installed: '已安裝', failed: '安裝失敗'}[value.bge];
  byId('install').disabled = busy || active || updating || ['installing', 'installed'].includes(value.bge);
}

function input() {
  const data = {tts: byId('tts').value, hub_url: byId('hub_url').value.trim(),
    ai: byId('ai').checked, panel_port: Number(byId('panel_port').value), ...selectedHubModels()};
  data.cookies_file = byId('cookies_file').value.trim();
  data.u2501_ai = byId('u2501_ai').checked;
  for (const id of promptFields) {
    const prompt = byId(id).value.trim();
    data[id] = prompt === promptDefaults[id] ? '' : prompt;
  }
  for (const id of roomFields) data[id] = byId(id).value.trim();
  for (const id of secrets) {
    if (byId(id).value.trim()) data[id] = byId(id).value.trim();
  }
  const keys = byId('gemini').value.trim();
  if (keys) data.gemini = keys.split(/\r?\n/).map((key) => key.trim()).filter(Boolean);
  return data;
}

async function perform(action) {
  if (busy || !loaded) return;
  busy = true;
  if (runtime) updateControls(runtime);
  try { await action(); }
  catch (error) { notify(error.message, true); }
  finally {
    busy = false;
    if (loaded) await refresh().catch(() => {});
  }
}

async function save(data) {
  viewSettings(await api('/api/settings', data));
  edited = false;
  notify(runtime && ['ready', 'starting'].includes(runtime.state) ? '設定已儲存，重新啟動 Bot 後生效。' : '設定已儲存。');
}

async function refresh() { updateControls(await api('/api/state')); }

function updateRoomState() {
  byId('dynamic-state').textContent = activeTrigger !== null && activeTrigger !== savedTrigger
    ? '入口設定已變更，待重啟'
    : savedTrigger ? (activeTrigger ? '已設定入口（運作中）' : '已儲存入口') : '未設定入口';
}

function fillOptions(select, entries, fallback, selected) {
  select.replaceChildren(new Option(fallback, ''), ...entries.map(({name, id}) => new Option(name, id)));
  if (selected && !entries.some(({id}) => id === selected)) {
    const other = new Option(`其他或手動 ID：${selected}`, selected);
    other.disabled = true;
    select.add(other);
  }
  select.value = selected;
}

function updateChoices() {
  const guild = guilds.find(({id}) => id === byId('dynamic-guild').value);
  const trigger = byId(roomFields[0]).value;
  fillOptions(byId('dynamic-trigger'), guild?.voice_channels || [], '停用（不設入口）', trigger);
  fillOptions(byId('dynamic-category'), guild?.categories || [], '沿用入口分類', byId(roomFields[1]).value);
  byId('dynamic-category').disabled = !guild?.voice_channels.some(({id}) => id === trigger);
}

form.addEventListener('input', () => { edited = true; showFields(); });
for (const id of ['hub_url', 'hub_key']) byId(id).addEventListener('input', () => {
  hubModels = [];
  renderHubModels(selectedHubModels());
  hubNotice('');
});
form.addEventListener('submit', (event) => { event.preventDefault(); perform(() => save(input())); });
for (const button of document.querySelectorAll('[data-reset-prompt]')) button.addEventListener('click', () => {
  const id = button.dataset.resetPrompt;
  byId(id).value = promptDefaults[id];
  edited = true;
});
byId('read-channels').addEventListener('click', () => perform(async () => {
  const {guilds: entries, active_trigger_id} = await api('/api/dynamic-voice/options');
  guilds = entries;
  activeTrigger = active_trigger_id;
  const owning = guilds.find(({voice_channels}) => voice_channels.some(({id}) => id === byId(roomFields[0]).value));
  byId('dynamic-guild').replaceChildren(...guilds.map(({id, name}) => new Option(name, id)));
  if (owning) byId('dynamic-guild').value = owning.id;
  byId('channel-picker').hidden = !guilds.length;
  updateChoices();
  updateRoomState();
  notify(guilds.length ? '已讀取 Discord 頻道。' : '音樂／管理 Bot 尚未加入任何伺服器。');
}));
byId('dynamic-guild').addEventListener('change', updateChoices);
byId('dynamic-trigger').addEventListener('change', (event) => {
  byId(roomFields[0]).value = event.target.value;
  const guild = guilds.find(({id}) => id === byId('dynamic-guild').value);
  if (event.target.value && !guild?.categories.some(({id}) => id === byId(roomFields[1]).value)) {
    byId(roomFields[1]).value = '';
  }
  updateChoices();
});
byId('dynamic-category').addEventListener('change', (event) => {
  byId(roomFields[1]).value = event.target.value;
});
for (const id of roomFields.slice(0, 2)) byId(id).addEventListener('input', updateChoices);
byId('clear-gemini').addEventListener('click', () => perform(() => save({...input(), gemini: []})));
for (const button of document.querySelectorAll('[data-clear-ai-key]')) {
  button.addEventListener('click', () => perform(() => save({...input(), [button.dataset.clearAiKey]: ''})));
}
byId('start').addEventListener('click', () => perform(async () => {
  if (!form.reportValidity()) return;
  if (edited) await save(input());
  updateControls(await api('/api/actions/start', {}));
  notify('啟動請求已送出。');
}));
byId('stop').addEventListener('click', () => perform(async () => {
  updateControls(await api('/api/actions/stop', {}));
  notify('Bot 已停止。');
}));
byId('check-update').addEventListener('click', () => perform(async () => {
  updateControls(await api('/api/actions/check-update', {}));
}));
byId('install-update').addEventListener('click', () => perform(async () => {
  if (edited) {
    notify('請先儲存設定，再安裝更新。', true);
    byId('message').scrollIntoView({block: 'nearest'});
    return;
  }
  updateControls(await api('/api/actions/install-update', {}));
}));
byId('install').addEventListener('click', () => perform(async () => {
  updateControls(await api('/api/actions/install-bge', {}));
  notify('已開始下載 BGE-small-zh。');
}));
byId('verify-hub').addEventListener('click', () => perform(async () => {
  const current = () => [byId('hub_url').value.trim(), byId('hub_key').value.trim()];
  const [hub_url, hub_key] = current();
  const stillCurrent = () => current().every((value, index) => value === [hub_url, hub_key][index]);
  hubNotice('正在檢查模型…');
  try {
    const {choices} = await api('/api/actions/verify-hub', hub_key ? {hub_url, hub_key} : {hub_url});
    if (!stillCurrent()) return;
    hubModels = choices;
    renderHubModels(selectedHubModels());
    const online = choices.filter(model => model.online).length;
    hubNotice(`在線 ${online} 個 · 離線 ${choices.length - online} 個`);
  } catch (error) {
    if (!stillCurrent()) return;
    hubModels = [];
    renderHubModels(selectedHubModels());
    hubNotice(error.message, true);
  }
}));

async function initialize() {
  if (!session) { lock(); return; }
  try {
    viewSettings(await api('/api/settings'));
    loaded = true;
    await refresh();
    byId('dashboard').hidden = false;
    setInterval(() => { if (loaded && !busy) refresh().catch(() => {}); }, 2000);
  } catch (_) { lock(); }
}
initialize();
