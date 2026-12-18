"use strict";
const base = document.querySelector("script[data-base]").dataset.base;
const sessionId = location.pathname.match(/\/captions\/([^/]+)\/?$/)?.[1];
const el = id => document.getElementById(id);
let languages = {}, snapshot = null, selected = "", timer;
const nodes = new Map();
let memberSignature = "";
try { selected = localStorage.getItem("caption-language") || ""; } catch (_) {}

function languageOptions() {
  const search = el("filter").value.trim().toLowerCase();
  el("language").replaceChildren(new Option("只顯示原文", ""));
  for (const [code, label] of Object.entries(languages)) {
    if (code === selected || `${code} ${label}`.toLowerCase().includes(search)) {
      el("language").add(new Option(`${label} (${code})`, code));
    }
  }
  el("language").value = selected;
}
function render(data) {
  snapshot = data;
  el("subject").textContent = `${data.target_name} · ${data.channel_name}`;
  const members = data.members || [];
  const speakerSlots = new Map(members.map((member, index) => [member.user_id, index]));
  const signature = JSON.stringify(members.map(member => [member.user_id, member.name, member.active, !!member.received_frames, member.pending]));
  el("members").hidden = !members.length;
  if (signature !== memberSignature) {
    memberSignature = signature;
    el("members").replaceChildren(...members.map((member, index) => {
      const item = document.createElement("li"); item.dataset.speaker = String(index);
      const name = document.createElement("strong"); name.textContent = member.name;
      const state = document.createElement("span");
      state.textContent = !member.active ? "已結束" : member.pending ? "辨識中" : member.received_frames ? "聆聽中" : "等候音訊";
      item.append(name, state); return item;
    }));
  }
  el("connection").textContent = data.active ? "已連線" : "已結束";
  el("connection").classList.toggle("offline", !data.active);
  el("state").textContent = data.active ? (data.pending ? `正在辨識 ${data.pending} 段語音` : data.received_frames ? "正在聆聽" : "等候指定使用者的音訊") : data.reason || "字幕工作已關閉";
  el("error").hidden = !data.error;
  el("error").textContent = data.error || "";
  el("count").textContent = `${data.lines.length} 段字幕`;
  el("empty").hidden = data.lines.length > 0;
  el("empty").textContent = data.active ? "等候發話…" : "尚無字幕。";
  const ids = new Set(data.lines.map(line => line.id));
  for (const [id, node] of nodes) if (!ids.has(id)) { node.remove(); nodes.delete(id); }
  let changed = false;
  let previous = el("empty");
  for (const line of data.lines) {
    let node = nodes.get(line.id);
    if (!node) {
      node = document.createElement("article"); node.className = "line";
      const head = document.createElement("header");
      const author = document.createElement("span"); author.className = "author"; author.textContent = line.author;
      const time = document.createElement("time"); time.dateTime = line.timestamp;
      time.textContent = new Date(line.timestamp).toLocaleTimeString("zh-TW", {hour12:false});
      const original = document.createElement("p"); original.className = "original"; original.textContent = line.text;
      const translation = document.createElement("p"); translation.className = "translation";
      head.append(author, time); node.append(head, original, translation);
      if (speakerSlots.has(line.author_id)) node.dataset.speaker = String(speakerSlots.get(line.author_id));
      nodes.set(line.id, node); changed = true;
    }
    // Older speech may finish recognition later; keep DOM order in sync.
    if (previous.nextElementSibling !== node) { previous.after(node); changed = true; }
    previous = node;
    const translation = node.querySelector(".translation");
    const text = !selected ? "" : line.translation?.status === "pending" ? "翻譯中…" : line.translation?.text || "翻譯中…";
    if (translation.textContent !== text) changed = true;
    translation.textContent = text; translation.hidden = !selected;
    translation.classList.toggle("pending", line.translation?.status !== "done");
  }
  if (changed && el("scroll").checked) window.scrollTo({top:document.body.scrollHeight, behavior:"smooth"});
  el("copy").disabled = !data.lines.length;
}
async function poll() {
  if (!sessionId) return;
  const target = selected;
  try {
    const response = await fetch(`${base}/api/captions/${encodeURIComponent(sessionId)}${target ? "?target=" + encodeURIComponent(target) : ""}`, {cache:"no-store"});
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || "無法讀取字幕。"), {status:response.status});
    if (target === selected) render(data);
  } catch (error) {
    el("connection").textContent = "連線中斷"; el("connection").classList.add("offline");
    el("error").hidden = false; el("error").textContent = error.message;
    if (error.status === 404 || error.status === 410) {
      el("state").textContent = "字幕已結束或過期";
      for (const node of nodes.values()) node.remove();
      nodes.clear();
      snapshot = null;
      el("copy").disabled = true;
      return;
    }
  }
  timer = setTimeout(poll, document.hidden ? 5000 : 1000);
}
el("filter").addEventListener("input", languageOptions);
el("language").addEventListener("change", () => {
  selected = el("language").value;
  try { localStorage.setItem("caption-language", selected); } catch (_) {}
});
el("copy").disabled = true;
el("copy").addEventListener("click", async () => {
  if (!snapshot) return;
  const text = snapshot.lines.map(line => `${line.author}：${line.text}${selected && line.translation?.status === "done" ? "\n" + line.translation.text : ""}`).join("\n\n");
  try { await navigator.clipboard.writeText(text); el("copy").textContent = "已複製"; }
  catch (_) { el("error").hidden = false; el("error").textContent = "無法存取剪貼簿，請手動選取字幕。"; }
  setTimeout(() => { el("copy").textContent = "複製字幕"; }, 1500);
});
async function init() {
  try {
    const response = await fetch(`${base}/api/captions/languages`);
    if (!response.ok) throw new Error("無法取得翻譯語言。");
    languages = (await response.json()).languages;
    if (!(selected in languages)) selected = "";
    languageOptions();
  } catch (error) { el("error").hidden = false; el("error").textContent = error.message; }
  if (sessionId) await poll();
  else { el("connection").textContent = "未開始"; el("state").textContent = "尚未指定字幕工作"; }
}
init();
