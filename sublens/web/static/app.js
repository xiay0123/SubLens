"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  config: null,
  movies: [],
  selected: null,
  job: null,
  pollTimer: null,
  toastTimer: null,
  selectedPaths: new Set(),
  expandedGroups: new Set(),
  batch: null,
  batchPollTimer: null,
  batchPollSeq: 0,
  taskJobs: [],
  taskBatches: [],
  taskFilter: "active",
  taskCenterOpen: false,
  taskPollTimer: null,
  taskLoading: false,
  modelMonitorTimer: null,
  modelOnline: false,
  modelControlBusy: false,
  modelControlAction: "",
  modelLastStatus: null,
  view: "single",
  muxBusy: false,
  muxSeq: 0,
  muxCandidates: [],
  muxOutputPath: "",
  muxOutputName: "",
  dirPicker: {
    open: false,
    homePath: "",
    rootPath: "",
    parent: null,
    selected: "",
    expanded: new Set(),
    children: new Map(),
    errors: new Map(),
    loading: new Set(),
    quick: [],
    requestSeq: 0,
    error: "",
  },
};

const STATUS_TEXT = {
  queued: "排队中",
  running: "执行中",
  done: "已完成",
  error: "失败",
  cancelled: "已取消",
  partial: "部分完成",
};
const BATCH_STATUS_TEXT = {
  queued: "排队中",
  running: "批量翻译中",
  done: "全部完成",
  error: "失败",
  cancelled: "已取消",
  partial: "部分完成",
};
const ITEM_STATUS_TEXT = {
  queued: "排队",
  running: "翻译中",
  done: "完成",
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
  btn.textContent = busy ? "扫描中…" : "扫描媒体";
  $("refreshBtn").disabled = busy;
}

async function init() {
  bindEvents();
  startModelMonitor();
  startTaskPolling();
  try {
    state.config = await api("/api/config");
    const saved = localStorage.getItem("sublens.root");
    $("rootInput").value = saved || state.config.default_root || "";
    $("proxyInput").value = localStorage.getItem("sublens.proxy") || "";
    $("providerSelect").value = localStorage.getItem("sublens.provider") || "google";
    $("localUrlInput").value =
      localStorage.getItem("sublens.localUrl") ||
      state.config.local_url_default ||
      "http://127.0.0.1:1234/v1";
    $("localModelInput").value =
      localStorage.getItem("sublens.localModel") ||
      state.config.local_model_default ||
      "";
    $("localBatchInput").value =
      localStorage.getItem("sublens.localBatch") ||
      state.config.local_batch_default ||
      "10";
    if (localStorage.getItem("sublens.reuseExisting") === "0") {
      $("reuseExistingCheck").checked = false;
    }
    $("baiduAppIdInput").value =
      localStorage.getItem("sublens.baiduAppId") ||
      state.config.baidu_app_id_default ||
      "";
    $("baiduMonthlyLimitInput").value =
      localStorage.getItem("sublens.baiduMonthlyLimit") ||
      state.config.baidu_monthly_limit_default ||
      "1000000";
    if (state.config.baidu_credentials_configured) {
      $("baiduSecretKeyInput").placeholder = "已配置本机默认密钥，留空即可";
      $("batchBaiduSecretKeyInput").placeholder = "已配置本机默认密钥，留空即可";
    }
  } catch (err) {
    toast(`无法读取服务配置：${err.message}`, "error");
  }
  applyServerCapabilities();
  syncProviderFields();
  copySingleSettingsToBatch();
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
  if (!autoVideo && !autoJob) {
    await restoreActiveWork();
  }
}

function applyServerCapabilities() {
  const cloudSupported = !!(state.config && state.config.google_cloud_supported);
  $("muxCard").classList.toggle("hidden", !(state.config && state.config.mux_supported));
  const refreshSupported = !!(state.config && state.config.refresh_asr_supported);
  document.querySelectorAll(".refresh-asr-option").forEach((el) => {
    el.classList.toggle("hidden", !refreshSupported);
  });
  if (!cloudSupported) {
    for (const id of ["providerSelect", "batchProviderSelect"]) {
      const select = $(id);
      const option = select.querySelector('option[value="google-cloud"]');
      if (option) option.remove();
      if (select.value === "google-cloud") select.value = "google";
    }
  }
  updateBatchBar();
}

function bindEvents() {
  $("scanBtn").addEventListener("click", () => scan(true));
  $("refreshBtn").addEventListener("click", () => scan(true));
  $("rootInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") scan(true);
  });
  $("searchInput").addEventListener("input", renderMovies);
  $("browseDirsBtn").addEventListener("click", openDirPicker);
  $("dirModalClose").addEventListener("click", closeDirPicker);
  $("dirCancelBtn").addEventListener("click", closeDirPicker);
  $("dirChooseBtn").addEventListener("click", chooseDirAndScan);
  $("dirUpBtn").addEventListener("click", () => {
    if (state.dirPicker.parent) setDirRoot(state.dirPicker.parent, { select: true });
  });
  $("dirHomeBtn").addEventListener("click", () => {
    if (state.dirPicker.homePath) setDirRoot(state.dirPicker.homePath, { select: true });
  });
  $("dirModal").addEventListener("click", (event) => {
    if (event.target === $("dirModal")) closeDirPicker();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.taskCenterOpen) closeTaskCenter();
    else if (event.key === "Escape" && state.dirPicker.open) closeDirPicker();
  });
  $("startBtn").addEventListener("click", startJob);
  $("cancelBtn").addEventListener("click", cancelJob);
  $("muxSubtitleSelect").addEventListener("change", () => {
    hideMuxResult();
    $("muxHint").textContent = muxDefaultHint();
    updateMuxControls();
  });
  $("muxForceCheck").addEventListener("change", hideMuxResult);
  $("muxStartBtn").addEventListener("click", startMuxOnly);
  $("muxRevealBtn").addEventListener("click", () => {
    if (state.muxOutputPath) revealPath(state.muxOutputPath);
  });
  $("revealBtn").addEventListener("click", () => {
    if (state.selected) revealPath(state.selected.path);
  });
  $("playBtn").addEventListener("click", () => {
    if (state.selected) openPath(state.selected.path);
  });
  $("modeSelect").addEventListener("change", () => {
    $("modelSelect").disabled = $("modeSelect").value === "subs";
  });
  $("refreshAsrCheck").addEventListener("change", () => {
    if ($("refreshAsrCheck").checked) $("forceCheck").checked = true;
  });
  $("forceCheck").addEventListener("change", () => {
    if (!$("forceCheck").checked) $("refreshAsrCheck").checked = false;
  });
  $("batchRefreshAsrCheck").addEventListener("change", () => {
    if ($("batchRefreshAsrCheck").checked) $("batchForceCheck").checked = true;
  });
  $("batchForceCheck").addEventListener("change", () => {
    if (!$("batchForceCheck").checked) $("batchRefreshAsrCheck").checked = false;
  });
  $("providerSelect").addEventListener("change", syncProviderFields);
  $("selectAllCheck").addEventListener("change", toggleSelectAllVisible);
  $("clearSelectionBtn").addEventListener("click", clearSelection);
  $("batchOpenBtn").addEventListener("click", openBatchSetup);
  $("batchBackBtn").addEventListener("click", closeBatchView);
  $("batchStartBtn").addEventListener("click", startBatch);
  $("batchCancelBtn").addEventListener("click", cancelBatch);
  $("batchRetryBtn").addEventListener("click", retryBatch);
  $("activeBatchBtn").addEventListener("click", openTaskCenter);
  $("taskModalClose").addEventListener("click", closeTaskCenter);
  $("taskModal").addEventListener("click", (event) => {
    if (event.target === $("taskModal")) closeTaskCenter();
  });
  document.querySelectorAll("[data-task-filter]").forEach((button) => {
    button.addEventListener("click", () => {
      state.taskFilter = button.dataset.taskFilter || "active";
      renderTaskCenter();
    });
  });
  $("batchModeSelect").addEventListener("change", () => {
    $("batchModelSelect").disabled = $("batchModeSelect").value === "subs";
  });
  $("batchProviderSelect").addEventListener("change", syncBatchProviderFields);
  $("monitorToggleBtn").addEventListener("click", () => {
    const open = $("monitorDetails").classList.toggle("hidden") === false;
    $("monitorToggleBtn").setAttribute("aria-expanded", open ? "true" : "false");
    $("monitorToggleBtn").textContent = open ? "收起" : "详情";
  });
  $("modelPowerBtn").addEventListener("click", toggleLocalModel);
  syncProviderFields();
  syncBatchProviderFields();
}

function syncProviderFields() {
  const provider = $("providerSelect").value;
  const local = provider === "local";
  const cloud = provider === "google-cloud";
  const baidu = provider === "baidu";
  const autoLocal = provider === "local-auto";
  const deepseek = provider === "deepseek";
  document.querySelectorAll(".local-field").forEach((el) => {
    el.classList.toggle("hidden", !local);
  });
  document.querySelectorAll(".google-cloud-field").forEach((el) => {
    el.classList.toggle("hidden", !cloud);
  });
  document.querySelectorAll(".baidu-field").forEach((el) => {
    el.classList.toggle("hidden", !baidu);
  });
  document.querySelectorAll(".google-field").forEach((el) => {
    el.classList.toggle("hidden", local || autoLocal || deepseek);
  });
  $("workersInput").disabled = local || baidu || autoLocal || deepseek;
  if (local || baidu || autoLocal || deepseek) {
    $("workersInput").value = "1";
  } else if ($("workersInput").value === "1") {
    $("workersInput").value = "4";
  }
  if (local && !$("localModelInput").value.trim()) {
    $("startHint").textContent =
      "本地模型：先启动 LM Studio / llama.cpp，填好模型名和地址；默认单并发、每批 10 条";
  } else if (cloud && !$("googleApiKeyInput").value.trim()) {
    $("startHint").textContent =
      "官方 Cloud Translation API：需要在 Google Cloud 开通 API 并填写 API Key";
  } else if (baidu && !baiduCredentialsComplete(
    $("baiduAppIdInput").value, $("baiduSecretKeyInput").value
  )) {
    $("startHint").textContent =
      "百度通用文本翻译：填写开放平台 AppID 与密钥；按源语言字符计量，达到每月上限前会自动停止";
  } else if (baidu) {
    $("startHint").textContent =
      "百度通用文本翻译：本机按源语言字符记账，发送请求前预占额度，达到上限即停止";
  } else if (autoLocal) {
    $("startHint").textContent =
      "自动按源语言选择本地模型：英语 → Qwen3.8-27B；日语及其他 → Hy-MT3。切换模型约需 10–25 秒";
  } else if (deepseek) {
    $("startHint").textContent =
      "DeepSeek V4.1 Flash：走本机 DSH/Magpie 网关，不占显存；要求 DSH 正在运行，翻译时自动关闭思考";
  }
}

function baiduCredentialsComplete(appId, secretKey) {
  const app = (appId || "").trim();
  const secret = (secretKey || "").trim();
  if (app && secret) return true;
  const cfg = state.config || {};
  if (!cfg.baidu_credentials_configured) return false;
  const defaultApp = (cfg.baidu_app_id_default || "").trim();
  return (!app && !secret) || (app === defaultApp && !secret);
}

function syncBatchProviderFields() {
  const provider = $("batchProviderSelect").value;
  const local = provider === "local";
  const cloud = provider === "google-cloud";
  const baidu = provider === "baidu";
  const autoLocal = provider === "local-auto";
  const deepseek = provider === "deepseek";
  document.querySelectorAll(".batch-local-field").forEach((el) => {
    el.classList.toggle("hidden", !local);
  });
  document.querySelectorAll(".batch-google-cloud-field").forEach((el) => {
    el.classList.toggle("hidden", !cloud);
  });
  document.querySelectorAll(".batch-baidu-field").forEach((el) => {
    el.classList.toggle("hidden", !baidu);
  });
  document.querySelectorAll(".batch-google-field").forEach((el) => {
    el.classList.toggle("hidden", local || autoLocal || deepseek);
  });
  $("batchWorkersInput").disabled = local || baidu || autoLocal || deepseek;
  if (local || baidu || autoLocal || deepseek) {
    $("batchWorkersInput").value = "1";
  } else if ($("batchWorkersInput").value === "1") {
    $("batchWorkersInput").value = "4";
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
    const existing = new Set(state.movies.map((movie) => movie.path));
    for (const path of [...state.selectedPaths]) {
      if (!existing.has(path)) state.selectedPaths.delete(path);
    }
    const existingGroups = new Set(state.movies.map((movie) => movieGroupKey(movie)));
    for (const key of [...state.expandedGroups]) {
      if (!existingGroups.has(key)) state.expandedGroups.delete(key);
    }
    localStorage.setItem("sublens.root", root);
    if (state.selected) {
      const updated = state.movies.find((m) => m.path === state.selected.path);
      if (updated) {
        state.selected = updated;
        state.expandedGroups.add(movieGroupKey(updated));
      }
    }
    renderMovies();
    $("scanHint").textContent =
      `${data.count} 个视频` +
      (data.truncated ? ` · 仅显示前 ${data.limit || "?"} 个` : " · 按修改时间排序");
  } catch (err) {
    state.movies = [];
    renderMovies();
    $("scanHint").textContent = "扫描失败";
    toast(err.message, "error");
  } finally {
    setScanning(false);
  }
}

function folderName(path) {
  const parts = String(path).split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] || String(path);
}

function movieGroupKey(movie) {
  return movie.group_key || movie.folder_path || movie.folder || movie.path;
}

function movieGroupName(movie) {
  return String(movie.group_name || movie.folder || folderName(movie.path)).trim();
}

function naturalCompare(a, b) {
  return String(a).localeCompare(String(b), "zh-CN", { numeric: true, sensitivity: "base" });
}

function filteredMovies() {
  const keyword = $("searchInput").value.trim().toLowerCase();
  return state.movies.filter((m) => {
    if (!keyword) return true;
    return (
      m.title.toLowerCase().includes(keyword) ||
      m.name.toLowerCase().includes(keyword) ||
      m.folder.toLowerCase().includes(keyword) ||
      movieGroupName(m).toLowerCase().includes(keyword)
    );
  });
}

function getSelectedMovies() {
  return state.movies
    .filter((movie) => state.selectedPaths.has(movie.path))
    .sort((a, b) => naturalCompare(a.path, b.path));
}

function summarizeSelection(selected) {
  const groups = new Map();
  for (const movie of selected) {
    const key = movieGroupKey(movie);
    if (!groups.has(key)) groups.set(key, { name: movieGroupName(movie), count: 0 });
    groups.get(key).count += 1;
  }
  return groups;
}

function updateBatchBar(visibleMovies = filteredMovies()) {
  const selected = getSelectedMovies();
  const visibleSelected = visibleMovies.filter((movie) => state.selectedPaths.has(movie.path)).length;
  const selectAll = $("selectAllCheck");
  selectAll.disabled = visibleMovies.length === 0;
  selectAll.checked = visibleMovies.length > 0 && visibleSelected === visibleMovies.length;
  selectAll.indeterminate = visibleSelected > 0 && visibleSelected < visibleMovies.length;
  $("selectedCount").textContent = `已选 ${selected.length} 集`;
  $("clearSelectionBtn").classList.toggle("hidden", selected.length === 0);
  $("batchOpenBtn").disabled = selected.length === 0;
  const activeBatch = activeBatchForAppend();
  if (activeBatch) {
    $("batchOpenBtn").textContent = selected.length
      ? `追加到当前批次 (${selected.length})`
      : "追加到当前批次";
  } else {
    $("batchOpenBtn").textContent = selected.length
      ? `批量翻译 (${selected.length})`
      : "批量翻译";
  }
}

function appendBatchSupported() {
  return !!(state.config && state.config.append_batch_supported);
}

function activeBatchForAppend() {
  if (!appendBatchSupported()) return null;
  if (state.batch && ["queued", "running"].includes(state.batch.status)) {
    return state.batch;
  }
  return activeTaskBatches()[0] || null;
}

function toggleMovieSelection(path, checked) {
  if (checked) state.selectedPaths.add(path);
  else state.selectedPaths.delete(path);
  renderMovies();
}

function toggleSelectAllVisible() {
  const check = $("selectAllCheck").checked;
  for (const movie of filteredMovies()) {
    if (check) state.selectedPaths.add(movie.path);
    else state.selectedPaths.delete(movie.path);
  }
  renderMovies();
}

function clearSelection() {
  state.selectedPaths.clear();
  renderMovies();
}

function buildMovieGroups(movies) {
  const groups = new Map();
  for (const movie of movies) {
    const key = movieGroupKey(movie);
    let group = groups.get(key);
    if (!group) {
      group = { key, name: movieGroupName(movie), movies: [], folders: new Set(), latest: 0 };
      groups.set(key, group);
    }
    group.movies.push(movie);
    group.folders.add(movie.folder_path || movie.folder || movie.path);
    group.latest = Math.max(group.latest, Number(movie.mtime) || 0);
  }
  for (const group of groups.values()) {
    group.movies.sort((a, b) => naturalCompare(a.path, b.path));
  }
  return groups;
}

function createMovieRow(movie) {
    const row = document.createElement("div");
    row.className = "movie-row";

    const checkLabel = document.createElement("label");
    checkLabel.className = "movie-check";
    checkLabel.title = "加入批量翻译";
    const check = document.createElement("input");
    check.type = "checkbox";
    check.className = "movie-check-input";
    check.checked = state.selectedPaths.has(movie.path);
    check.setAttribute("aria-label", `选择 ${movie.title || movie.name} 加入批量翻译`);
    check.addEventListener("change", () => toggleMovieSelection(movie.path, check.checked));
    checkLabel.appendChild(check);
    row.appendChild(checkLabel);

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
    row.appendChild(item);
    return row;
}

function createSeriesGroup(group, visibleMovies, expanded, searching) {
  const container = document.createElement("div");
  container.className = "series-group";
  const selectedInGroup = group.movies.filter((movie) => state.selectedPaths.has(movie.path)).length;
  if (selectedInGroup) container.classList.add("has-selection");

  const head = document.createElement("div");
  head.className = "series-head";

  const checkLabel = document.createElement("label");
  checkLabel.className = "movie-check series-check";
  checkLabel.title = searching ? "选择本组当前筛选结果" : "加入批量翻译（整组）";
  const check = document.createElement("input");
  check.type = "checkbox";
  check.className = "series-check-input";
  const visibleSelected = visibleMovies.filter((movie) => state.selectedPaths.has(movie.path)).length;
  check.checked = visibleMovies.length > 0 && visibleSelected === visibleMovies.length;
  check.indeterminate = visibleSelected > 0 && visibleSelected < visibleMovies.length;
  check.setAttribute("aria-label", `选择 ${group.name} 的 ${visibleMovies.length} 集加入批量翻译`);
  check.addEventListener("change", () => {
    for (const movie of visibleMovies) {
      if (check.checked) state.selectedPaths.add(movie.path);
      else state.selectedPaths.delete(movie.path);
    }
    renderMovies();
  });
  checkLabel.appendChild(check);

  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "series-toggle";
  toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
  toggle.disabled = searching;
  toggle.title = searching
    ? "清空搜索后可展开或折叠"
    : (expanded ? "折叠这一组" : "展开这一组");
  toggle.addEventListener("click", () => {
    if (searching) return;
    if (state.expandedGroups.has(group.key)) state.expandedGroups.delete(group.key);
    else state.expandedGroups.add(group.key);
    renderMovies();
  });

  const chevron = document.createElement("span");
  chevron.className = "series-chevron";
  chevron.setAttribute("aria-hidden", "true");
  chevron.textContent = "▸";
  const main = document.createElement("span");
  main.className = "series-main";
  const name = document.createElement("span");
  name.className = "series-name";
  name.textContent = group.name;
  name.title = group.name;
  const sub = document.createElement("span");
  sub.className = "series-sub";
  let subText;
  if (searching && visibleMovies.length < group.movies.length) {
    subText = `匹配 ${visibleMovies.length} / ${group.movies.length} 集`;
  } else if (group.folders.size > 1) {
    subText = `${group.folders.size} 季 · ${group.movies.length} 集`;
  } else {
    subText = `${group.movies.length} 集`;
  }
  if (selectedInGroup) subText += ` · 已选 ${selectedInGroup} 集`;
  sub.textContent = subText;
  main.append(name, sub);
  toggle.append(chevron, main);
  head.append(checkLabel, toggle);
  container.appendChild(head);

  if (expanded) {
    const body = document.createElement("div");
    body.className = "series-body";
    for (const movie of visibleMovies) body.appendChild(createMovieRow(movie));
    container.appendChild(body);
  }
  return container;
}

function renderMovies() {
  const list = $("movieList");
  const movies = filteredMovies();
  $("movieCount").textContent = String(movies.length);
  list.innerHTML = "";

  if (!movies.length) {
    const placeholder = document.createElement("div");
    placeholder.className = "list-placeholder";
    placeholder.textContent = $("searchInput").value.trim() ? "没有匹配的影片" : "目录下没有找到视频";
    list.appendChild(placeholder);
    updateBatchBar(movies);
    return;
  }

  const searching = $("searchInput").value.trim().length > 0;
  const allGroups = buildMovieGroups(state.movies);
  const visibleGroups = new Map();
  for (const movie of movies) {
    const key = movieGroupKey(movie);
    if (!visibleGroups.has(key)) visibleGroups.set(key, []);
    visibleGroups.get(key).push(movie);
  }
  const entries = [...visibleGroups.entries()]
    .map(([key, visible]) => ({
      key,
      visible: visible.slice().sort((a, b) => naturalCompare(a.path, b.path)),
      group: allGroups.get(key),
    }))
    .filter((entry) => entry.group)
    .sort((a, b) => (b.group.latest - a.group.latest) || naturalCompare(a.group.name, b.group.name));

  for (const entry of entries) {
    if (entry.group.movies.length > 1) {
      const expanded = searching || state.expandedGroups.has(entry.key);
      list.appendChild(createSeriesGroup(entry.group, entry.visible, expanded, searching));
    } else {
      for (const movie of entry.visible) list.appendChild(createMovieRow(movie));
    }
  }
  updateBatchBar(movies);
}

async function selectMovie(movie) {
  state.view = "single";
  state.selected = movie;
  state.expandedGroups.add(movieGroupKey(movie));
  stopPolling();
  state.job = null;
  renderMovies();

  $("emptyState").classList.add("hidden");
  $("batchView").classList.add("hidden");
  $("detail").classList.remove("hidden");
  $("videoTitle").textContent = movie.title || movie.name;
  $("videoPath").textContent = movie.path;
  $("jobCard").classList.add("hidden");
  $("outputs").innerHTML = "";
  $("logBox").textContent = "";
  resetMuxPanel();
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
    renderMuxCandidates(data.sidecar_subtitles || [], data.mux_output_name || "");
  } catch (err) {
    $("streamChips").innerHTML = "";
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = `探测失败：${err.message}`;
    $("streamChips").appendChild(chip);
    renderMuxCandidates([], "");
    $("muxHint").textContent = "探测失败，无法查找同目录字幕文件";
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
  const reuseExisting = $("reuseExistingCheck").checked && !$("forceCheck").checked;
  if (reuseExisting) {
    hint.textContent = "已有中文优先：有内嵌中文则跳过；只有外挂中文则原地封装；都没有才翻译";
  } else if (!audioStreams.length) {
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
    reuse_existing_subs: $("reuseExistingCheck").checked,
    force: $("forceCheck").checked,
    refresh_asr: $("refreshAsrCheck").checked,
    subtitle: $("subtitleSelect").value
      ? Number($("subtitleSelect").value)
      : null,
    audio: $("audioSelect").value ? Number($("audioSelect").value) : null,
    proxy: $("proxyInput").value.trim() || null,
    provider: $("providerSelect").value,
    api_key: $("googleApiKeyInput").value.trim() || null,
    baidu_app_id: $("baiduAppIdInput").value.trim() || null,
    baidu_secret_key: $("baiduSecretKeyInput").value.trim() || null,
    baidu_monthly_limit: Number($("baiduMonthlyLimitInput").value) || 1000000,
    local_url: $("localUrlInput").value.trim() || null,
    local_model: $("localModelInput").value.trim() || null,
    local_batch: Number($("localBatchInput").value) || 10,
  };

  localStorage.setItem("sublens.proxy", options.proxy || "");
  localStorage.setItem("sublens.provider", options.provider);
  localStorage.setItem("sublens.reuseExisting", options.reuse_existing_subs ? "1" : "0");
  localStorage.setItem("sublens.localUrl", options.local_url || "");
  localStorage.setItem("sublens.localModel", options.local_model || "");
  localStorage.setItem("sublens.localBatch", String(options.local_batch));
  localStorage.setItem("sublens.baiduAppId", options.baidu_app_id || "");
  localStorage.setItem("sublens.baiduMonthlyLimit", String(options.baidu_monthly_limit || 1000000));
  if (options.provider === "local" && !options.local_model) {
    toast("请填写本地模型名（需与服务端 /v1/models 返回的 id 一致）", "error");
    return;
  }
  if (options.provider === "google-cloud" && !options.api_key) {
    toast("请填写 Google Cloud API Key", "error");
    return;
  }
  if (options.provider === "baidu" && !baiduCredentialsComplete(options.baidu_app_id, options.baidu_secret_key)) {
    toast("请填写百度翻译 AppID 和密钥", "error");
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
    loadTasks();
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

/* ---------- 只封装字幕（不翻译） ---------- */

function hideMuxResult() {
  state.muxOutputPath = "";
  $("muxResult").classList.add("hidden");
  $("muxResultName").textContent = "";
  $("muxResultSub").textContent = "";
}

function muxDefaultHint() {
  if (!state.muxCandidates.length) {
    return "同目录下没有找到外挂字幕（支持 .srt / .ass / .ssa / .vtt）。";
  }
  if (!$("muxSubtitleSelect").value) {
    return "未找到与视频同名的字幕，请从下拉列表手动选择。";
  }
  const item = state.muxCandidates.find((x) => x.path === $("muxSubtitleSelect").value);
  return item && item.match
    ? "已自动匹配同名字幕，可直接一键封装。"
    : "当前为手动选择的字幕文件。";
}

function updateMuxControls() {
  const sel = $("muxSubtitleSelect");
  const hasSelection = !!sel.value;
  sel.disabled = state.muxBusy || state.muxCandidates.length === 0;
  $("muxForceCheck").disabled = state.muxBusy;
  $("muxStartBtn").disabled = state.muxBusy || !hasSelection;
  $("muxStartBtn").textContent = state.muxBusy ? "正在封装…" : "只封装字幕（不翻译）";
  if (hasSelection && state.selected) {
    const fallbackName = `${state.selected.name.replace(/\.[^.]+$/, "")}.mux.mkv`;
    $("muxOutputHint").textContent =
      `输出：${state.muxOutputName || fallbackName}（新文件，不修改原视频）`;
  } else {
    $("muxOutputHint").textContent = "输出：-";
  }
}

function resetMuxPanel() {
  state.muxSeq += 1;
  state.muxBusy = false;
  state.muxCandidates = [];
  state.muxOutputName = "";
  hideMuxResult();
  $("muxSubtitleSelect").innerHTML = '<option value="">正在查找同目录字幕…</option>';
  $("muxSubtitleSelect").disabled = true;
  $("muxForceCheck").checked = false;
  $("muxHint").textContent = "";
  $("muxOutputHint").textContent = "输出：-";
  $("muxStartBtn").disabled = true;
  $("muxStartBtn").textContent = "只封装字幕（不翻译）";
}

function renderMuxCandidates(sidecars, outputName) {
  state.muxCandidates = sidecars || [];
  state.muxOutputName = outputName || "";
  hideMuxResult();
  const sel = $("muxSubtitleSelect");
  sel.innerHTML = "";
  if (!state.muxCandidates.length) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "同目录没有找到外挂字幕";
    sel.appendChild(option);
    $("muxHint").textContent =
      "同目录下没有找到外挂字幕（支持 .srt / .ass / .ssa / .vtt）。";
    updateMuxControls();
    return;
  }
  const matched = state.muxCandidates.filter((item) => item.match);
  const others = state.muxCandidates.filter((item) => !item.match);
  const addOption = (parent, item) => {
    const option = document.createElement("option");
    option.value = item.path;
    option.textContent = `${item.name}（${String(item.ext || "").toUpperCase()} · ${item.size_text || ""}）`;
    option.title = item.path;
    parent.appendChild(option);
  };
  if (!matched.length) {
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "同名字幕未找到，请手动选择…";
    sel.appendChild(placeholder);
  }
  if (matched.length) {
    const group = document.createElement("optgroup");
    group.label = "同名字幕（自动匹配）";
    for (const item of matched) addOption(group, item);
    sel.appendChild(group);
  }
  if (others.length) {
    const group = document.createElement("optgroup");
    group.label = matched.length ? "同目录其他字幕" : "同目录字幕";
    for (const item of others) addOption(group, item);
    sel.appendChild(group);
  }
  sel.value = matched.length ? matched[0].path : "";
  $("muxHint").textContent = muxDefaultHint();
  updateMuxControls();
}

async function startMuxOnly() {
  if (!state.selected || state.muxBusy) return;
  const subtitle = $("muxSubtitleSelect").value;
  if (!subtitle) {
    toast("请先选择一个外挂字幕文件", "error");
    return;
  }
  const movie = state.selected;
  const seq = ++state.muxSeq;
  state.muxBusy = true;
  hideMuxResult();
  updateMuxControls();
  $("muxHint").textContent = "正在封装字幕，视频/音频原样复制，请稍候…";
  let outcome = "";
  let success = false;
  try {
    const data = await api("/api/mux", {
      method: "POST",
      body: { video: movie.path, subtitle, force: $("muxForceCheck").checked },
    });
    if (seq !== state.muxSeq) {
      toast(`封装完成：${data.output_name}`, "ok");
      return;
    }
    state.muxBusy = false;
    state.muxOutputPath = data.output;
    $("muxResultName").textContent = data.output_name;
    $("muxResultName").title = data.output;
    $("muxResultSub").textContent =
      `${data.output_size_text || ""} · 字幕：${data.subtitle_name || ""}`;
    $("muxResult").classList.remove("hidden");
    outcome = "封装完成：新 MKV 已生成，原视频未改动。";
    success = true;
    toast(`封装完成：${data.output_name}`, "ok");
  } catch (err) {
    if (seq !== state.muxSeq) {
      toast(err.message, "error");
      return;
    }
    outcome = `封装失败：${err.message}`;
    toast(err.message, "error");
  } finally {
    if (seq === state.muxSeq) {
      state.muxBusy = false;
      updateMuxControls();
      $("muxHint").textContent = outcome;
      if (!success) hideMuxResult();
    }
  }
}

/* ---------- 整部番剧批量翻译 ---------- */

function copySingleSettingsToBatch() {
  $("batchModeSelect").value = $("modeSelect").value;
  $("batchModelSelect").value = $("modelSelect").value;
  $("batchProviderSelect").value = $("providerSelect").value;
  $("batchGoogleApiKeyInput").value = $("googleApiKeyInput").value;
  $("batchBaiduAppIdInput").value = $("baiduAppIdInput").value;
  $("batchBaiduSecretKeyInput").value = $("baiduSecretKeyInput").value;
  $("batchBaiduMonthlyLimitInput").value = $("baiduMonthlyLimitInput").value;
  $("batchLocalModelInput").value = $("localModelInput").value;
  $("batchLocalUrlInput").value = $("localUrlInput").value;
  $("batchLocalBatchInput").value = $("localBatchInput").value;
  $("batchTargetSelect").value = $("targetSelect").value;
  $("batchWorkersInput").value = $("workersInput").value;
  $("batchProxyInput").value = $("proxyInput").value;
  $("batchBilingualCheck").checked = $("bilingualCheck").checked;
  $("batchMuxCheck").checked = $("muxCheck").checked;
  $("batchReuseExistingCheck").checked = $("reuseExistingCheck").checked;
  $("batchForceCheck").checked = $("forceCheck").checked;
  $("batchRefreshAsrCheck").checked = $("refreshAsrCheck").checked;
  $("batchModelSelect").disabled = $("batchModeSelect").value === "subs";
  syncBatchProviderFields();
}

function renderBatchSetup(selected) {
  const groups = summarizeSelection(selected);
  const singleGroup = groups.size === 1;
  const name = singleGroup
    ? [...groups.values()][0].name
    : `批量翻译 · ${selected.length} 集`;
  $("batchTitle").textContent = singleGroup ? `${name} · 批量翻译` : name;
  $("batchSubtitle").textContent = singleGroup
    ? `${name} · ${selected.length} 集 · 按文件名顺序逐集执行`
    : `${groups.size} 个番剧分组 · ${selected.length} 集 · 按文件名顺序逐集执行`;
  $("batchTotalBadge").textContent = `${selected.length} 集`;
  $("batchFolderBadge").textContent = singleGroup ? `番剧：${name}` : `${groups.size} 个分组`;
  $("batchSetupCard").classList.remove("hidden");
  $("batchProgressCard").classList.add("hidden");
  const existing = selected.filter((movie) => movie.has_zh).length;
  let hint = "已有中文字幕优先：内嵌中文跳过，外挂中文原地封装，其余翻译";
  if (existing) hint += `（已检测到 ${existing} 集有外挂中文字幕）`;
  $("batchStartHint").textContent = `${hint}。`;
  $("batchStartBtn").disabled = false;
  $("batchStartBtn").textContent = "开始批量翻译";
}

function openBatchSetup() {
  if (
    state.batch &&
    ["queued", "running"].includes(state.batch.status) &&
    !appendBatchSupported()
  ) {
    toast("当前批量任务尚未结束，完成后才能创建新的批量任务", "error");
    showBatchView(state.batch.id);
    return;
  }
  const selected = getSelectedMovies();
  if (!selected.length) {
    toast("请先在左侧勾选要翻译的视频", "error");
    return;
  }
  const activeBatch = activeBatchForAppend();
  if (activeBatch) {
    appendSelectedToBatch(activeBatch, selected);
    return;
  }
  state.batch = null;
  state.view = "batch";
  updateActiveBatchButton();
  copySingleSettingsToBatch();
  renderBatchSetup(selected);
  $("emptyState").classList.add("hidden");
  $("detail").classList.add("hidden");
  $("batchView").classList.remove("hidden");
  document.querySelector(".main").scrollTop = 0;
}

async function appendSelectedToBatch(activeBatch, selected) {
  const btn = $("batchOpenBtn");
  btn.disabled = true;
  btn.textContent = "正在追加…";
  try {
    const data = await api(`/api/batches/${activeBatch.id}/append`, {
      method: "POST",
      body: { videos: selected.map((movie) => movie.path) },
    });
    state.batch = data.batch;
    state.selectedPaths.clear();
    renderMovies();
    if (data.added > 0) {
      toast(
        `已追加 ${data.added} 集到当前批次末尾` +
          (data.duplicates ? `，跳过 ${data.duplicates} 个重复项` : ""),
        "ok"
      );
      await showBatchView(data.batch.id);
      loadTasks();
    } else {
      toast("所选影片都在当前批次中，没有需要追加的新集", "error");
      if (state.view === "batch" && state.batch && state.batch.id === data.batch.id) {
        renderBatch();
      }
      updateBatchBar();
    }
  } catch (err) {
    toast(err.message, "error");
    updateBatchBar();
  }
}

async function showBatchView(batchId) {
  if (!batchId) return;
  if (!state.batch || state.batch.id !== batchId) {
    try {
      const data = await api(`/api/batches/${batchId}`);
      state.batch = data.batch;
    } catch (err) {
      toast(err.message, "error");
      return;
    }
  }
  state.view = "batch";
  $("emptyState").classList.add("hidden");
  $("detail").classList.add("hidden");
  $("batchView").classList.remove("hidden");
  renderBatch();
  if (["queued", "running"].includes(state.batch.status)) startBatchPolling();
  document.querySelector(".main").scrollTop = 0;
}

function closeBatchView() {
  state.view = "single";
  $("batchView").classList.add("hidden");
  if (state.selected) {
    $("detail").classList.remove("hidden");
    $("emptyState").classList.add("hidden");
  } else {
    $("detail").classList.add("hidden");
    $("emptyState").classList.remove("hidden");
  }
}

function readBatchOptions() {
  return {
    mode: $("batchModeSelect").value,
    model: $("batchModelSelect").value,
    target_lang: $("batchTargetSelect").value,
    workers: Number($("batchWorkersInput").value) || 4,
    bilingual: $("batchBilingualCheck").checked,
    mux: $("batchMuxCheck").checked,
    reuse_existing_subs: $("batchReuseExistingCheck").checked,
    force: $("batchForceCheck").checked,
    refresh_asr: $("batchRefreshAsrCheck").checked,
    proxy: $("batchProxyInput").value.trim() || null,
    provider: $("batchProviderSelect").value,
    api_key: $("batchGoogleApiKeyInput").value.trim() || null,
    baidu_app_id: $("batchBaiduAppIdInput").value.trim() || null,
    baidu_secret_key: $("batchBaiduSecretKeyInput").value.trim() || null,
    baidu_monthly_limit: Number($("batchBaiduMonthlyLimitInput").value) || 1000000,
    local_url: $("batchLocalUrlInput").value.trim() || null,
    local_model: $("batchLocalModelInput").value.trim() || null,
    local_batch: Number($("batchLocalBatchInput").value) || 10,
  };
}

function persistBatchPrefs(options) {
  localStorage.setItem("sublens.proxy", options.proxy || "");
  localStorage.setItem("sublens.provider", options.provider);
  localStorage.setItem("sublens.reuseExisting", options.reuse_existing_subs ? "1" : "0");
  localStorage.setItem("sublens.localUrl", options.local_url || "");
  localStorage.setItem("sublens.localModel", options.local_model || "");
  localStorage.setItem("sublens.localBatch", String(options.local_batch));
  localStorage.setItem("sublens.baiduAppId", options.baidu_app_id || "");
  localStorage.setItem("sublens.baiduMonthlyLimit", String(options.baidu_monthly_limit || 1000000));
}

async function startBatch() {
  const selected = getSelectedMovies();
  if (!selected.length) {
    toast("请先在左侧勾选要翻译的视频", "error");
    return;
  }
  const options = readBatchOptions();
  if (options.provider === "local" && !options.local_model) {
    toast("请填写本地模型名（需与服务端 /v1/models 返回的 id 一致）", "error");
    return;
  }
  if (options.provider === "google-cloud" && !options.api_key) {
    toast("请填写 Google Cloud API Key", "error");
    return;
  }
  if (options.provider === "baidu" && !baiduCredentialsComplete(options.baidu_app_id, options.baidu_secret_key)) {
    toast("请填写百度翻译 AppID 和密钥", "error");
    return;
  }
  persistBatchPrefs(options);
  const btn = $("batchStartBtn");
  btn.disabled = true;
  btn.textContent = "正在创建批量任务…";
  try {
    const groups = summarizeSelection(selected);
    const name = groups.size === 1
      ? [...groups.values()][0].name
      : `批量翻译（${selected.length} 集）`;
    const data = await api("/api/batches", {
      method: "POST",
      body: { ...options, videos: selected.map((movie) => movie.path), name },
    });
    state.batch = data.batch;
    state.view = "batch";
    renderBatch();
    updateActiveBatchButton();
    startBatchPolling();
    loadTasks();
    toast(`已加入批量队列：共 ${data.batch.counts.total} 集`, "ok");
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "开始批量翻译";
  }
}

function stopBatchPolling() {
  state.batchPollSeq += 1;
  if (state.batchPollTimer) {
    clearTimeout(state.batchPollTimer);
    state.batchPollTimer = null;
  }
}

function startBatchPolling() {
  stopBatchPolling();
  pollBatch(state.batchPollSeq);
}

async function pollBatch(seq) {
  if (!state.batch || seq !== state.batchPollSeq) return;
  const batchId = state.batch.id;
  try {
    const data = await api(`/api/batches/${batchId}`);
    if (seq !== state.batchPollSeq || !state.batch || state.batch.id !== batchId) return;
    state.batch = data.batch;
    renderBatch();
    if (["queued", "running"].includes(state.batch.status)) {
      state.batchPollTimer = setTimeout(() => pollBatch(seq), 1000);
    } else {
      state.batchPollTimer = null;
      applyBatchOutputs();
      updateActiveBatchButton();
      onBatchFinished();
    }
  } catch (err) {
    if (seq !== state.batchPollSeq) return;
    if (String(err.message || "").includes("不存在")) {
      stopBatchPolling();
      state.batch = null;
      updateActiveBatchButton();
      if (state.view === "batch") closeBatchView();
      toast("批量任务记录已失效（服务可能重启过）", "error");
    } else {
      state.batchPollTimer = setTimeout(() => pollBatch(seq), 2000);
    }
  }
}

function onBatchFinished() {
  if (!state.batch) return;
  const counts = state.batch.counts || {};
  if (counts.error) {
    toast(`批量任务结束：${counts.error} 集失败，可打开批量任务重试`, "error");
  } else if (counts.cancelled) {
    toast(`批量任务已取消：完成 ${counts.done - (counts.skipped || 0)} 集`, "ok");
  } else {
    toast(`批量任务完成：共 ${counts.total} 集`, "ok");
  }
}

function applyBatchOutputs() {
  if (!state.batch || !state.batch.items) return;
  let changed = false;
  for (const item of state.batch.items) {
    const movie = state.movies.find((m) => m.path === item.video);
    if (!movie) continue;
    const outputs = item.outputs || [];
    if (outputs.some((p) => /\.zh(?:-CN)?\.srt$/i.test(p)) && !movie.has_zh) {
      movie.has_zh = true;
      changed = true;
    }
    if (outputs.some((p) => /\.zh-en\.srt$/i.test(p)) && !movie.has_bilingual) {
      movie.has_bilingual = true;
      changed = true;
    }
  }
  if (changed) renderMovies();
}

function updateActiveBatchButton() {
  renderTaskCenterButton();
}

function videoFolderName(videoPath) {
  const cut = Math.max(videoPath.lastIndexOf("\\"), videoPath.lastIndexOf("/"));
  return cut > 0 ? folderName(videoPath.slice(0, cut)) : "";
}

function appendBatchStat(label, value, cls = "") {
  const stat = document.createElement("span");
  stat.className = `batch-stat ${cls}`.trim();
  const strong = document.createElement("strong");
  strong.textContent = String(value);
  stat.append(strong, document.createTextNode(label));
  $("batchStats").appendChild(stat);
}

function renderBatch() {
  const batch = state.batch;
  if (!batch) return;
  const counts = batch.counts || {};
  const total = counts.total || 0;
  const items = batch.items || [];
  const runningIndex = items.findIndex((item) => item.status === "running");
  const running = runningIndex >= 0 ? items[runningIndex] : null;

  $("batchSetupCard").classList.add("hidden");
  $("batchProgressCard").classList.remove("hidden");
  $("batchTitle").textContent = batch.name || "批量翻译";
  $("batchSubtitle").textContent =
    `${total} 集 · 逐集执行 · 每集自动选轨 · 创建于 ${new Date(batch.created * 1000).toLocaleString("zh-CN")}`;
  $("batchTotalBadge").textContent = `${total} 集`;
  const groups = [
    ...new Set(items.map((item) => item.group_name || videoFolderName(item.video)).filter(Boolean)),
  ];
  $("batchFolderBadge").textContent =
    groups.length === 1 ? `番剧：${groups[0]}` : (groups.length > 1 ? `${groups.length} 个分组` : "-");

  const status = $("batchStatus");
  status.textContent = BATCH_STATUS_TEXT[batch.status] || batch.status;
  status.className = `job-status ${batch.status}`;
  if (running) {
    $("batchStage").textContent =
      `第 ${runningIndex + 1}/${total} 集 · ${running.video_name} · ${running.stage || "处理中"}`;
  } else if (batch.status === "queued") {
    $("batchStage").textContent = "等待开始";
  } else if (batch.status === "done") {
    $("batchStage").textContent = counts.skipped
      ? `全部完成，其中 ${counts.skipped} 集已有中文字幕被跳过`
      : "全部完成";
  } else if (batch.status === "partial") {
    $("batchStage").textContent = "部分完成，可重试失败集";
  } else if (batch.status === "cancelled") {
    $("batchStage").textContent = "已取消";
  } else if (batch.status === "error") {
    $("batchStage").textContent = "批量任务失败";
  } else {
    $("batchStage").textContent = "";
  }
  const percent = Math.max(0, Math.min(100, Number(batch.percent) || 0));
  $("batchPercent").textContent = `${Math.round(percent)}%`;
  $("batchElapsed").textContent = batch.elapsed_text || "";
  const wrap = $("batchProgressWrap");
  wrap.classList.toggle("indeterminate", batch.status === "running" && percent <= 0);
  $("batchProgressBar").style.width = `${percent}%`;

  $("batchStats").innerHTML = "";
  appendBatchStat("总计", total);
  appendBatchStat("成功", Math.max(0, (counts.done || 0) - (counts.skipped || 0)), "ok");
  if (counts.skipped) appendBatchStat("跳过", counts.skipped);
  if (counts.running) appendBatchStat("进行中", counts.running);
  appendBatchStat("排队", counts.queued || 0);
  appendBatchStat("失败", counts.error || 0, counts.error ? "err" : "");
  if (counts.cancelled) appendBatchStat("已取消", counts.cancelled, "warn");

  const batchList = $("batchList");
  batchList.innerHTML = "";
  items.forEach((item, index) => {
    const row = document.createElement("div");
    row.className = `batch-item ${item.status}`;
    if (item.skipped) row.classList.add("skipped");

    const num = document.createElement("span");
    num.className = "batch-num";
    num.textContent = String(index + 1).padStart(2, "0");

    const main = document.createElement("div");
    main.className = "batch-item-main";
    const name = document.createElement("span");
    name.className = "batch-item-name";
    name.textContent = item.video_name;
    name.title = item.video;
    const sub = document.createElement("span");
    sub.className = "batch-item-sub";
    let subText = "";
    if (item.status === "error") subText = item.error || "失败";
    else if (item.status === "running") subText = `${item.stage || "处理中"} · ${Math.round(item.percent || 0)}%`;
    else if (item.status === "queued") subText = "等待执行";
    else if (item.status === "cancelled") subText = item.stage || "已取消";
    else if (item.skipped) subText = "已有中文字幕，已跳过";
    else if (item.status === "done") {
      const outputs = (item.outputs || []).map((p) => String(p).split(/[\\/]/).pop());
      subText = outputs.length ? outputs.join(" · ") : "完成";
    }
    sub.textContent = subText;
    sub.title = subText;
    main.append(name, sub);

    const badge = document.createElement("span");
    badge.className = `job-status ${item.status}`;
    badge.textContent = item.skipped ? "已跳过" : (ITEM_STATUS_TEXT[item.status] || item.status);
    row.append(num, main, badge);
    batchList.appendChild(row);
  });

  const active = ["queued", "running"].includes(batch.status);
  $("batchCancelBtn").classList.toggle("hidden", !active);
  $("batchCancelBtn").disabled = false;
  const canRetry = !active && (counts.error || 0) > 0;
  $("batchRetryBtn").classList.toggle("hidden", !canRetry);
  $("batchRetryBtn").disabled = false;
  $("batchActionHint").textContent = active
    ? (appendBatchSupported()
      ? "可在左侧继续勾选影片，再点“追加到当前批次”；追加的集排在队尾并沿用本批设置。"
      : "队列会逐集串行执行；可返回选集或刷新页面，再点顶部“任务中心”查看进度。")
    : (canRetry ? "失败集不会阻塞其它集数，全部结束后可一键重试。" : "");
  updateActiveBatchButton();
  updateBatchBar();
}

async function cancelBatch() {
  if (!state.batch) return;
  const btn = $("batchCancelBtn");
  btn.disabled = true;
  try {
    const data = await api(`/api/batches/${state.batch.id}/cancel`, {
      method: "POST",
      body: {},
    });
    state.batch = data.batch;
    renderBatch();
    updateActiveBatchButton();
    if (["queued", "running"].includes(state.batch.status)) {
      if (!state.batchPollTimer) startBatchPolling();
      toast("已请求取消整批任务");
    } else {
      stopBatchPolling();
      toast("批量任务已取消", "ok");
    }
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

async function retryBatch() {
  if (!state.batch) return;
  const btn = $("batchRetryBtn");
  btn.disabled = true;
  try {
    const data = await api(`/api/batches/${state.batch.id}/retry`, {
      method: "POST",
      body: {},
    });
    state.batch = data.batch;
    state.view = "batch";
    renderBatch();
    updateActiveBatchButton();
    startBatchPolling();
    toast(`已创建重试批次：${data.batch.counts.total} 集`, "ok");
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
  }
}

/* ---------- 统一任务中心 ---------- */

function activeSingleJobs() {
  return state.taskJobs.filter(
    (job) => !job.batch_id && ["queued", "running"].includes(job.status)
  );
}

function activeTaskBatches() {
  return state.taskBatches.filter((batch) => ["queued", "running"].includes(batch.status));
}

function renderTaskCenterButton() {
  const btn = $("activeBatchBtn");
  const singles = activeSingleJobs();
  const batches = activeTaskBatches();
  const runningSingle = singles.find((job) => job.status === "running");
  const runningBatch = batches.find((batch) => batch.status === "running");
  const activeCount = singles.length + batches.length;
  btn.classList.remove("hidden");
  $("activeBatchLabel").textContent = activeCount ? `任务中心 (${activeCount})` : "任务中心";
  $("activeBatchDot").className = `live-dot ${
    runningSingle || runningBatch ? "busy" : activeCount ? "partial" : "done"
  }`;
  btn.title = runningSingle
    ? `正在执行：${runningSingle.video_name || "单集任务"}`
    : runningBatch
      ? `正在执行：${runningBatch.name || "批量任务"}`
      : activeCount
        ? `${activeCount} 个任务等待或执行中`
        : "查看单集和批量任务";
}

async function loadTasks() {
  if (state.taskLoading) return false;
  state.taskLoading = true;
  try {
    const [jobsData, batchesData] = await Promise.all([
      api("/api/jobs"),
      api("/api/batches"),
    ]);
    state.taskJobs = Array.isArray(jobsData.jobs) ? jobsData.jobs : [];
    state.taskBatches = Array.isArray(batchesData.batches) ? batchesData.batches : [];
    renderTaskCenterButton();
    if (state.config) updateBatchBar();
    if (state.taskCenterOpen) renderTaskCenter();
    return true;
  } catch (err) {
    if (state.taskCenterOpen) {
      $("taskSummary").textContent = `任务读取失败：${err.message}`;
      $("taskList").innerHTML = '<div class="task-empty">暂时无法读取任务，请稍后重试。</div>';
    }
    return false;
  } finally {
    state.taskLoading = false;
  }
}

function startTaskPolling() {
  if (state.taskPollTimer) return;
  const poll = async () => {
    await loadTasks();
    state.taskPollTimer = window.setTimeout(poll, 2500);
  };
  poll();
}

function openTaskCenter() {
  state.taskCenterOpen = true;
  $("taskModal").classList.remove("hidden");
  renderTaskCenter();
  loadTasks();
  $("taskModalClose").focus();
}

function closeTaskCenter() {
  state.taskCenterOpen = false;
  $("taskModal").classList.add("hidden");
}

function taskEntries() {
  const singles = state.taskJobs
    .filter((job) => !job.batch_id)
    .map((job) => ({
      kind: "single",
      id: job.id,
      title: job.video_name || "单集任务",
      status: job.status,
      stage: job.stage || "等待执行",
      percent: Number(job.percent) || 0,
      elapsed: job.elapsed_text || "",
      created: Number(job.created) || 0,
      video: job.video || "",
    }));
  const batches = state.taskBatches.map((batch) => {
    const counts = batch.counts || {};
    const total = counts.total || 0;
    const finished = (counts.done || 0) + (counts.error || 0) + (counts.cancelled || 0);
    return {
      kind: "batch",
      id: batch.id,
      title: batch.name || "批量任务",
      status: batch.status,
      stage:
        batch.status === "queued"
          ? "等待开始"
          : batch.status === "running"
            ? `${finished}/${total} 集已处理`
            : `${finished}/${total} 集 · ${BATCH_STATUS_TEXT[batch.status] || batch.status}`,
      percent: Number(batch.percent) || 0,
      elapsed: batch.elapsed_text || "",
      created: Number(batch.created) || 0,
      video: "",
    };
  });
  const rank = { running: 0, queued: 1 };
  return [...singles, ...batches].sort((a, b) => {
    const ar = rank[a.status] ?? 2;
    const br = rank[b.status] ?? 2;
    if (ar !== br) return ar - br;
    return ar < 2 ? a.created - b.created : b.created - a.created;
  });
}

function renderTaskCenter() {
  if (!state.taskCenterOpen) return;
  const allEntries = taskEntries();
  const activeCount = allEntries.filter((entry) => ["queued", "running"].includes(entry.status)).length;
  const runningCount = allEntries.filter((entry) => entry.status === "running").length;
  $("taskSummary").textContent =
    `${runningCount} 个执行中 · ${Math.max(0, activeCount - runningCount)} 个等待 · ${allEntries.length} 条任务记录`;

  document.querySelectorAll("[data-task-filter]").forEach((button) => {
    button.classList.toggle("active", button.dataset.taskFilter === state.taskFilter);
  });
  let entries = allEntries.filter((entry) => {
    if (state.taskFilter === "active") return ["queued", "running"].includes(entry.status);
    if (state.taskFilter === "single" || state.taskFilter === "batch") {
      return entry.kind === state.taskFilter;
    }
    return true;
  });
  entries = entries.slice(0, 40);

  const list = $("taskList");
  list.innerHTML = "";
  if (!entries.length) {
    const empty = document.createElement("div");
    empty.className = "task-empty";
    empty.textContent =
      state.taskFilter === "active"
        ? "当前没有进行中或排队的任务。点击“全部”查看历史。"
        : "没有符合条件的任务。";
    list.appendChild(empty);
    return;
  }

  for (const entry of entries) {
    const row = document.createElement("div");
    row.className = `task-row ${entry.status}`;
    const kind = document.createElement("span");
    kind.className = `task-kind ${entry.kind}`;
    kind.textContent = entry.kind === "single" ? "单集" : "批量";

    const main = document.createElement("div");
    main.className = "task-main";
    const title = document.createElement("div");
    title.className = "task-title";
    title.textContent = entry.title;
    title.title = entry.video || entry.title;
    const sub = document.createElement("div");
    sub.className = "task-sub";
    const percent = entry.status === "running" ? ` · ${Math.round(entry.percent)}%` : "";
    sub.textContent = `${entry.stage}${percent}${entry.elapsed ? ` · ${entry.elapsed}` : ""}`;
    main.append(title, sub);

    const status = document.createElement("span");
    status.className = `job-status ${entry.status}`;
    status.textContent =
      entry.kind === "batch"
        ? BATCH_STATUS_TEXT[entry.status] || entry.status
        : STATUS_TEXT[entry.status] || entry.status;

    const open = document.createElement("button");
    open.type = "button";
    open.className = "btn small ghost task-open";
    open.textContent = "查看";
    open.addEventListener("click", async () => {
      open.disabled = true;
      try {
        if (entry.kind === "batch") {
          closeTaskCenter();
          await showBatchView(entry.id);
        } else {
          await openSingleTask(entry.id);
        }
      } finally {
        open.disabled = false;
      }
    });
    row.append(kind, main, status, open);
    list.appendChild(row);
  }
}

async function openSingleTask(jobId) {
  try {
    const data = await api(`/api/jobs/${jobId}`);
    const job = data.job;
    closeTaskCenter();
    let movie = state.movies.find((item) => item.path === job.video);
    if (!movie) {
      const outputs = job.outputs || [];
      movie = {
        path: job.video,
        name: job.video_name || "单集任务",
        title: job.video_name || "单集任务",
        folder: videoFolderName(job.video || ""),
        size_text: "",
        mtime: null,
        has_zh: outputs.some((path) => /\.zh(?:-CN)?\.srt$/i.test(path)),
        has_bilingual: outputs.some((path) => /\.zh-en\.srt$/i.test(path)),
      };
    }
    await selectMovie(movie);
    state.job = job;
    $("jobCard").classList.remove("hidden");
    renderJob();
    if (["queued", "running"].includes(job.status)) startPolling();
    document.querySelector(".main").scrollTop = 0;
  } catch (err) {
    toast(`无法打开任务：${err.message}`, "error");
  }
}

async function restoreActiveWork() {
  await loadTasks();
  const runningSingle = activeSingleJobs()
    .filter((job) => job.status === "running")
    .sort((a, b) => (a.created || 0) - (b.created || 0))[0];
  if (runningSingle) {
    await openSingleTask(runningSingle.id);
    return;
  }
  const runningBatch = activeTaskBatches().find((batch) => batch.status === "running");
  if (runningBatch) {
    await showBatchView(runningBatch.id);
    return;
  }
  const queued = [
    ...activeSingleJobs()
      .filter((job) => job.status === "queued")
      .map((job) => ({ kind: "single", id: job.id, created: job.created || 0 })),
    ...activeTaskBatches()
      .filter((batch) => batch.status === "queued")
      .map((batch) => ({ kind: "batch", id: batch.id, created: batch.created || 0 })),
  ].sort((a, b) => a.created - b.created);
  if (!queued.length) return;
  if (queued[0].kind === "single") await openSingleTask(queued[0].id);
  else await showBatchView(queued[0].id);
}

/* ---------- 目录树选择器 ---------- */

function renderDirQuick() {
  const list = $("dirQuickList");
  list.innerHTML = "";
  const quick = state.dirPicker.quick || [];
  if (!quick.length) {
    const span = document.createElement("span");
    span.className = "hint";
    span.textContent = "暂无可用位置";
    list.appendChild(span);
    return;
  }
  for (const path of quick) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "dir-quick-chip";
    chip.textContent = path;
    chip.title = path;
    chip.addEventListener("click", () => setDirRoot(path, { select: true }));
    list.appendChild(chip);
  }
}

function dirEmptyNode(text, isError = false) {
  const el = document.createElement("div");
  el.className = `dir-empty${isError ? " error" : ""}`;
  el.textContent = text;
  return el;
}

function buildDirNode(entry, depth, isRoot = false) {
  const dp = state.dirPicker;
  const node = document.createElement("div");
  node.className = `dir-node${isRoot ? " root" : ""}`;
  node.dataset.path = entry.path;
  node.setAttribute("role", "treeitem");
  const expanded = dp.expanded.has(entry.path);
  node.setAttribute("aria-expanded", expanded ? "true" : "false");

  const row = document.createElement("div");
  row.className = "dir-node-row";
  if (dp.selected === entry.path) row.classList.add("selected");
  row.style.paddingLeft = `${Math.min(depth, 12) * 16}px`;

  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "dir-toggle";
  toggle.textContent = expanded ? "▾" : "▸";
  toggle.title = expanded ? "折叠子目录" : "展开子目录";
  toggle.setAttribute("aria-label", `${expanded ? "折叠" : "展开"} ${isRoot ? entry.path : entry.name}`);
  toggle.addEventListener("click", (event) => {
    event.stopPropagation();
    toggleDirNode(entry.path);
  });

  const nameBtn = document.createElement("button");
  nameBtn.type = "button";
  nameBtn.className = "dir-name-btn";
  nameBtn.title = isRoot ? entry.path : `${entry.name}\n${entry.path}`;
  const icon = document.createElement("span");
  icon.className = "dir-folder-icon";
  icon.setAttribute("aria-hidden", "true");
  icon.textContent = "📁";
  const text = document.createElement("span");
  text.className = "dir-node-text";
  text.textContent = isRoot ? entry.path : entry.name;
  nameBtn.append(icon, text);
  nameBtn.addEventListener("click", () => {
    dp.selected = entry.path;
    renderDirPicker();
  });
  nameBtn.addEventListener("dblclick", () => {
    dp.selected = entry.path;
    toggleDirNode(entry.path);
  });

  row.append(toggle, nameBtn);
  node.appendChild(row);

  if (expanded) {
    const children = document.createElement("div");
    children.className = "dir-children";
    children.setAttribute("role", "group");
    if (dp.loading.has(entry.path) || (!dp.children.has(entry.path) && !dp.errors.has(entry.path))) {
      children.appendChild(dirEmptyNode("正在读取子目录…"));
    } else if (dp.errors.has(entry.path)) {
      children.appendChild(dirEmptyNode(`读取失败：${dp.errors.get(entry.path)}`, true));
    } else {
      const dirs = dp.children.get(entry.path) || [];
      if (!dirs.length) children.appendChild(dirEmptyNode("没有子目录"));
      for (const child of dirs) children.appendChild(buildDirNode(child, depth + 1, false));
    }
    node.appendChild(children);
  }
  return node;
}

function renderDirPicker() {
  const dp = state.dirPicker;
  const tree = $("dirTree");
  const keepScroll = tree.scrollTop;
  $("dirLocationPath").textContent = dp.rootPath || "-";
  $("dirLocationPath").title = dp.rootPath || "";
  $("dirSelectedPath").textContent = dp.selected || "还没有选择";
  $("dirSelectedPath").title = dp.selected || "";
  $("dirChooseBtn").disabled = !dp.selected;
  $("dirUpBtn").disabled = !dp.parent;
  $("dirHomeBtn").disabled = !dp.homePath || dp.homePath === dp.rootPath;
  tree.innerHTML = "";
  if (dp.error) {
    tree.appendChild(dirEmptyNode(dp.error, true));
    tree.scrollTop = 0;
    return;
  }
  if (!dp.rootPath) {
    tree.appendChild(dirEmptyNode("正在读取目录…"));
    return;
  }
  tree.appendChild(buildDirNode({ name: dp.rootPath, path: dp.rootPath }, 0, true));
  tree.scrollTop = keepScroll;
}

async function toggleDirNode(path) {
  const dp = state.dirPicker;
  if (dp.expanded.has(path)) {
    dp.expanded.delete(path);
    renderDirPicker();
    return;
  }
  dp.expanded.add(path);
  const seq = dp.requestSeq;
  const needsLoad = !dp.children.has(path) && !dp.loading.has(path);
  if (!needsLoad) {
    renderDirPicker();
    return;
  }
  dp.loading.add(path);
  dp.errors.delete(path);
  renderDirPicker();
  try {
    const data = await api(`/api/dirs?path=${encodeURIComponent(path)}`);
    if (seq !== dp.requestSeq || !dp.open) return;
    dp.children.set(path, data.dirs || []);
  } catch (err) {
    if (seq !== dp.requestSeq || !dp.open) return;
    dp.errors.set(path, err.message || "读取失败");
  } finally {
    if (seq === dp.requestSeq && dp.open) {
      dp.loading.delete(path);
      renderDirPicker();
    }
  }
}

async function setDirRoot(path, options = {}) {
  const dp = state.dirPicker;
  const seq = ++dp.requestSeq;
  dp.rootPath = path;
  dp.parent = null;
  dp.selected = options.select ? path : "";
  dp.expanded = new Set();
  dp.children = new Map();
  dp.errors = new Map();
  dp.loading = new Set();
  dp.error = "";
  if (options.home) dp.homePath = path;
  renderDirPicker();
  try {
    const data = await api(`/api/dirs?path=${encodeURIComponent(path)}`);
    if (seq !== dp.requestSeq || !dp.open) return;
    dp.rootPath = data.path || path;
    if (options.home) dp.homePath = dp.rootPath;
    if (options.select) dp.selected = dp.rootPath;
    dp.parent = data.parent || null;
    dp.children.set(dp.rootPath, data.dirs || []);
    dp.expanded.add(dp.rootPath);
    renderDirPicker();
  } catch (err) {
    if (seq !== dp.requestSeq || !dp.open) return;
    if (options.fallback && path !== options.fallback) {
      toast("目录不可访问，已从默认位置开始", "error");
      await setDirRoot(options.fallback, { home: true, select: true });
      return;
    }
    dp.error = err.message || "无法读取目录";
    dp.selected = "";
    renderDirPicker();
  }
}

async function openDirPicker() {
  const dp = state.dirPicker;
  if (dp.open) return;
  dp.open = true;
  $("dirModal").classList.remove("hidden");
  const inputPath = $("rootInput").value.trim();
  const fallback = (state.config && state.config.default_root) || "";
  const initial = [inputPath, ...((state.config && state.config.roots) || [])].filter(Boolean);
  dp.quick = [...new Set(initial)];
  renderDirQuick();
  const start = inputPath || fallback;
  if (!start) {
    dp.error = "没有可浏览的目录，请先填写媒体目录";
    renderDirPicker();
    return;
  }
  await setDirRoot(start, { home: true, select: true, fallback });
  try {
    const data = await api("/api/dirs");
    if (!dp.open) return;
    dp.quick = [...new Set([inputPath, ...(data.roots || []), ...(data.drives || [])].filter(Boolean))];
    renderDirQuick();
  } catch (err) {
    /* 保留初始常用位置 */
  }
}

function closeDirPicker() {
  const dp = state.dirPicker;
  dp.open = false;
  dp.requestSeq += 1;
  $("dirModal").classList.add("hidden");
}

function chooseDirAndScan() {
  const path = state.dirPicker.selected;
  if (!path) return;
  closeDirPicker();
  $("rootInput").value = path;
  scan(true);
}

function monitorNumber(value, digits = 0) {
  if (value === null || value === undefined || value === "") return "—";
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return number.toFixed(digits);
}

function monitorSpeed(value) {
  if (value === null || value === undefined) return "—";
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return Math.abs(number) >= 100 ? String(Math.round(number)) : number.toFixed(1);
}

function updateModelPowerButton(data) {
  const btn = $("modelPowerBtn");
  if (!btn) return;
  const online = !!data.online;
  const control = data.control || {};
  const busy = !!state.modelControlBusy || !!control.busy;
  const action = state.modelControlBusy ? state.modelControlAction : (control.action || "");
  const activeJobs = Number(data.active_jobs) || 0;
  btn.classList.toggle("primary", !online);
  btn.classList.toggle("ghost", online);
  if (busy) {
    btn.disabled = true;
    btn.textContent =
      action === "start" ? "启动中…" : action === "stop" ? "关闭中…" : "处理中…";
    btn.title = control.message || (action === "start" ? "正在启动本地模型…" : "正在关闭本地模型…");
  } else if (activeJobs > 0) {
    btn.disabled = true;
    btn.textContent = online ? "关闭模型" : "启动模型";
    btn.title = `还有 ${activeJobs} 个任务正在运行或排队，任务结束后才能切换模型`;
  } else {
    btn.disabled = false;
    btn.textContent = online ? "关闭模型" : "启动模型";
    btn.title = online ? "关闭本地模型服务，释放显存" : "启动本地模型服务（Hy-MT3）";
  }
}

async function toggleLocalModel() {
  if (state.modelControlBusy) return;
  const action = state.modelOnline ? "stop" : "start";
  state.modelControlBusy = true;
  state.modelControlAction = action;
  if (state.modelLastStatus) updateModelPowerButton(state.modelLastStatus);
  else updateModelPowerButton({ online: state.modelOnline });
  try {
    const data = await api(`/api/model/${action}`, { method: "POST", body: {} });
    state.modelOnline = !!data.online;
    if (state.modelLastStatus) {
      state.modelLastStatus.online = state.modelOnline;
      if (state.modelLastStatus.control) {
        state.modelLastStatus.control.busy = false;
      }
    }
    toast(
      data.message || (action === "start" ? "本地模型已启动" : "本地模型已关闭"),
      "ok"
    );
  } catch (err) {
    toast(err.message || "模型操作失败", "error");
  } finally {
    state.modelControlBusy = false;
    state.modelControlAction = "";
    if (state.modelLastStatus) updateModelPowerButton(state.modelLastStatus);
    else updateModelPowerButton({ online: state.modelOnline });
  }
}

function renderModelMonitor(data) {
  const online = !!data.online;
  state.modelOnline = online;
  state.modelLastStatus = data;
  const model = data.model || null;
  const gpu = data.gpu || {};
  const timing = data.timing || {};
  const latest = timing.latest || null;
  const average = timing.average || null;
  const busy = !!(online && model && model.busy);
  const dot = $("monitorDot");
  dot.className = `live-dot ${online ? (busy ? "busy" : "done") : "offline"}`;
  $("monitorModelName").textContent =
    online && model
      ? `${model.id || "本地模型"}${model.quant ? ` · ${model.quant}` : ""}`
      : "模型服务未连接";
  const stateEl = $("monitorState");
  stateEl.textContent = online ? (busy ? "生成中" : "空闲") : "离线";
  stateEl.className = `monitor-state ${online ? (busy ? "busy" : "") : "offline"}`.trim();
  updateModelPowerButton(data);

  const gpuOk = !!gpu.available;
  const set = (id, text) => {
    $(id).textContent = text;
  };
  set("monitorGenTps", latest ? monitorSpeed(latest.gen_tps) : "—");
  set("monitorTtft", latest ? monitorNumber(latest.ttft_ms, latest.ttft_ms < 100 ? 1 : 0) : "—");
  set(
    "monitorVram",
    gpuOk && gpu.vram_used_mb != null ? monitorNumber(gpu.vram_used_mb / 1024, 1) : "—"
  );
  set(
    "monitorVramTotal",
    gpuOk && gpu.vram_total_mb != null
      ? `/ ${monitorNumber(gpu.vram_total_mb / 1024, 1)} GB`
      : "/ —"
  );
  set("monitorGpuUtil", gpuOk ? monitorNumber(gpu.gpu_util, 0) : "—");
  set("monitorTemp", gpuOk ? monitorNumber(gpu.temp_c, 0) : "—");

  let contextSlot = "—";
  if (online && model) {
    contextSlot = `${model.ctx || "—"} ctx · ${model.slots || 1} 槽 · ${busy ? "生成中" : "空闲"}`;
    if (data.slot && data.slot.busy) {
      contextSlot += ` · prompt ${data.slot.prompt_tokens || 0} tok`;
    }
  }
  set("monitorCtxSlot", contextSlot);
  set("monitorPromptTps", latest ? `${monitorNumber(latest.prompt_tps, 0)} tok/s` : "—");
  set(
    "monitorLastGen",
    latest ? `${latest.gen_tokens} tok / ${monitorNumber(latest.gen_ms, 0)} ms` : "—"
  );
  set("monitorLastTtft", latest ? `${monitorNumber(latest.ttft_ms, 1)} ms` : "—");
  set(
    "monitorAvgGen",
    average ? `${monitorNumber(average.gen_tps, 1)} tok/s（${average.requests} 次）` : "—"
  );
  set("monitorAvgTtft", average ? `${monitorNumber(average.ttft_ms, 1)} ms` : "—");
  set(
    "monitorPower",
    gpuOk && gpu.power_w != null
      ? `${monitorNumber(gpu.power_w, 1)} / ${monitorNumber(gpu.power_limit_w, 0)} W`
      : "—"
  );
  set(
    "monitorFanClock",
    gpuOk
      ? `${monitorNumber(gpu.fan_percent, 0)}% · ${monitorNumber(gpu.clock_graphics_mhz, 0)} / ${monitorNumber(gpu.clock_memory_mhz, 0)} MHz`
      : "—"
  );

  const checkedAt = data.checked_at || Date.now() / 1000;
  set(
    "monitorUpdated",
    `更新于 ${new Date(checkedAt * 1000).toLocaleTimeString("zh-CN")}${online ? "" : " · 服务未连接"}`
  );

  const recent = Array.isArray(timing.recent) ? timing.recent.slice().reverse() : [];
  const container = $("monitorRecent");
  container.replaceChildren();
  const header = document.createElement("div");
  header.className = "monitor-recent-row head";
  for (const label of ["任务", "输入 tok", "输出 tok", "首字 ms", "生成 tok/s", "总耗时 ms"]) {
    const span = document.createElement("span");
    span.textContent = label;
    header.appendChild(span);
  }
  container.appendChild(header);
  if (!recent.length) {
    const empty = document.createElement("div");
    empty.className = "hint";
    empty.textContent = "还没有请求统计（完成一次本地翻译后出现）";
    container.appendChild(empty);
  } else {
    for (const item of recent) {
      const row = document.createElement("div");
      row.className = "monitor-recent-row";
      const values = [
        item.task_id,
        item.prompt_tokens,
        item.gen_tokens,
        monitorNumber(item.ttft_ms, 1),
        monitorNumber(item.gen_tps, 1),
        monitorNumber(item.total_ms, 0),
      ];
      for (const value of values) {
        const span = document.createElement("span");
        span.textContent = String(value);
        row.appendChild(span);
      }
      container.appendChild(row);
    }
  }
}

async function pollModelMonitor() {
  try {
    let status;
    try {
      status = await api("/api/model-status");
    } catch (apiError) {
      // 兼容未重启的旧进程：临时监控进程会把同样结构写入静态 JSON。
      status = await api(`/static/model-status.json?t=${Date.now()}`);
    }
    renderModelMonitor(status);
  } catch {
    renderModelMonitor({ online: false, checked_at: Date.now() / 1000, gpu: {}, timing: {} });
  }
  state.modelMonitorTimer = window.setTimeout(pollModelMonitor, 1500);
}

function startModelMonitor() {
  if (state.modelMonitorTimer) return;
  pollModelMonitor();
}

init();
