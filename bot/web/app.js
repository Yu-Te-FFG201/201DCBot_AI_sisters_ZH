const textInput = document.querySelector("#ttsText");
const usernameInput = document.querySelector("#username");
const speakButton = document.querySelector("#speakButton");
const refreshButton = document.querySelector("#refreshButton");
const voiceChannel = document.querySelector("#voiceChannel");
const statusText = document.querySelector("#statusText");
const charCount = document.querySelector("#charCount");
const charLimit = document.querySelector("#charLimit");
const serviceState = document.querySelector("#serviceState");
const memoryLink = document.querySelector("#memoryLink");
const moduleTabs = [...document.querySelectorAll(".module-tab")];
const modulePanels = [...document.querySelectorAll(".module-panel")];
const tabButtons = [...document.querySelectorAll(".category-tab")];
const quickPanels = [...document.querySelectorAll(".quick-panel")];
const quickButtons = [...document.querySelectorAll(".quick-button")];
const musicCurrent = document.querySelector("#musicCurrent");
const musicPlaybackState = document.querySelector("#musicPlaybackState");
const musicToggle = document.querySelector("#musicToggle");
const musicRepeat = document.querySelector("#musicRepeat");
const musicSkip = document.querySelector("#musicSkip");
const musicStop = document.querySelector("#musicStop");
const musicRefresh = document.querySelector("#musicRefresh");
const musicVolumeUnlock = document.querySelector("#musicVolumeUnlock");
const musicVolume = document.querySelector("#musicVolume");
const musicVolumeValue = document.querySelector("#musicVolumeValue");
const musicQueue = document.querySelector("#musicQueue");
const musicQueueCount = document.querySelector("#musicQueueCount");
const musicQuery = document.querySelector("#musicQuery");
const musicPlayButton = document.querySelector("#musicPlayButton");
const musicNotice = document.querySelector("#musicNotice");
const musicControls = [musicToggle, musicRepeat, musicSkip, musicStop, musicRefresh, musicVolumeUnlock, musicVolume, musicQuery, musicPlayButton];

let isSubmitting = false;
let isMusicBusy = false;
let isVolumeUnlocked = false;
let hasVoiceConnection = false;

function setStatus(message) { statusText.textContent = message; }
function setMusicNotice(message) { musicNotice.textContent = message; }
function updateCount() { charCount.textContent = String(textInput.value.length); }

function updateVolumeLockState() {
  const unavailable = isMusicBusy || isSubmitting || !hasVoiceConnection;
  musicVolume.disabled = unavailable || !isVolumeUnlocked;
  musicVolumeUnlock.disabled = unavailable;
  musicVolumeUnlock.classList.toggle("active", isVolumeUnlocked);
  musicVolumeUnlock.setAttribute("aria-pressed", String(isVolumeUnlocked));
  musicVolumeUnlock.textContent = isVolumeUnlocked ? "\ud83d\udd13" : "\ud83d\udd12";
  musicVolumeUnlock.title = isVolumeUnlocked
    ? "\u53d6\u6d88\u672c\u6b21\u97f3\u91cf\u8abf\u6574"
    : "\u89e3\u9396\u4e00\u6b21\u97f3\u91cf\u8abf\u6574";
}

function setVolumeUnlocked(unlocked) {
  isVolumeUnlocked = unlocked;
  updateVolumeLockState();
}

function setMusicBusy(busy) {
  isMusicBusy = busy;
  if (busy) isVolumeUnlocked = false;
  const disabled = busy || isSubmitting || !hasVoiceConnection;
  for (const control of musicControls) control.disabled = disabled;
  for (const control of document.querySelectorAll(".queue-action")) control.disabled = disabled;
  updateVolumeLockState();
}
function setBusy(busy) {
  isSubmitting = busy;
  usernameInput.disabled = busy;
  textInput.disabled = busy;
  refreshButton.disabled = busy;
  voiceChannel.disabled = busy || !hasVoiceConnection;
  speakButton.disabled = busy || !hasVoiceConnection;
  for (const button of quickButtons) button.disabled = busy || !hasVoiceConnection;
  setMusicBusy(isMusicBusy);
}

function activateModule(tab) {
  for (const button of moduleTabs) {
    const active = button === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
  }
  for (const panel of modulePanels) {
    panel.hidden = panel.id !== "module-" + tab.dataset.module;
  }
  if (tab.dataset.module === "music") loadMusicStatus(false);
  else setVolumeUnlocked(false);
}
function activateTab(tab) {
  for (const button of tabButtons) {
    const active = button === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
  }
  for (const panel of quickPanels) panel.hidden = panel.id !== "panel-" + tab.dataset.tab;
}

function renderConnections(connections) {
  const previous = voiceChannel.value;
  voiceChannel.replaceChildren();
  hasVoiceConnection = connections.length > 0;
  if (!hasVoiceConnection) {
    voiceChannel.add(new Option("\u6a5f\u5668\u4eba\u5c1a\u672a\u52a0\u5165\u8a9e\u97f3\u983b\u9053", ""));
    setStatus("\u8acb\u5148\u5728 Discord \u4f7f\u7528 /join \u6216 /play \u8b93\u6a5f\u5668\u4eba\u52a0\u5165\u8a9e\u97f3\u983b\u9053");
    setMusicNotice("\u6a5f\u5668\u4eba\u5c1a\u672a\u52a0\u5165\u8a9e\u97f3\u983b\u9053\u3002");
    setBusy(isSubmitting);
    return;
  }
  for (const item of connections) {
    voiceChannel.add(new Option(item.guild_name + " / " + item.channel_name, item.guild_id));
  }
  if ([...voiceChannel.options].some((option) => option.value === previous)) voiceChannel.value = previous;
  setBusy(isSubmitting);
}

function musicHeaders() {
  return { "Content-Type": "application/json" };
}

function renderMusicStatus(data) {
  const labels = { playing: "\u64ad\u653e\u4e2d", paused: "\u5df2\u66ab\u505c", loading: "\u8f09\u5165\u4e2d", idle: "\u9592\u7f6e" };
  musicPlaybackState.textContent = labels[data.playback_state] || "\u672a\u77e5";
  musicPlaybackState.dataset.state = data.playback_state || "idle";
  musicCurrent.textContent = data.current ? data.current.title : "\u76ee\u524d\u6c92\u6709\u64ad\u653e\u66f2\u76ee";
  musicToggle.textContent = data.playback_state === "paused" ? "\u25b6" : "\u23ef";
  musicToggle.title = data.playback_state === "paused" ? "\u7e7c\u7e8c\u64ad\u653e" : "\u64ad\u653e\u6216\u66ab\u505c";
  musicRepeat.classList.toggle("active", Boolean(data.repeat_current));
  musicRepeat.setAttribute("aria-pressed", String(Boolean(data.repeat_current)));
  musicRepeat.title = data.repeat_current ? "\u95dc\u9589\u55ae\u66f2\u5faa\u74b0" : "\u91cd\u8907\u64ad\u653e\u76ee\u524d\u66f2\u76ee";

  const volume = Number.isInteger(data.volume) ? data.volume : 10;
  musicVolume.value = String(volume);
  musicVolumeValue.value = volume + "%";
  musicVolumeValue.textContent = volume + "%";
  musicQueueCount.textContent = (data.queue_count || 0) + " \u9996";
  musicQueue.replaceChildren();
  if (!Array.isArray(data.queue) || data.queue.length === 0) {
    const empty = document.createElement("li");
    empty.className = "music-empty";
    empty.textContent = "\u64ad\u653e\u6e05\u55ae\u662f\u7a7a\u7684";
    musicQueue.append(empty);
  } else {
    for (const track of data.queue) {
      const item = document.createElement("li");
      const details = document.createElement("div");
      const title = document.createElement("span");
      const requester = document.createElement("small");
      const actions = document.createElement("div");
      const playNow = document.createElement("button");
      const remove = document.createElement("button");

      details.className = "music-queue-details";
      actions.className = "music-queue-actions";
      title.textContent = track.title;
      requester.textContent = "\u7531 " + track.requested_by + " \u52a0\u5165";
      playNow.type = "button";
      playNow.className = "queue-action queue-play-now";
      playNow.textContent = "\u63d2\u64ad";
      playNow.title = "\u7acb\u5373\u4e2d\u65b7\u76ee\u524d\u66f2\u76ee\u4e26\u64ad\u653e\u9019\u9996";
      playNow.addEventListener("click", () => editQueueItem(track.id, "play_now"));
      remove.type = "button";
      remove.className = "queue-action queue-remove";
      remove.textContent = "\u79fb\u9664";
      remove.title = "\u5f9e\u64ad\u653e\u6e05\u55ae\u79fb\u9664\u9019\u9996";
      remove.addEventListener("click", () => editQueueItem(track.id, "remove"));

      details.append(title, requester);
      actions.append(playNow, remove);
      item.append(details, actions);
      musicQueue.append(item);
    }
  }
}

async function musicRequest(path, options = {}) {
  const response = await fetch(path, { cache: "no-store", ...options, headers: musicHeaders() });
  if (!response.ok) {
    const message = await response.text();
    throw new Error(message || "\u97f3\u6a02\u63a7\u5236\u670d\u52d9\u6c92\u6709\u6210\u529f\u56de\u61c9");
  }
  return response.json();
}

async function loadMusicStatus(showMessage = false) {
  if (!voiceChannel.value || isMusicBusy) return;
  setMusicBusy(true);
  try {
    const guildId = encodeURIComponent(voiceChannel.value);
    const data = await musicRequest("api/music/status?guild_id=" + guildId);
    renderMusicStatus(data);
    setMusicNotice(showMessage ? "\u64ad\u653e\u72c0\u614b\u5df2\u66f4\u65b0\u3002" : data.guild_name + " / " + data.channel_name);
  } catch (error) {
    setMusicNotice(error instanceof Error ? error.message : "\u7121\u6cd5\u53d6\u5f97\u64ad\u653e\u72c0\u614b\u3002");
  } finally {
    setMusicBusy(false);
  }
}

async function controlMusic(action) {
  setMusicBusy(true);
  try {
    const data = await musicRequest("api/music/control", {
      method: "POST",
      body: JSON.stringify({ guild_id: voiceChannel.value, action }),
    });
    renderMusicStatus(data);
    const messages = { toggle: "\u64ad\u653e\u72c0\u614b\u5df2\u5207\u63db\u3002", repeat: data.repeat_current ? "\u5df2\u958b\u555f\u55ae\u66f2\u5faa\u74b0\u3002" : "\u5df2\u95dc\u9589\u55ae\u66f2\u5faa\u74b0\u3002", skip: "\u5df2\u8df3\u5230\u4e0b\u4e00\u9996\u3002", stop: "\u5df2\u505c\u6b62\u4e26\u6e05\u7a7a\u64ad\u653e\u6e05\u55ae\u3002" };
    setMusicNotice(messages[action]);
  } catch (error) {
    setMusicNotice(error instanceof Error ? error.message : "\u97f3\u6a02\u63a7\u5236\u5931\u6557\u3002");
  } finally {
    setMusicBusy(false);
  }
}

async function editQueueItem(itemId, action) {
  let refreshAfterError = false;
  setMusicBusy(true);
  try {
    const data = await musicRequest("api/music/queue", {
      method: "POST",
      body: JSON.stringify({ guild_id: voiceChannel.value, item_id: itemId, action }),
    });
    renderMusicStatus(data);
    setMusicNotice(
      action === "play_now"
        ? "\u5df2\u63d2\u64ad\u6240\u9078\u66f2\u76ee\u3002"
        : "\u5df2\u5f9e\u64ad\u653e\u6e05\u55ae\u79fb\u9664\u6240\u9078\u66f2\u76ee\u3002"
    );
  } catch (error) {
    setMusicNotice(error instanceof Error ? error.message : "\u64ad\u653e\u6e05\u55ae\u64cd\u4f5c\u5931\u6557\u3002");
    refreshAfterError = true;
  } finally {
    setMusicBusy(false);
  }
  if (refreshAfterError) await loadMusicStatus(false);
}
async function updateMusicVolume() {
  const percent = Number(musicVolume.value);
  setMusicBusy(true);
  try {
    const data = await musicRequest("api/music/volume", {
      method: "POST",
      body: JSON.stringify({ guild_id: voiceChannel.value, percent }),
    });
    renderMusicStatus(data);
    setMusicNotice("\u97f3\u91cf\u5df2\u8a2d\u5b9a\u70ba " + percent + "%\u3002");
  } catch (error) {
    setMusicNotice(error instanceof Error ? error.message : "\u7121\u6cd5\u8abf\u6574\u97f3\u91cf\u3002");
  } finally {
    setMusicBusy(false);
    setVolumeUnlocked(false);
  }
}
async function addMusic() {
  const query = musicQuery.value.trim();
  const username = usernameInput.value.trim();
  if (!username) {
    setMusicNotice("\u8acb\u5148\u8f38\u5165\u4f7f\u7528\u8005\u540d\u7a31\u3002");
    usernameInput.focus();
    return;
  }
  if (!query) {
    setMusicNotice("\u8acb\u8f38\u5165 YouTube/Bilibili \u7db2\u5740\u6216\u641c\u5c0b\u6587\u5b57\u3002");
    musicQuery.focus();
    return;
  }
  setMusicBusy(true);
  setMusicNotice("\u6b63\u5728\u89e3\u6790\u4e26\u52a0\u5165\u64ad\u653e\u6e05\u55ae\u2026");
  try {
    const data = await musicRequest("api/music/play", {
      method: "POST",
      body: JSON.stringify({ guild_id: voiceChannel.value, username, query }),
    });
    renderMusicStatus(data);
    musicQuery.value = "";
    setMusicNotice("\u5df2\u52a0\u5165\u64ad\u653e\u6e05\u55ae\uff0c\u76ee\u524d\u5171 " + data.queue_count + " \u9996\u3002");
  } catch (error) {
    setMusicNotice(error instanceof Error ? error.message : "\u7121\u6cd5\u52a0\u5165\u97f3\u6a02\u3002");
  } finally {
    setMusicBusy(false);
  }
}

async function loadStatus(showMessage = false) {
  if (!isSubmitting) refreshButton.disabled = true;
  try {
    const response = await fetch("api/status", { cache: "no-store" });
    if (!response.ok) throw new Error();
    const data = await response.json();
    memoryLink.hidden = data.local_memory_inspector !== true;
    textInput.maxLength = data.max_chars;
    charLimit.textContent = String(data.max_chars);
    renderConnections(data.voice_connections);
    serviceState.className = "service-state ready";
    serviceState.lastElementChild.textContent = "\u670d\u52d9\u5df2\u9023\u7dda";
    if (showMessage && data.voice_connections.length) setStatus("\u8a9e\u97f3\u983b\u9053\u5df2\u66f4\u65b0");
    if (hasVoiceConnection && !isMusicBusy) await loadMusicStatus(false);
  } catch {
    hasVoiceConnection = false;
    serviceState.className = "service-state error";
    serviceState.lastElementChild.textContent = "\u670d\u52d9\u672a\u9023\u7dda";
    setBusy(isSubmitting);
    setStatus("\u7121\u6cd5\u9023\u7dda TTS \u63a7\u5236\u670d\u52d9");
  } finally {
    refreshButton.disabled = isSubmitting;
  }
}

async function speak(presetText = null) {
  const username = usernameInput.value.trim();
  const text = typeof presetText === "string" ? presetText : textInput.value.trim();
  if (!username) {
    setStatus("\u8acb\u5148\u8f38\u5165\u4f7f\u7528\u8005\u540d\u7a31");
    usernameInput.focus();
    return;
  }
  if (!text) {
    setStatus("\u8acb\u5148\u8f38\u5165\u8981\u6717\u8b80\u7684\u6587\u5b57");
    textInput.focus();
    return;
  }
  if (!voiceChannel.value) {
    setStatus("\u8acb\u5148\u8b93\u6a5f\u5668\u4eba\u52a0\u5165 Discord \u8a9e\u97f3\u983b\u9053");
    return;
  }
  setBusy(true);
  setStatus("\u6b63\u5728\u751f\u6210\u8a9e\u97f3\uff1a" + text);
  try {
    const response = await fetch("api/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, text, guild_id: voiceChannel.value }),
    });
    if (!response.ok) {
      const message = await response.text();
      throw new Error(message || "TTS \u670d\u52d9\u6c92\u6709\u6210\u529f\u56de\u61c9");
    }
    const data = await response.json();
    const mode = data.prerecorded ? "\u9810\u9304\u8a9e\u97f3" : "\u5373\u6642\u8a9e\u97f3";
    setStatus("\u5df2\u4f7f\u7528" + mode + "\uff0c\u4ee5 " + data.username + " \u7684\u540d\u7a31\u9001\u5230 " + data.guild_name + " / " + data.channel_name);
  } catch (error) {
    setStatus(error instanceof Error ? error.message : "TTS \u751f\u6210\u5931\u6557");
    await loadStatus(false);
  } finally {
    setBusy(false);
  }
}

for (const tab of moduleTabs) {
  tab.addEventListener("click", () => activateModule(tab));
  tab.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    let index = moduleTabs.indexOf(tab);
    if (event.key === "ArrowLeft") index = (index - 1 + moduleTabs.length) % moduleTabs.length;
    if (event.key === "ArrowRight") index = (index + 1) % moduleTabs.length;
    if (event.key === "Home") index = 0;
    if (event.key === "End") index = moduleTabs.length - 1;
    activateModule(moduleTabs[index]);
    moduleTabs[index].focus();
  });
}
for (const tab of tabButtons) {
  tab.addEventListener("click", () => activateTab(tab));
  tab.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    let index = tabButtons.indexOf(tab);
    if (event.key === "ArrowLeft") index = (index - 1 + tabButtons.length) % tabButtons.length;
    if (event.key === "ArrowRight") index = (index + 1) % tabButtons.length;
    if (event.key === "Home") index = 0;
    if (event.key === "End") index = tabButtons.length - 1;
    activateTab(tabButtons[index]);
    tabButtons[index].focus();
  });
}
for (const button of quickButtons) button.addEventListener("click", () => speak(button.dataset.phrase));

textInput.addEventListener("input", updateCount);
textInput.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
    event.preventDefault();
    speak();
  }
});
musicVolumeUnlock.addEventListener("click", () => setVolumeUnlocked(!isVolumeUnlocked));
musicVolume.addEventListener("input", () => {
  musicVolumeValue.value = musicVolume.value + "%";
  musicVolumeValue.textContent = musicVolume.value + "%";
});
musicVolume.addEventListener("change", updateMusicVolume);
musicToggle.addEventListener("click", () => controlMusic("toggle"));
musicRepeat.addEventListener("click", () => controlMusic("repeat"));
musicSkip.addEventListener("click", () => controlMusic("skip"));
musicStop.addEventListener("click", () => controlMusic("stop"));
musicRefresh.addEventListener("click", () => loadMusicStatus(true));
musicPlayButton.addEventListener("click", addMusic);
musicQuery.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    addMusic();
  }
});
voiceChannel.addEventListener("change", () => loadMusicStatus(false));
speakButton.addEventListener("click", () => speak());
refreshButton.addEventListener("click", () => loadStatus(true));

activateModule(moduleTabs[0]);
activateTab(tabButtons[0]);
updateCount();
loadStatus();
setInterval(() => loadStatus(false), 15000);
