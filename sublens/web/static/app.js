"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  config: null,
  movies: [],
  selected: null,
  job: null,
  pollTimer: null,
  toastTimer: null,
};

const STATUS_TEXT = {
  queued: "排队中",
  running: "执行中",
  done: "已完成",
  error: "失败",
  cancelled: "已取消",
};

async function api(path, options = {}) {
  const opts = { ...options };
  if (opts.body && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
    opts.headers = { ...(opts.headers || {}), "Content-Type": "application/json" };
  }
  const res = await fetch(path, opts);
  let data = {};
  try {
    data = await res.json();
  } catch {
    /* ignore */
  }
  if (!res.ok) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

function toast(message, type = "") {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast ${type}`.trim();
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => el.classList.add("hidden"), 4200);
}

function formatDate(ts) {
  if (!ts) return "";
  try {
    return new Date(ts * 1000).toLocaleDateString("zh-CN");
  } catch {
    return "";
  }
}

function setScanning(busy) {
  const btn = $("scanBtn");
  btn.disabled = busy;
  btn.textContent = busy ? "扫描中…" : "扫描";
  $("refreshBtn").disabled = busy;
}

async function init() {
  bindEvents();
  try {
    state.config = await api("/api/config");
    const saved = localStorage.getItem("sublens.root");
    $("rootInput").value = saved || state.config.default_root || "";
    $("proxyInput").value = localStorage.getItem("sublens.proxy") || "";
    $("providerSelect").value = localStorage.getItem("sublens.provider") || "google";
    $("localUrlInput").value =
      localStorage.getItem("sublens.localUrl") || "http://127.0.0.1:1234/v1";
    $("localModelInput").value = localStorage.getItem("sublens.localModel") || "";
    $("localBatchInput").value = localStorage.getItem("sublens.localBatch") || "10";
  } catch (err) {
    toast(`无法读取服务配置：${err.message}`, "error");
  }
  syncProviderFields();
  const params = new URLSearchParams(location.search);
  const rootParam = params.get("root");
  if (rootParam) $("rootInput").value = rootParam;
  await scan(true);
  const autoVideo = params.get("video");
  if (autoVideo) {
    const movie = state.movies.find((m) => m.path === autoVideo);
    if (movie) await selectMovie(movie);
  }
  const autoJob = params.get("job");
  if (autoJob) {
    try {
      const data = await api(`/api/jobs/${autoJob}`);
      state.job = data.job;
      $("jobCard").classList.remove("hidden");
      renderJob();
      startPolling();
    } catch (err) {
      toast(`无法加载任务：${err.message}`, "error");
    }
  }
}

function bindEvents() {
  $("scanBtn").addEventListener("click", () => scan(true));
  $("refreshBtn").addEventListener("click", () => scan(true));
  $("rootInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") scan(true);
  });
  $("searchInput").addEventListener("input", renderMovies);
  $("startBtn").addEventListener("click", startJob);
  $("cancelBtn").addEventListener("click", cancelJob);
  $("revealBtn").addEventListener("click", () => {
    if (state.selected) revealPath(state.selected.path);
  });
  $("playBtn").addEventListener("click", () => {
    if (state.selected) openPath(state.selected.path);
  });
  $("modeSelect").addEventListener("change", () => {
    $("modelSelect").disabled = $("modeSelect").value === "subs";
  });
  $("providerSelect").addEventListener("change", syncProviderFields);
  syncProviderFields();
}

function syncProviderFields() {
  const local = $("providerSelect").value === "local";
  document.querySelectorAll(".local-field").forEach((el) => {
    el.classList.toggle("hidden", !local);
  });
  document.querySelectorAll(".google-field").forEach((el) => {
    el.classList.toggle("hidden", local);
  });
  $("workersInput").disabled = local;
  if (local) {
    $("workersInput").value = "1";
  } else if ($("workersInput").value === "1") {
    $("workersInput").value = "4";
  }
  if (local && !$("localModelInput").value.trim()) {
    $("startHint").textContent =
      "本地模型：先启动 LM Studio / llama.cpp，填好模型名和地址；默认单并发、每批 10 条";
  }
}

async function scan(force = false) {
  const root = $("rootInput").value.trim();
  if (!root) {
    toast("请先填写媒体目录", "error");
    return;
  }
  setScanning(true);
  $("scanHint").textContent = "正在扫描目录，NAS 首次扫描可能需要几秒…";
  try {
    const data = await api(
      `/api/movies?root=${encodeURIComponent(root)}&refresh=${force ? 1 : 0}`
    );
    state.movies = data.movies || [];
    localStorage.setItem("sublens.root", root);
    if (state.selected) {
      const updated = state.movies.find((m) => m.path === state.selected.path);
      if (updated) state.selected = updated;
    }
    renderMovies();
    $("scanHint").textContent =
      `${data.count} 个视频` + (data.truncated ? " · 仅显示前 800 个" : " · 按修改时间排序");
  } catch (err) {
    state.movies = [];
    renderMovies();
    $("scanHint").textContent = "扫描失败";
    toast(err.message, "error");
  } finally {
    setScanning(false);
  }
}

function renderMovies() {
  const list = $("movieList");
  const keyword = $("searchInput").value.trim().toLowerCase();
  const movies = state.movies.filter((m) => {
    if (!keyword) return true;
    return (
      m.title.toLowerCase().includes(keyword) ||
      m.name.toLowerCase().includes(keyword) ||
      m.folder.toLowerCase().includes(keyword)
    );
  });
  $("movieCount").textContent = String(movies.length);
  list.innerHTML = "";

  if (!movies.length) {
    const placeholder = document.createElement("div");
    placeholder.className = "list-placeholder";
    placeholder.textContent = keyword ? "没有匹配的影片" : "目录下没有找到视频";
    list.appendChild(placeholder);
    return;
  }

  for (const movie of movies) {
    const item = document.createElement("button");
    item.type = "button";
    item.className = "movie-item";
    if (state.selected && state.selected.path === movie.path) {
      item.classList.add("active");
    }

    const name = document.createElement("span");
    name.className = "movie-name";
    name.textContent = movie.title || movie.name;
    item.appendChild(name);

    const sub = document.createElement("span");
    sub.className = "movie-sub";
    const folder = document.createElement("span");
    folder.textContent = movie.folder;
    const dot1 = document.createElement("span");
    dot1.className = "dot";
    dot1.textContent = "·";
    const size = document.createElement("span");
    size.textContent = movie.size_text;
    const dot2 = document.createElement("span");
    dot2.className = "dot";
    dot2.textContent = "·";
    const date = document.createElement("span");
    date.textContent = formatDate(movie.mtime);
    sub.append(folder, dot1, size, dot2, date);
    item.appendChild(sub);

    if (movie.has_zh || movie.has_bilingual) {
      const badges = document.createElement("span");
      badges.className = "movie-badges";
      if (movie.has_zh) {
        const b = document.createElement("span");
        b.className = "badge ok";
        b.textContent = "中文";
        badges.appendChild(b);
      }
      if (movie.has_bilingual) {
        const b = document.createElement("span");
        b.className = "badge bi";
        b.textContent = "双语";
        badges.appendChild(b);
      }
      item.appendChild(badges);
    }

    item.addEventListener("click", () => selectMovie(movie));
    list.appendChild(item);
  }
}

async function selectMovie(movie) {
  state.selected = movie;
  stopPolling();
  state.job = null;
  renderMovies();

  $("emptyState").classList.add("hidden");
  $("detail").classList.remove("hidden");
  $("videoTitle").textContent = movie.title || movie.name;
  $("videoPath").textContent = movie.path;
  $("jobCard").classList.add("hidden");
  $("outputs").innerHTML = "";
  $("logBox").textContent = "";
  $("subtitleSelect").innerHTML = '<option value="">自动选择</option>';
  $("audioSelect").innerHTML = '<option value="">自动选择</option>';

  renderMeta(movie);
  updateExistingBadge();
  $("streamChips").innerHTML = '<span class="chip">正在探测轨道…</span>';
  $("startBtn").disabled = false;
  $("startBtn").textContent = "开始翻译";

  try {
    const data = await api(`/api/probe?path=${encodeURIComponent(movie.path)}`);
    if (!state.selected || state.selected.path !== movie.path) return;
    renderProbe(data);
  } catch (err) {
    $("streamChips").innerHTML = "";
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = `探测失败：${err.message}`;
    $("streamChips").appendChild(chip);
    toast(err.message, "error");
  }
}

function renderMeta(movie) {
  const row = $("metaRow");
  row.innerHTML = "";
  const values = [
    movie.size_text,
    movie.folder,
    formatDate(movie.mtime),
    (movie.name.split(".").pop() || "").toUpperCase(),
  ];
  for (const value of values) {
    if (!value) continue;
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = value;
    row.appendChild(badge);
  }
}

function renderProbe(data) {
  const chips = $("streamChips");
  chips.innerHTML = "";
  const labels = { video: "视频", audio: "音频", subtitle: "字幕" };
  const streams = data.streams || [];
  const textSubStreams = streams.filter(
    (s) => s.kind === "subtitle" && s.text && !s.forced
  );
  const audioStreams = streams.filter((s) => s.kind === "audio");
  const recSub =
    textSubStreams.find((s) => s.lang === "en") || textSubStreams[0] || null;
  const recAudio =
    audioStreams.find((s) => s.lang === "en") ||
    audioStreams.find((s) => s.default) ||
    audioStreams[0] ||
    null;

  const subSelect = $("subtitleSelect");
  subSelect.innerHTML = '<option value="">自动选择</option>';
  for (const stream of textSubStreams) {
    const option = document.createElement("option");
    option.value = String(stream.index);
    option.textContent = `#${stream.index} · ${stream.codec} · ${stream.lang_name || "未知"}`;
    subSelect.appendChild(option);
  }

  const audioSelect = $("audioSelect");
  audioSelect.innerHTML = '<option value="">自动选择</option>';
  for (const stream of audioStreams) {
    const option = document.createElement("option");
    option.value = String(stream.index);
    option.textContent =
      `#${stream.index} · ${stream.codec} · ${stream.lang_name || "未知"}` +
      (stream.layout ? ` · ${stream.layout}` : "");
    audioSelect.appendChild(option);
  }

  for (const stream of streams) {
    if (!labels[stream.kind]) continue;
    const chip = document.createElement("span");
    chip.className = `chip ${stream.kind}`;
    if (stream.kind === "subtitle" && !stream.text) chip.classList.add("disabled");
    const recommended =
      (stream.kind === "subtitle" && recSub && stream.index === recSub.index) ||
      (stream.kind === "audio" && recAudio && stream.index === recAudio.index);
    if (recommended) chip.classList.add("recommended");

    const strong = document.createElement("strong");
    strong.textContent = `${labels[stream.kind]} #${stream.index}`;
    chip.appendChild(strong);

    const parts = [stream.codec];
    if (stream.kind === "video" && stream.width && stream.height) {
      parts.push(`${stream.width}×${stream.height}`);
    }
    if (stream.kind === "audio") {
      if (stream.layout) parts.push(stream.layout);
      else if (stream.channels) parts.push(`${stream.channels}ch`);
    }
    if (stream.lang_name) parts.push(stream.lang_name);
    if (stream.kind === "subtitle" && !stream.text) parts.push("图形字幕");
    if (stream.forced) parts.push("强制");
    chip.appendChild(document.createTextNode(` · ${parts.join(" · ")}`));
    if (recommended) {
      const rec = document.createElement("em");
      rec.className = "rec";
      rec.textContent = "推荐";
      chip.appendChild(rec);
    }
    chip.title = stream.describe || "";
    chips.appendChild(chip);
  }

  const meta = $("metaRow");
  for (const text of [data.duration_text]) {
    if (!text) continue;
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = text;
    meta.appendChild(badge);
  }

  const hint = $("startHint");
  if (!audioStreams.length) {
    hint.textContent = "该文件没有音频轨，无法语音识别";
  } else if (!textSubStreams.length) {
    hint.textContent = "未发现文本字幕，自动模式会使用 Whisper 语音识别";
  } else if (state.selected && state.selected.has_zh) {
    hint.textContent = "已有中文字幕；要重做请勾选“覆盖已有结果”";
  } else {
    hint.textContent = "默认使用推荐字幕轨；没有文本字幕时改用语音识别";
  }
}

function updateExistingBadge() {
  const badge = $("existingBadge");
  if (!state.selected) return;
  if (state.selected.has_zh) {
    badge.textContent = "已有中文";
    badge.className = "badge ok";
  } else {
    badge.textContent = "尚无中文";
    badge.className = "badge";
  }
}

async function startJob() {
  if (!state.selected) {
    toast("请先选择影片", "error");
    return;
  }
  const options = {
    video: state.selected.path,
    mode: $("modeSelect").value,
    model: $("modelSelect").value,
    target_lang: $("targetSelect").value,
    workers: Number($("workersInput").value) || 4,
    bilingual: $("bilingualCheck").checked,
    mux: $("muxCheck").checked,
    force: $("forceCheck").checked,
    subtitle: $("subtitleSelect").value
      ? Number($("subtitleSelect").value)
      : null,
    audio: $("audioSelect").value ? Number($("audioSelect").value) : null,
    proxy: $("proxyInput").value.trim() || null,
    provider: $("providerSelect").value,
    local_url: $("localUrlInput").value.trim() || null,
    local_model: $("localModelInput").value.trim() || null,
    local_batch: Number($("localBatchInput").value) || 10,
  };

  localStorage.setItem("sublens.proxy", options.proxy || "");
  localStorage.setItem("sublens.provider", options.provider);
  localStorage.setItem("sublens.localUrl", options.local_url || "");
  localStorage.setItem("sublens.localModel", options.local_model || "");
  localStorage.setItem("sublens.localBatch", String(options.local_batch));
  if (options.provider === "local" && !options.local_model) {
    toast("请填写本地模型名（需与服务端 /v1/models 返回的 id 一致）", "error");
    return;
  }

  const btn = $("startBtn");
  btn.disabled = true;
  btn.textContent = "启动中…";
  try {
    const data = await api("/api/jobs", { method: "POST", body: options });
    state.job = data.job;
    $("jobCard").classList.remove("hidden");
    renderJob();
    startPolling();
    toast("任务已加入队列", "ok");
  } catch (err) {
    btn.disabled = false;
    btn.textContent = "开始翻译";
    toast(err.message, "error");
  }
}

function startPolling() {
  stopPolling();
  pollJob();
}

function stopPolling() {
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
}

async function pollJob() {
  if (!state.job) return;
  try {
    const data = await api(`/api/jobs/${state.job.id}`);
    state.job = data.job;
    renderJob();
    if (["queued", "running"].includes(state.job.status)) {
      state.pollTimer = setTimeout(pollJob, 900);
    } else {
      state.pollTimer = null;
      $("startBtn").disabled = false;
      $("startBtn").textContent = state.job.status === "done" ? "再次翻译" : "开始翻译";
      if (state.job.status === "done") refreshLocalBadges();
    }
  } catch (err) {
    if (String(err.message || "").includes("任务不存在")) {
      stopPolling();
      if (state.job) {
        state.job.status = "cancelled";
        state.job.stage = "任务记录已失效";
        renderJob();
      }
      $("startBtn").disabled = false;
      $("startBtn").textContent = "开始翻译";
      toast("任务记录已失效（服务可能重启过），请刷新页面", "error");
      return;
    }
    state.pollTimer = setTimeout(pollJob, 2000);
  }
}

function refreshLocalBadges() {
  if (!state.selected || !state.job) return;
  const outputs = state.job.outputs || [];
  if (outputs.some((p) => p.endsWith(".zh.srt") || p.endsWith(".zh-CN.srt"))) {
    state.selected.has_zh = true;
  }
  if (outputs.some((p) => p.endsWith(".zh-en.srt"))) {
    state.selected.has_bilingual = true;
  }
  const updated = state.movies.find((m) => m.path === state.selected.path);
  if (updated) {
    updated.has_zh = state.selected.has_zh;
    updated.has_bilingual = state.selected.has_bilingual;
  }
  updateExistingBadge();
  renderMovies();
}

function renderJob() {
  const job = state.job;
  if (!job) return;
  $("jobCard").classList.remove("hidden");
  const status = $("jobStatus");
  status.textContent = STATUS_TEXT[job.status] || job.status;
  status.className = `job-status ${job.status}`;
  $("jobStage").textContent = job.stage || "";
  $("jobPercent").textContent = `${Math.round(job.percent || 0)}%`;
  $("jobElapsed").textContent = job.elapsed_text || "";

  const wrap = $("progressWrap");
  const bar = $("progressBar");
  if (job.status === "running" && (job.percent || 0) <= 0) {
    wrap.classList.add("indeterminate");
    bar.style.width = "38%";
  } else {
    wrap.classList.remove("indeterminate");
    bar.style.width = `${Math.max(0, Math.min(100, job.percent || 0))}%`;
  }

  const logBox = $("logBox");
  const nearBottom =
    logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 60;
  logBox.textContent = (job.log || []).join("\n");
  if (nearBottom) logBox.scrollTop = logBox.scrollHeight;

  $("cancelBtn").classList.toggle(
    "hidden",
    !["queued", "running"].includes(job.status)
  );
  if (["queued", "running"].includes(job.status)) {
    $("startBtn").disabled = true;
    $("startBtn").textContent = "任务进行中…";
  }

  renderOutputs(job.outputs || []);
}

function renderOutputs(outputs) {
  const container = $("outputs");
  container.innerHTML = "";
  if (!outputs.length) return;
  for (const path of outputs) {
    const row = document.createElement("div");
    row.className = "output-row";

    const icon = document.createElement("span");
    icon.className = "file-ico";
    icon.textContent = path.toLowerCase().endsWith(".mkv") ? "🎬" : "📄";

    const name = document.createElement("span");
    name.className = "file-name";
    name.textContent = path.split(/[\\/]/).pop() || path;
    name.title = path;

    const actions = document.createElement("span");
    actions.className = "file-actions";

    if (/\.(srt|ass|ssa|vtt)$/i.test(path)) {
      const download = document.createElement("a");
      download.className = "btn small ghost";
      download.textContent = "下载";
      download.href = `/api/download?path=${encodeURIComponent(path)}`;
      download.setAttribute("download", "");
      actions.appendChild(download);
    }

    const reveal = document.createElement("button");
    reveal.type = "button";
    reveal.className = "btn small ghost";
    reveal.textContent = "目录";
    reveal.addEventListener("click", () => revealPath(path));
    actions.appendChild(reveal);

    row.append(icon, name, actions);
    container.appendChild(row);
  }
}

async function cancelJob() {
  if (!state.job) return;
  try {
    const data = await api(`/api/jobs/${state.job.id}/cancel`, {
      method: "POST",
      body: {},
    });
    state.job = data.job;
    renderJob();
    toast("已请求取消任务");
  } catch (err) {
    toast(err.message, "error");
  }
}

async function revealPath(path) {
  try {
    await api("/api/reveal", { method: "POST", body: { path } });
    toast("已在资源管理器中打开", "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

async function openPath(path) {
  try {
    await api("/api/open", { method: "POST", body: { path } });
    toast("已用默认播放器打开", "ok");
  } catch (err) {
    toast(err.message, "error");
  }
}

init();
