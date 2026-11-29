/* 网页视频字幕采集器 —— 前端逻辑 */
"use strict";

let api = null;
let subs = [];
let rendered = 0;
let lastVersion = -1;
let lastStatus = "";
let autoFollow = true;
let lastPath = "";
let clearArmed = false;
let levelShown = 0;
let curFont = 17;
const errs = [];

const $ = (id) => document.getElementById(id);

/* ---------- 主题 / 字号 ---------- */
function applyTheme(t, persist) {
  const theme = t === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = theme;
  const btn = $("btnTheme");
  if (btn) {
    btn.textContent = theme === "light" ? "☀ 白天" : "🌙 夜间";
    btn.classList.toggle("active", theme === "light");
  }
  if (persist !== false) {
    localStorage.setItem("vsc_theme", theme);
    if (api) api.update_settings({ ui_theme: theme }).catch(() => {});
  }
}

function applyFont(px, persist) {
  px = Math.max(11, Math.min(40, Math.round(Number(px) || 17)));
  curFont = px;
  document.documentElement.style.setProperty("--sub-size", px + "px");
  const val = $("fontVal");
  if (val) val.textContent = px;
  if (persist !== false) {
    localStorage.setItem("vsc_font", String(px));
    if (api) api.update_settings({ ui_font_size: px }).catch(() => {});
  }
}

function fmt(t) {
  t = Math.max(0, Number(t) || 0);
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = Math.floor(t % 60);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(h)}:${p(m)}:${p(s)}`;
}

function toast(msg, typ = "info") {
  const box = $("toasts");
  const el = document.createElement("div");
  el.className = "toast " + typ;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .4s"; }, 4200);
  setTimeout(() => el.remove(), 4700);
  while (box.children.length > 5) box.firstChild.remove();
}

window.onerror = (m) => { errs.push(String(m)); };

/* ---------- 字幕列表渲染 ---------- */
function makeRow(s, idx) {
  const div = document.createElement("div");
  div.className = "sub-row";
  const time = document.createElement("span");
  time.className = "time";
  time.innerHTML = "";
  time.append(fmt(s.start));
  const arr = document.createElement("i");
  arr.textContent = "→";
  time.appendChild(arr);
  time.append(fmt(s.end));
  const text = document.createElement("div");
  text.className = "text";
  text.contentEditable = "true";
  text.spellcheck = false;
  text.textContent = s.text;
  text.addEventListener("blur", async () => {
    const v = text.textContent.trim();
    try { await api.edit_sub(idx, v); } catch (e) { errs.push("edit:" + e); }
  });
  text.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); text.blur(); }
  });
  div.appendChild(time);
  div.appendChild(text);
  return div;
}

function rebuild() {
  const list = $("list");
  list.innerHTML = "";
  subs.forEach((s, i) => list.appendChild(makeRow(s, i)));
  rendered = subs.length;
}

function appendFrom(from) {
  const list = $("list");
  for (let i = from; i < subs.length; i++) list.appendChild(makeRow(subs[i], i));
  rendered = subs.length;
  if (autoFollow) list.scrollTop = list.scrollHeight;
}

/* ---------- 状态渲染 ---------- */
const PILL = {
  idle: "未运行", running: "采集中", paused: "已暂停", error: "出错",
};

/* ---------- 任务进度条（精校 / 音频转写 共用） ---------- */
function renderProg(p) {
  const box = $("taskProg");
  if (!box) return;
  const on = !!(p && (p.active !== false));
  box.classList.toggle("hidden", !on);
  if (!on) return;
  const head = p.kind === "import" ? "音频转写" : "AI 精校";
  const txt = `${head} · ${p.text || p.label || "处理中"}`;
  const pct = Math.max(0, Math.min(100, Number(p.pct) || 0));
  $("taskProgText").textContent = txt;
  $("taskProgPct").textContent = Math.round(pct) + "%";
  $("taskProgFill").style.width = pct + "%";
}

function applyState(st) {
  // 字幕增量
  if (st.subs) {
    subs = st.subs;
    if (subs.length < rendered) rebuild();
    else if (subs.length > rendered) appendFrom(rendered);
  }
  $("emptyState").classList.toggle("hidden", subs.length > 0 || !!st.partial);

  // 状态
  const pill = $("statusPill");
  const stt = st.status || "idle";
  pill.textContent = PILL[stt] || stt;
  pill.className = "pill " + stt;
  if (stt !== lastStatus) {
    if (stt === "error" && st.err) toast(st.err, "err");
    lastStatus = stt;
  }

  $("elapsed").textContent = fmt(st.elapsed);
  $("count").textContent = st.count;
  $("latency").textContent = st.latency ? st.latency : "–";
  $("modelBadge").textContent = st.model || "mimo-v2.5-asr";

  // 电平
  levelShown = levelShown * 0.75 + (st.level || 0) * 0.25;
  $("levelBar").style.width = Math.min(100, levelShown * 320) + "%";

  // 按钮状态
  const running = stt === "running" || stt === "paused" || stt === "error";
  $("btnStart").disabled = running;
  $("btnPause").disabled = !running;
  $("btnStop").disabled = !running;
  $("btnPause").textContent = stt === "paused" ? "▶ 继续" : "⏸ 暂停";
  $("deviceHint").textContent = st.device
    ? "已连接：" + st.device
    : (running ? "" : "设备未连接");
  $("btnOpenDir").style.display = lastPath ? "" : "none";

  // 实时转写行
  const p = $("partial");
  if (st.partial && st.partial.text) {
    p.classList.remove("hidden");
    p.querySelector(".text").textContent = st.partial.text;
    $("emptyState").classList.add("hidden");
    if (autoFollow) p.scrollIntoView({ block: "end" });
  } else {
    p.classList.add("hidden");
  }

  // 后端事件 → toast
  if (st.events && st.events.length) {
    st.events.forEach((e) => toast(e.msg, e.type === "ok" ? "ok" : e.type === "error" ? "err" : "info"));
  }

  // 任务进度（AI 精校 / 音频转写），统一渲染到侧栏顶部进度条
  const pg = st.progress || null;
  window.__lastProg = pg;
  renderProg(pg);

  if (st.app_version) {
    const v = "v" + st.app_version;
    if ($("verText") && $("verText").textContent !== v) $("verText").textContent = v;
  }

  if (!st.has_key && !localStorage.getItem("vsc_keywarned")) {
    localStorage.setItem("vsc_keywarned", "1");
    openSettings();
    toast("请先在「设置」中填写 API Key", "warn");
  }
}

async function poll() {
  if (!api) return;
  try {
    const st = await api.get_state(lastVersion);
    applyState(st);
    lastVersion = st.version;
  } catch (e) { errs.push("poll:" + e); }
}

/* ---------- 控件 ---------- */
async function refreshDevices() {
  try {
    const devs = await api.list_devices();
    const sel = $("deviceSel");
    const prev = sel.value;
    sel.innerHTML = "";
    devs.forEach((d) => {
      const o = document.createElement("option");
      o.value = d.id;
      o.textContent = (d.is_default ? "★ " : "") + d.name;
      sel.appendChild(o);
    });
    if (prev && [...sel.options].some((o) => o.value === prev)) sel.value = prev;
    if (!devs.length) toast("未找到回环采集设备", "err");
  } catch (e) { errs.push("dev:" + e); }
}

async function loadSettings() {
  try {
    const s = await api.get_settings();
    $("setUrl").value = s.base_url || "";
    $("setKey").value = s.api_key || "";
    $("setModel").value = s.model || "";
    $("setLang").value = s.language || "zh";
    $("setSens").value = s.sensitivity || 1.0;
    $("sensVal").textContent = Number(s.sensitivity || 1.0).toFixed(1);
    $("setMaxSeg").value = s.max_segment_sec || 8;
    $("setTail").value = s.tail_silence_sec || 0.6;
    $("setPolishModel").value = s.polish_model || "mimo-v2.6-pro";
    $("polishChk").checked = s.polish_on_export !== false;
    $("polishMode").value = s.polish_mode === "deep" ? "deep" : "fast";
    // 主题 / 字号：以配置为准，localStorage 仅作首屏快显
    applyTheme(s.ui_theme || localStorage.getItem("vsc_theme") || "dark", false);
    applyFont(s.ui_font_size || localStorage.getItem("vsc_font") || 17, false);
    if (s.output_dir) lastPath = s.output_dir + "\\x";
  } catch (e) { errs.push("set:" + e); }
}

function openSettings() {
  $("setBody").classList.remove("hidden");
  $("setChev").classList.add("open");
}

function bind() {
  $("btnStart").onclick = async () => {
    const id = $("deviceSel").value || null;
    const r = await api.start(id);
    toast(r.msg, r.ok ? "ok" : "err");
    if (r.ok) autoFollow = true;
  };
  $("btnPause").onclick = async () => {
    const pill = $("statusPill").textContent;
    const r = pill === "已暂停" ? await api.resume() : await api.pause();
    toast(r.msg, r.ok ? "ok" : "err");
  };
  $("btnStop").onclick = async () => {
    const r = await api.stop();
    toast(r.msg, r.ok ? "ok" : "err");
  };
  $("btnClear").onclick = async () => {
    if (!clearArmed) {
      clearArmed = true;
      $("btnClear").textContent = "⚠ 再点一次确认";
      setTimeout(() => {
        clearArmed = false;
        $("btnClear").textContent = "🗑 清空";
      }, 3000);
      return;
    }
    clearArmed = false;
    $("btnClear").textContent = "🗑 清空";
    const r = await api.clear();
    toast(r.msg, r.ok ? "ok" : "err");
  };
  $("btnRefresh").onclick = refreshDevices;

  /* —— 顶栏工具：字号 / 昼夜 / 悬浮窗 —— */
  $("fontMinus").onclick = () => applyFont(curFont - 1);
  $("fontPlus").onclick = () => applyFont(curFont + 1);
  $("btnTheme").onclick = () => {
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    applyTheme(next);
    toast(next === "light" ? "已切换为白天模式" : "已切换为夜间模式", "ok");
  };
  $("btnMini").onclick = async () => {
    try {
      const r = await api.toggle_mini();
      if (!r.ok) { toast(r.msg, "err"); return; }
      $("btnMini").classList.toggle("active", !!r.visible);
    } catch (e) { toast("悬浮窗异常：" + e, "err"); }
  };

  document.querySelectorAll(".btn.export").forEach((b) => {
    b.onclick = async () => {
      const polish = $("polishChk").checked;
      const btns = document.querySelectorAll(".btn.export");
      btns.forEach((x) => (x.disabled = true));
      try {
        const r = await api.export(b.dataset.fmt, polish);
        if (r.cancel) return;                 // 用户点了取消，不提示错误
        toast(r.msg, r.ok ? "ok" : "err");
        if (r.ok && r.path) { lastPath = r.path; $("btnOpenDir").style.display = ""; }
      } catch (e) {
        toast("导出异常：" + e, "err");
      } finally {
        btns.forEach((x) => (x.disabled = false));
        $("taskProg").classList.add("hidden");
      }
    };
  });
  $("btnOpenDir").onclick = () => api.open_folder(lastPath);

  /* —— 音频文件转文字 —— */
  let importArmed = false;
  const resetImportBtn = () => {
    importArmed = false;
    $("btnImport").textContent = "🎵 选择音频文件…";
  };
  $("btnImport").onclick = async () => {
    if (subs.length && !importArmed) {
      importArmed = true;
      $("btnImport").textContent = "⚠ 再点一次：清空现有字幕并转写";
      setTimeout(resetImportBtn, 4500);
      return;
    }
    resetImportBtn();
    try {
      const r = await api.import_audio();
      if (r.cancel) return;                 // 用户点了取消，不提示错误
      toast(r.msg, r.ok ? "ok" : "err");
      if (r.ok) { autoFollow = true; lastPath = r.path || lastPath; }
    } catch (e) {
      toast("音频转写异常：" + e, "err");
    }
  };

  /* —— 精校模式 —— */
  $("polishMode").onchange = async () => {
    const v = $("polishMode").value;
    try {
      await api.update_settings({ polish_mode: v });
      toast(v === "deep" ? "已切换为深度精校（更准，耗时约 2~3 倍）"
                         : "已切换为快速精校（秒级）", "ok");
    } catch (e) { errs.push("mode:" + e); }
  };

  $("polishChk").onchange = async () => {
    try {
      const r = await api.update_settings({ polish_on_export: $("polishChk").checked });
      toast($("polishChk").checked ? "已开启 AI 精校" : "已关闭 AI 精校", r.ok ? "ok" : "err");
    } catch (e) { errs.push("polish:" + e); }
  };

  $("setToggle").onclick = () => {
    const body = $("setBody");
    body.classList.toggle("hidden");
    $("setChev").classList.toggle("open", !body.classList.contains("hidden"));
  };
  $("setSens").oninput = () => {
    $("sensVal").textContent = Number($("setSens").value).toFixed(1);
  };
  $("btnSaveSet").onclick = async () => {
    const r = await api.update_settings({
      base_url: $("setUrl").value.trim(),
      api_key: $("setKey").value.trim(),
      model: $("setModel").value.trim(),
      language: $("setLang").value,
      sensitivity: Number($("setSens").value),
      max_segment_sec: Number($("setMaxSeg").value),
      tail_silence_sec: Number($("setTail").value),
      polish_model: $("setPolishModel").value.trim() || "mimo-v2.6-pro",
      polish_on_export: $("polishChk").checked,
    });
    toast(r.msg, r.ok ? "ok" : "err");
    if (r.ok) localStorage.removeItem("vsc_keywarned");
  };

  const list = $("list");
  list.addEventListener("scroll", () => {
    const near = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    autoFollow = near;
    $("btnBottom").classList.toggle("hidden", near);
  });
  $("btnBottom").onclick = () => {
    list.scrollTop = list.scrollHeight;
    autoFollow = true;
    $("btnBottom").classList.add("hidden");
  };
}

/* ---------- 诊断（供自测调用） ---------- */
window.__diag = () => ({
  loaded: true,
  rendered,
  count: subs.length,
  status: lastStatus,
  prog: (window.__lastProg || null),
  errs: errs.slice(-5),
});

/* ---------- 启动 ---------- */
// 首屏快显：在 pywebview 就绪前先用 localStorage 应用主题/字号，避免闪烁
try {
  applyTheme(localStorage.getItem("vsc_theme") || "dark", false);
  applyFont(localStorage.getItem("vsc_font") || 17, false);
} catch (e) { /* ignore */ }

async function init() {
  if (api) return;
  api = window.pywebview.api;
  bind();
  await refreshDevices();
  await loadSettings();
  poll();
  setInterval(poll, 300);
}

window.addEventListener("pywebviewready", init);
setTimeout(() => { if (!api && window.pywebview) init(); }, 400);
