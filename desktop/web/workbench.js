import { renderMarkdown } from "./markdown.js";
import { normalizeServiceOrigin } from "./shared.js";
import { historyDateRange, historyPreferenceKey, isHistoryRunRecord, parseHistorySelection } from "./history_date_filter.mjs";

const $ = (selector) => document.querySelector(selector);
const form = $("#chatForm");
const input = $("#messageInput");
const messages = $("#messages");
const connection = $("#connection");
const connectionText = $("#connectionText");
const connectionHost = $("#connectionHost");
const retryConnectionButton = $("#retryConnectionButton");
const sendButton = $("#sendButton");
const executionModeSelect = $("#executionModeSelect");
const workingDirectoryButton = $("#workingDirectoryButton");
const workingDirectoryName = $("#workingDirectoryName");
const workingDirectoryAnnouncement = $("#workingDirectoryAnnouncement");
const pauseButton = $("#pauseButton");
const cancelButton = $("#cancelButton");
const newChatButton = $("#newChatButton");
const sidebarSettingsButton = $("#sidebarSettingsButton");
const settingsDialog = $("#settingsDialog");
const themeSelect = $("#themeSelect");
const memoryDialog = $("#memoryDialog");
const memoryScope = $("#memoryScope");
const memorySearchInput = $("#memorySearchInput");
const clearMemoriesButton = $("#clearMemoriesButton");
const memoryStatus = $("#memoryStatus");
const memoryList = $("#memoryList");
const memoryForm = $("#memoryForm");
const memoryId = $("#memoryId");
const memoryRevision = $("#memoryRevision");
const memoryType = $("#memoryType");
const memoryExpirationPolicy = $("#memoryExpirationPolicy");
const memoryContent = $("#memoryContent");
const openMemorySettingsButton = $("#openMemorySettingsButton");
const openWorkspaceRulesButton = $("#openWorkspaceRulesButton");
const workspaceRulesDialog = $("#workspaceRulesDialog");
const closeWorkspaceRulesDialogButton = $("#closeWorkspaceRulesDialog");
const workspaceRulesPath = $("#workspaceRulesPath");
const workspaceRulesStatus = $("#workspaceRulesStatus");
const workspaceRulesForm = $("#workspaceRulesForm");
const workspaceBlockedPaths = $("#workspaceBlockedPaths");
const workspaceReadOnlyPaths = $("#workspaceReadOnlyPaths");
const workspaceInstructions = $("#workspaceInstructions");
const openSkillsSettingsButton = $("#openSkillsSettingsButton");
const skillsDialog = $("#skillsDialog");
const closeSkillsDialogButton = $("#closeSkillsDialog");
const skillsStatus = $("#skillsStatus");
const installSkillButton = $("#installSkillButton");
const skillInstallForm = $("#skillInstallForm");
const skillInstallSourceInput = $("#skillInstallSourceInput");
const skillInstallIdInput = $("#skillInstallIdInput");
const skillInstallUrlInput = $("#skillInstallUrlInput");
const cancelInstallSkillButton = $("#cancelInstallSkillButton");
const newSkillButton = $("#newSkillButton");
const skillForm = $("#skillForm");
const skillSourceInput = $("#skillSourceInput");
const skillIdInput = $("#skillIdInput");
const skillContentInput = $("#skillContentInput");
const skillEnabledInput = $("#skillEnabledInput");
const cancelSkillFormButton = $("#cancelSkillFormButton");
const skillsList = $("#skillsList");
const openMcpSettingsButton = $("#openMcpSettingsButton");
const mcpDialog = $("#mcpDialog");
const closeMcpDialogButton = $("#closeMcpDialog");
const mcpStatus = $("#mcpStatus");
const newMcpButton = $("#newMcpButton");
const newMcpSecretButton = $("#newMcpSecretButton");
const mcpSecretForm = $("#mcpSecretForm");
const mcpSecretNameInput = $("#mcpSecretNameInput");
const mcpSecretValueInput = $("#mcpSecretValueInput");
const mcpSecretsList = $("#mcpSecretsList");
const cancelMcpSecretButton = $("#cancelMcpSecretButton");
const mcpForm = $("#mcpForm");
const mcpNameInput = $("#mcpNameInput");
const mcpTransportInput = $("#mcpTransportInput");
const mcpHttpFields = $("#mcpHttpFields");
const mcpUrlInput = $("#mcpUrlInput");
const mcpHeadersInput = $("#mcpHeadersInput");
const mcpStdioFields = $("#mcpStdioFields");
const mcpCommandInput = $("#mcpCommandInput");
const mcpArgsInput = $("#mcpArgsInput");
const mcpEnvInput = $("#mcpEnvInput");
const mcpEnabledInput = $("#mcpEnabledInput");
const cancelMcpFormButton = $("#cancelMcpFormButton");
const mcpList = $("#mcpList");
const sidebarTasksButton = $("#sidebarTasksButton");
const tasksDialog = $("#tasksDialog");
const closeTasksDialogButton = $("#closeTasksDialog");
const tasksAuthHint = $("#tasksAuthHint");
const tasksStatus = $("#tasksStatus");
const newTaskButton = $("#newTaskButton");
const taskForm = $("#taskForm");
const taskNameInput = $("#taskNameInput");
const taskCronInput = $("#taskCronInput");
const taskInstructionInput = $("#taskInstructionInput");
const taskAllowWriteInput = $("#taskAllowWriteInput");
const taskAllowExternalReadInput = $("#taskAllowExternalReadInput");
const taskEnabledInput = $("#taskEnabledInput");
const cancelTaskFormButton = $("#cancelTaskFormButton");
const tasksList = $("#tasksList");
const workspaceUploadInput = $("#workspaceUploadInput");
const workspaceUploadButton = $("#workspaceUploadButton");
const composerAttachments = $("#composerAttachments");
const sessionSearchInput = $("#sessionSearchInput");
const sessionSearchClear = $("#sessionSearchClear");
const usageCostBadge = $("#usageCostBadge");
const usageRunTokens = $("#usageRunTokens");
const usageRunCached = $("#usageRunCached");
const usageRunDuration = $("#usageRunDuration");
const usageRunCost = $("#usageRunCost");
const usageThreadTokens = $("#usageThreadTokens");
const usageThreadDuration = $("#usageThreadDuration");
const usageThreadCost = $("#usageThreadCost");
const artifactPreviewDialog = $("#artifactPreviewDialog");
const artifactPreviewTitle = $("#artifactPreviewTitle");
const artifactPreviewMeta = $("#artifactPreviewMeta");
const artifactPreviewBody = $("#artifactPreviewBody");
const closeArtifactPreviewDialogButton = $("#closeArtifactPreviewDialog");
const openHistorySettingsButton = $("#openHistorySettingsButton");
const closeMemoryDialogButton = $("#closeMemoryDialog");
const newMemoryButton = $("#newMemoryButton");
const cancelMemoryEditButton = $("#cancelMemoryEditButton");
const historyDialog = $("#historyDialog");
const historyScope = $("#historyScope");
const historyScopeHint = $("#historyScopeHint");
const sessionHistoryList = $("#sessionHistoryList");
const sessionHistoryStatus = $("#sessionHistoryStatus");
const sessionHistoryLoadMoreButton = $("#sessionHistoryLoadMoreButton");
const historyList = $("#historyList");
const historyStatus = $("#historyStatus");
const historyDateStart = $("#historyDateStart");
const historyDateEnd = $("#historyDateEnd");
const historyDateClear = $("#historyDateClear");
const refreshHistoryButton = $("#refreshHistoryButton");
const exportChatButton = $("#exportChatButton");
const clearHistoryButton = $("#clearHistoryButton");
const closeHistoryButton = $("#closeHistoryButton");
const historyLoadMoreButton = $("#historyLoadMoreButton");
const logSearchInput = $("#logSearchInput");
const logSourceSelect = $("#logSourceSelect");
const logSearchButton = $("#logSearchButton");
const logExportJsonlButton = $("#logExportJsonlButton");
const logExportCsvButton = $("#logExportCsvButton");
const logSearchStatus = $("#logSearchStatus");
const logSearchList = $("#logSearchList");
const closeSettingsDialogButton = $("#closeSettingsDialog");
const openModelSettingsButton = $("#openModelSettingsButton");
const openServiceSettingsButton = $("#openServiceSettingsButton");
const openTaskReportButton = $("#openTaskReportButton");
const taskReportDialog = $("#taskReportDialog");
const taskReportStatus = $("#taskReportStatus");
const taskReportSelect = $("#taskReportSelect");
const taskDeliveryModeSelect = $("#taskDeliveryModeSelect");
const taskBranchOptions = $("#taskBranchOptions");
const taskBranchNameInput = $("#taskBranchNameInput");
const taskCommitMessageInput = $("#taskCommitMessageInput");
const taskReportBody = $("#taskReportBody");
const refreshTaskReportButton = $("#refreshTaskReportButton");
const syncTaskReportButton = $("#syncTaskReportButton");
const closeTaskReportDialogButton = $("#closeTaskReportDialog");
const sidebarConnection = $("#sidebarConnection");
const sidebarConnectionText = $("#sidebarConnectionText");
const sidebarConnectionUrl = $("#sidebarConnectionUrl");
const sidebarRetryButton = $("#sidebarRetryButton");
const sidebarProjectName = $("#sidebarProjectName");
const sidebarProjectPath = $("#sidebarProjectPath");
const sidebarProject = $("#sidebarProject");
const sidebarDirectoryCollapse = $("#sidebarDirectoryCollapse");
const sidebarChooseDirectory = $("#sidebarChooseDirectory");
const sidebarSavedDirectories = $("#sidebarSavedDirectories");
const directoryDialog = $("#directoryDialog");
const directoryChoices = $("#directoryChoices");
const directoryContextMenu = $("#directoryContextMenu");
const removeDirectoryMenuItem = $("#removeDirectoryMenuItem");
const sidebarThreadList = $("#sidebarThreadList");
const sidebarThreadStatus = $("#sidebarThreadStatus");
const sidebarThreadExpandButton = $("#sidebarThreadExpandButton");
const SIDEBAR_INITIAL_THREADS = 6;
const SIDEBAR_EXPAND_STEP = 12;
let sidebarThreadLimit = SIDEBAR_INITIAL_THREADS;
let sidebarHasMoreThreads = false;
const taskStatusCard = $("#taskStatusCard");
const taskStateBadge = $("#taskStateBadge");
const taskStateDescription = $("#taskStateDescription");
const taskStateIcon = $("#taskStateIcon");
const taskProgressTrack = $("#taskProgressTrack");
const sidebarToggleButton = $("#sidebarToggleButton");
const railToggleButton = $("#railToggleButton");
const railCloseButton = $("#railCloseButton");
const previewServiceBar = $("#previewServiceBar");
const previewServiceLabel = $("#previewServiceLabel");
const previewServiceOpen = $("#previewServiceOpen");
const previewServiceStop = $("#previewServiceStop");
let activePreviewService = null;
const inlineTodoCards = new Map();
let currentPlanVersion = 0;
let currentPlanTodos = [];
const recentTaskList = $("#recentTaskList");
const artifactList = $("#artifactList");
const refreshArtifactsButton = $("#refreshArtifactsButton");
const engineeringCheckBadge = $("#engineeringCheckBadge");
const engineeringCheckRow = $("#engineeringCheckRow");
const engineeringCheckCmd = $("#engineeringCheckCmd");
const engineeringCheckMeta = $("#engineeringCheckMeta");
const engineeringJumpCheckBtn = $("#engineeringJumpCheckBtn");
const engineeringEmpty = $("#engineeringEmpty");
const engineeringFileList = $("#engineeringFileList");
const engineeringState = {
  runId: null,
  files: new Map(),
  lastCheck: null,
  previewCache: new Map(),
};
let socket = null;
let connectPromise = null;
let serviceOrigin = window.location.origin;
let serviceAccessToken = null;
let activeRunId = null;
let threadId = null;
let currentAssistantBubble = null;
let currentTask = null;
const recentTasks = [];
const toolCards = new Map();
const toolRecordGroups = new Map();
const activeStepToolGroups = new Map();
let liveThinkingEl = null;
let liveThinkingTimer = null;
let liveThinkingStartedAt = 0;
const pendingApprovals = new Map();
const approvalPanel = $("#approvalPanel");
let currentWorkingDirectory = "";
let savedDirectories = [];
let sessionHistoryOffset = 0;
let sessionHistoryHasMore = false;
let sessionHistoryLoading = false;
let historyOffset = 0;
let historyHasMore = false;
let historyLoading = false;
let historyGeneration = 0;
let historyReloadPending = false;
let memoryRecords = [];
let sidebarRequest = 0;
let recoveryRequest = 0;
let historyWatchTimer = null;

function stopHistoryRunWatch() {
  if (historyWatchTimer) {
    clearInterval(historyWatchTimer);
    historyWatchTimer = null;
  }
}

function parseStartedAtMs(raw) {
  if (typeof raw === "number" && Number.isFinite(raw)) {
    return raw > 1e12 ? raw : Math.round(raw * 1000);
  }
  if (typeof raw === "string" && raw.trim()) {
    const num = Number(raw);
    if (Number.isFinite(num)) return num > 1e12 ? num : Math.round(num * 1000);
    const parsed = Date.parse(raw);
    if (Number.isFinite(parsed)) return parsed;
  }
  return Date.now();
}

function startHistoryRunWatch(run, scope, requestToken) {
  stopHistoryRunWatch();
  if (!run?.run_id) return;
  const isSchedule = run.trigger === "schedule" || run.trigger_source === "schedule";
  const baseLabel = isSchedule ? "定时任务后台执行中…" : "后台执行中…";

  const liveGroup = document.createElement("section");
  liveGroup.className = "tool-record-group";
  liveGroup.dataset.state = "running";
  liveGroup.hidden = true;
  const liveDetails = document.createElement("details");
  liveDetails.open = false;
  const liveSummary = document.createElement("summary");
  liveSummary.className = "tool-record-summary";
  const liveTitle = document.createElement("span");
  liveTitle.className = "tool-record-title";
  liveTitle.textContent = "执行过程";
  const liveMeta = document.createElement("span");
  liveMeta.className = "tool-record-meta";
  const liveCaret = document.createElement("span");
  liveCaret.className = "tool-record-caret";
  liveCaret.setAttribute("aria-hidden", "true");
  liveCaret.textContent = "⌄";
  liveSummary.append(liveTitle, liveMeta, liveCaret);
  const liveList = document.createElement("div");
  liveList.className = "tool-record-list";
  liveDetails.append(liveSummary, liveList);
  liveGroup.append(liveDetails);
  messages.append(liveGroup);

  liveThinkingStartedAt = parseStartedAtMs(run.started_at);
  updateLiveThinking(baseLabel);
  if (typeof setTaskState === "function") {
    setTaskState("running", `${baseLabel}，完成后将自动刷新结果。`);
  }

  let afterSeq = 0;
  const stepEntries = new Map();
  const stepOrder = [];
  let statusHint = "";
  let autoOpened = false;

  const renderSteps = () => {
    if (!stepOrder.length) return;
    liveGroup.hidden = false;
    if (!autoOpened) {
      liveDetails.open = true;
      autoOpened = true;
    }
    liveMeta.textContent = `${stepOrder.length} 个步骤`;
    const rows = stepOrder.map((key) => {
      const entry = stepEntries.get(key);
      const row = document.createElement("div");
      row.className = "timeline-note";
      const action = formatToolTimelineAction(entry.name, entry.args, entry.state === "running" ? "running" : "done");
      const statusText = entry.state === "running" ? "执行中…" : (entry.state === "error" ? "失败" : "完成");
      const dur = typeof entry.duration_ms === "number" ? ` · ${entry.duration_ms} ms` : "";
      row.textContent = `${action.verb} ${action.target} · ${statusText}${dur}`;
      return row;
    });
    liveList.replaceChildren(...rows);
    if (liveThinkingEl?._textEl && statusHint) {
      liveThinkingEl._textEl.textContent = statusHint;
    }
  };

  const syncEvents = (events) => {
    if (!Array.isArray(events) || !events.length) return false;
    let changed = false;
    for (const ev of events) {
      if (!ev || typeof ev !== "object") continue;
      if (typeof ev.sequence === "number" && ev.sequence > afterSeq) afterSeq = ev.sequence;
      if (ev.type === "tool.start") {
        const key = ev.call_id || `idx-${stepOrder.length}`;
        if (!stepEntries.has(key)) stepOrder.push(key);
        stepEntries.set(key, { call_id: key, name: ev.name || "工具", args: ev.args || {}, state: "running" });
        statusHint = `${isSchedule ? "定时任务执行中" : "后台执行中"} · 正在调用 ${ev.name || "工具"}…`;
        changed = true;
      } else if (ev.type === "tool.end" || ev.type === "tool.error") {
        const key = ev.call_id || `idx-${stepOrder.length}`;
        const prev = stepEntries.get(key) || { call_id: key, name: ev.name || "工具", args: {} };
        if (!stepEntries.has(key)) stepOrder.push(key);
        const failed = ev.type === "tool.error" || ev.ok === false;
        stepEntries.set(key, {
          ...prev,
          name: ev.name || prev.name,
          state: failed ? "error" : "done",
          duration_ms: ev.duration_ms,
        });
        statusHint = `${isSchedule ? "定时任务执行中" : "后台执行中"} · ${failed ? "失败" : "已完成"} ${ev.name || prev.name}`;
        changed = true;
      } else if (ev.type === "todo.updated" && Array.isArray(ev.todos)) {
        renderExecutionTodos(ev.todos, ev.plan_version, run.run_id);
      }
    }
    if (changed) renderSteps();
    return changed;
  };

  const syncCalls = (calls) => {
    if (!Array.isArray(calls) || !calls.length) return;
    const toolCalls = calls.filter((c) => c && c.kind === "tool");
    const modelCalls = calls.filter((c) => c && c.kind === "model");
    if (!stepOrder.length && toolCalls.length) {
      toolCalls.forEach((c, idx) => {
        const key = c.call_id || `call-${idx}`;
        stepOrder.push(key);
        stepEntries.set(key, {
          call_id: key,
          name: c.name || "工具",
          args: {},
          state: c.status === "failed" ? "error" : "done",
          duration_ms: c.duration_ms,
        });
      });
      const last = toolCalls[toolCalls.length - 1];
      statusHint = `${isSchedule ? "定时任务执行中" : "后台执行中"} · 已完成 ${last?.name || "工具"}`;
      renderSteps();
      return;
    }
    if (!stepOrder.length && modelCalls.length && liveThinkingEl?._textEl) {
      const okCount = modelCalls.filter((c) => c.status !== "failed").length;
      const failCount = modelCalls.length - okCount;
      const prefix = isSchedule ? "定时任务执行中" : "后台执行中";
      liveThinkingEl._textEl.textContent = failCount && !okCount
        ? `${prefix} · 模型连接失败，正在重试（第 ${failCount} 次）…`
        : `${prefix} · 已完成 ${okCount} 轮模型思考…`;
    }
  };

  const pollOnce = async () => {
    if (requestToken !== recoveryRequest || activeRunId) {
      stopHistoryRunWatch();
      clearLiveThinking();
      return;
    }
    try {
      const [resp, eventsResp, callsResp] = await Promise.all([
        serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}`, scope)),
        serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}/events?after_sequence=${afterSeq}`, scope)).catch(() => null),
        serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}/calls`, scope)).catch(() => null),
      ]);
      if (eventsResp && eventsResp.ok) {
        const evData = await eventsResp.json().catch(() => null);
        if (requestToken === recoveryRequest && evData?.events) syncEvents(evData.events);
      }
      if (callsResp && callsResp.ok) {
        const calls = await callsResp.json().catch(() => []);
        if (requestToken === recoveryRequest) syncCalls(calls);
      }
      if (!resp.ok) return;
      const latest = await resp.json();
      if (requestToken !== recoveryRequest) {
        stopHistoryRunWatch();
        clearLiveThinking();
        return;
      }
      if (latest && latest.status && latest.status !== "running") {
        stopHistoryRunWatch();
        clearLiveThinking();
        void loadSidebarThreads();
        void recoverThread(latest, scope);
      }
    } catch (_err) {
      // 网络瞬断忽略，下次轮询继续检查。
    }
  };

  void pollOnce();
  historyWatchTimer = setInterval(pollOnce, 3000);
}
let artifactRequest = 0;
let lastCompletedRunId = null;
let lastUserInstruction = "";
let lastUserAttachments = [];
let pendingAttachments = [];
let sessionSearchTimer = null;
let activeThreadContextMenu = null;
const runningThreadIds = new Set();

function applyTheme(theme) {
  const selected = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = selected;
  themeSelect.value = selected;
  document.querySelector('meta[name="theme-color"]').content = selected === "dark" ? "#111a28" : "#f3f5f8";
}
try { applyTheme(localStorage.getItem("axu-theme")); } catch { applyTheme("light"); }

function serviceFetch(path, { method = "GET", body } = {}) {
  const headers = serviceAccessToken ? { Authorization: `Bearer ${serviceAccessToken}` } : {};
  if (serviceAccessToken && currentWorkingDirectory) {
    headers["X-Agent-Workspace"] = encodeURIComponent(currentWorkingDirectory);
  }
  if (body !== undefined) headers["Content-Type"] = "application/json";
  return fetch(new URL(path, `${serviceOrigin}/`), {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
    redirect: "error",
  });
}

function directoryLabel(path) {
  const parts = path.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] || path || "工作目录";
}

let directoryMenuPath = "";
let directoryMenuTrigger = null;

function closeDirectoryMenu({ restoreFocus = false } = {}) {
  const wasOpen = directoryContextMenu.matches(":popover-open");
  if (wasOpen) directoryContextMenu.hidePopover();
  directoryMenuTrigger?.setAttribute("aria-expanded", "false");
  const previousTrigger = directoryMenuTrigger;
  directoryMenuPath = "";
  directoryMenuTrigger = null;
  if (restoreFocus && wasOpen) previousTrigger?.focus();
}

function openDirectoryMenu(path, trigger) {
  if (directoryContextMenu.matches(":popover-open") && directoryMenuTrigger === trigger) {
    closeDirectoryMenu();
    return;
  }
  closeDirectoryMenu();
  directoryMenuPath = path;
  directoryMenuTrigger = trigger;
  trigger.setAttribute("aria-expanded", "true");
  directoryContextMenu.showPopover();
  const triggerBounds = trigger.getBoundingClientRect();
  const menuBounds = directoryContextMenu.getBoundingClientRect();
  const left = Math.max(8, Math.min(triggerBounds.right - menuBounds.width, window.innerWidth - menuBounds.width - 8));
  const top = triggerBounds.bottom + menuBounds.height + 8 <= window.innerHeight
    ? triggerBounds.bottom + 5
    : Math.max(8, triggerBounds.top - menuBounds.height - 5);
  directoryContextMenu.style.left = `${left}px`;
  directoryContextMenu.style.top = `${top}px`;
}

let missingDirectories = new Set();

function renderSavedDirectoryLists() {
  sidebarSavedDirectories.replaceChildren(...savedDirectories.filter((item) => item !== currentWorkingDirectory).map(directoryChoice));
  directoryChoices.replaceChildren(...savedDirectories.map(directoryChoice));
}

async function checkSavedDirectories(directories) {
  if (!serviceAccessToken || !Array.isArray(directories) || directories.length === 0) return;
  const snapshot = [...directories];
  try {
    const response = await serviceFetch("/workspaces/check", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paths: snapshot }),
    });
    if (!response.ok) return;
    const data = await response.json();
    const map = data && typeof data.exists === "object" && data.exists ? data.exists : {};
    const nextMissing = new Set();
    for (const dir of snapshot) {
      if (Object.prototype.hasOwnProperty.call(map, dir) && map[dir] === false) {
        nextMissing.add(dir);
      }
    }
    missingDirectories = nextMissing;
    renderSavedDirectoryLists();
  } catch {
    // 目录存在性检测失败不影响正常切换与历史查看
  }
}

function directoryChoice(path) {
  const isMissing = missingDirectories.has(path);
  const row = document.createElement("div");
  row.className = `saved-directory-item${isMissing ? " is-missing" : ""}`;
  const button = document.createElement("button");
  button.type = "button";
  button.className = "thread-project-row saved-directory";
  button.title = isMissing ? `${path}（目录不存在，可点击右侧菜单移除）` : path;
  button.disabled = sendButton.disabled;
  if (path === currentWorkingDirectory) button.setAttribute("aria-current", "true");
  const copy = document.createElement("span");
  copy.className = "thread-project-copy";
  const name = document.createElement("span");
  name.className = "thread-project-name";
  name.textContent = directoryLabel(path);
  const detail = document.createElement("span");
  detail.className = "thread-project-path";
  const shortPath = path.replace(/^\/Users\/[^/]+/, "~");
  detail.textContent = isMissing ? `${shortPath} · 目录不存在` : shortPath;
  copy.append(name, detail);
  button.append(copy);
  button.addEventListener("click", () => {
    closeDirectoryMenu();
    directoryDialog.close();
    if (path !== currentWorkingDirectory) requestDirectory(path);
  });
  const menuTrigger = document.createElement("button");
  menuTrigger.type = "button";
  menuTrigger.className = "directory-menu-trigger";
  menuTrigger.textContent = "…";
  menuTrigger.title = `工作目录 ${directoryLabel(path)} 的操作`;
  menuTrigger.setAttribute("aria-label", `打开工作目录 ${directoryLabel(path)} 的菜单`);
  menuTrigger.setAttribute("aria-haspopup", "menu");
  menuTrigger.setAttribute("aria-expanded", "false");
  menuTrigger.disabled = sendButton.disabled || path === currentWorkingDirectory;
  menuTrigger.addEventListener("click", () => openDirectoryMenu(path, menuTrigger));
  row.append(button, menuTrigger);
  return row;
}

function requestRemoveDirectory(path) {
  closeDirectoryMenu();
  if (path === currentWorkingDirectory || sendButton.disabled) return;
  if (window.parent !== window) {
    window.parent.postMessage({ type: "automation-agent.remove-working-directory", path }, window.location.origin);
  } else {
    addNotice("移除已保存目录仅在桌面应用中可用。", true);
  }
}

removeDirectoryMenuItem.addEventListener("click", () => {
  if (directoryMenuPath) requestRemoveDirectory(directoryMenuPath);
});
document.addEventListener("pointerdown", (event) => {
  if (!directoryContextMenu.matches(":popover-open")) return;
  if (directoryContextMenu.contains(event.target) || directoryMenuTrigger?.contains(event.target)) return;
  closeDirectoryMenu();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && directoryContextMenu.matches(":popover-open")) {
    event.stopPropagation();
    closeDirectoryMenu({ restoreFocus: true });
  }
});
window.addEventListener("resize", () => closeDirectoryMenu());
window.addEventListener("scroll", () => closeDirectoryMenu(), true);

function setWorkingDirectory(path, directories) {
  closeDirectoryMenu();
  const changed = Boolean(currentWorkingDirectory && path !== currentWorkingDirectory);
  if (changed) {
    newChatButton.click();
    recentTasks.length = 0;
    renderRecentTasks();
    sidebarThreadList.replaceChildren();
    sidebarThreadLimit = SIDEBAR_INITIAL_THREADS;
    sidebarHasMoreThreads = false;
    if (sidebarThreadExpandButton) sidebarThreadExpandButton.hidden = true;
  }
  currentWorkingDirectory = typeof path === "string" ? path : "";
  restoreHistorySelection();
  if (changed && historyDialog.open) void loadRunHistory(true);
  savedDirectories = Array.isArray(directories) ? directories : [];
  const directoryName = directoryLabel(currentWorkingDirectory);
  if (workingDirectoryName) workingDirectoryName.textContent = directoryName;
  if (workingDirectoryButton) {
    workingDirectoryButton.title = currentWorkingDirectory
      ? `工作目录：${currentWorkingDirectory}；点击更改`
      : "选择工作目录";
    workingDirectoryButton.setAttribute("aria-label", currentWorkingDirectory
      ? `选择工作目录，当前为 ${currentWorkingDirectory}`
      : "选择工作目录");
  }
  workingDirectoryAnnouncement.textContent = currentWorkingDirectory
    ? `当前工作目录：${currentWorkingDirectory}`
    : "尚未收到工作目录信息";
  sidebarProjectName.textContent = directoryName;
  sidebarProjectName.title = currentWorkingDirectory || "当前工作目录";
  sidebarProjectPath.textContent = currentWorkingDirectory
    ? currentWorkingDirectory.replace(/^\/Users\/[^/]+/, "~")
    : "选择一个工作目录开始";
  renderSavedDirectoryLists();
  void checkSavedDirectories(savedDirectories);
  historyScope.hidden = !currentWorkingDirectory;
  if (changed) void loadSidebarThreads();
  void loadArtifacts();
  void refreshPreviewServices();
  if (socket?.readyState === WebSocket.OPEN) {
    void recoverInterruptedRepairs();
  }
}

const loadedTakeoverRunIds = new Set();

async function loadInterruptedTakeovers() {
  if (!serviceAccessToken || !currentWorkingDirectory) return;
  const workspace = currentWorkingDirectory;
  try {
    const response = await serviceFetch(historyPath("/runs/interrupted", "current"));
    if (!response.ok) return;
    const data = await response.json();
    if (workspace !== currentWorkingDirectory) return;
    const items = Array.isArray(data.items) ? data.items : [];
    for (const item of items.slice(0, 1)) {
      const runId = item?.run?.run_id;
      if (runId && !loadedTakeoverRunIds.has(runId)) {
        await loadTakeoverCard(runId);
      }
    }
  } catch (_) {
    // 启动恢复提示失败不阻塞工作台
  }
}

async function recoverInterruptedRepairs() {
  if (!serviceAccessToken || !currentWorkingDirectory) return;
  const workspace = currentWorkingDirectory;
  try {
    const response = await serviceFetch("/repair/recover", { method: "POST" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const { groups } = await response.json();
    if (workspace !== currentWorkingDirectory) return;
    for (const group of groups) {
      const details = group.files.map((file) => `${file.path}：${file.status}`).join("；");
      addNotice(`中断修复恢复：${details}`, group.status === "conflict" ? "warning" : "info");
    }
  } catch (error) {
    if (workspace === currentWorkingDirectory) addNotice(`中断修复恢复失败：${error.message}`, "warning");
  }
}

// 把协议风险等级转换成界面上的简短说明，帮助用户快速判断操作影响。
const riskLabels = {
  workspace_write: "修改数据文件",
  workspace_command: "运行开发命令",
  external_effect: "发送到外部",
  external_read: "联网查询公开仓库",
  persistent_state_write: "修改长期记忆",
  capability_config: "高风险能力配置",
  git_write: "高风险 Git 变更",
};
const toolDescriptions = {
  write_file: "将创建或覆盖数据目录中的文件。",
  append_file: "将内容追加到数据目录中的文件。",
  save_json: "将创建或覆盖数据目录中的 JSON 文件。",
  create_directory: "将在工作目录中创建目录。",
  edit_file: "将按差异预览修改现有文本；批准后会先保存可恢复备份。",
  edit_files: "将一次预览并审批多个文件的完整差异；写入前保存整组恢复记录。",
  restore_file_backup: "将按反向差异恢复文件；恢复前的当前状态也会保存为备份。",
  run_command: "将执行工作区代码：npm 脚本及其前后置脚本、pytest 测试/插件、Cargo 构建脚本均可能读写文件或联网。白名单和精简环境不是沙箱；请核对命令及项目内容后仅批准本次。",
  install_python_dependency: "将从 PyPI 下载指定版本的 wheel 及其依赖，写入当前项目 .venv。第三方包可能在后续导入时执行代码；当前没有 OS 沙箱。请核对包名、版本、实际命令和项目来源后仅批准本次。",
  save_memory: "将新建或修改一条跨会话长期记忆。",
  delete_memory: "将永久删除一条指定的长期记忆。",
  notify: "将消息发送到已配置的通知渠道。",
  notify_summary: "将摘要发送到已配置的通知渠道。",
  deepwiki_structure: "将仓库名发往 DeepWiki，读取公开仓库文档目录。",
  deepwiki_question: "将仓库名和完整问题发往 DeepWiki。请确认问题不含私有代码或凭据。",
  github_source: "将公开仓库、精确版本和文件路径发往 GitHub，读取指定源码行。",
  install_skill: "将安装或写入纯文本 SKILL.md（仅声明文件，不执行任何脚本）；请核对作用域、来源 URL 或正文后仅批准本次。",
  configure_mcp_server: "将新增或更新外部 MCP Server 配置（仅允许 ${ENV_VAR} 环境变量引用，不含明文凭据）；请核对服务地址、命令与沙箱说明后仅批准本次。",
  save_scheduled_task: "将新建或修改阿序的定时任务并同步到调度器；请核对任务名称、cron 表达式、指令、启用状态及 allow_write 写权限后仅批准本次。",
  update_scheduled_task: "将原地修改指定定时任务（仅更新传入字段，未传字段保持原值）并同步到调度器；请核对变更内容后仅批准本次。",
  delete_scheduled_task: "将删除指定的定时任务并从调度器移除；请核对任务名称后仅批准本次。",
  run_scheduled_task: "将在后台独立会话中立即触发一次指定定时任务；请核对任务名称后仅批准本次。",
  git_stage: "将在当前工作区暂存或取消暂存指定文件；请核对分支名、文件路径与变更摘要后仅批准本次。",
  git_commit: "将提交当前工作区已暂存的变更到本地分支（禁止 --amend / --no-verify）；请核对分支、待提交文件列表、diff 摘要与 commit message 后仅批准本次。",
  git_branch: "将在当前工作区执行受控本地分支操作（仅支持列出、新建或切换，禁止强制删除）；请核对分支名后仅批准本次。",
};

function setConnection(state, label) {
  connection.dataset.state = state;
  connectionText.textContent = label;
  retryConnectionButton.hidden = state === "connected" || state === "connecting";
  retryConnectionButton.textContent = state === "error" ? "重试连接" : "连接服务";
  sidebarConnection.dataset.state = state;
  sidebarConnectionText.textContent = label;
  sidebarConnectionUrl.textContent = serviceOrigin;
  sidebarConnection.title = `${label} · ${serviceOrigin}`;
  sidebarConnection.setAttribute("aria-label", `${label}，${serviceOrigin}`);
  sidebarRetryButton.hidden = state === "connected" || state === "connecting";
  if (window.parent !== window) {
    window.parent.postMessage({ type: "automation-agent.workbench.connection", state, label }, window.location.origin);
  }
  if (!currentTask || !["running", "cancelling"].includes(currentTask.state)) {
    if (state === "connected") setTaskState("idle", "随时待命，开始你的任务吧。");
    else if (state === "connecting") setTaskState("connecting", "正在连接本机 Agent…");
    else if (state === "error" || state === "idle") setTaskState("error", "Agent 暂时未连接，请检查服务后重试。");
  }
}

function setTaskState(state, description) {
  const stateLabels = { idle: "空闲中", connecting: "连接中", running: "执行中", pausing: "正在暂停", paused: "已暂停", cancelling: "正在取消", done: "本轮结束", cancelled: "已取消", error: "需检查" };
  const stateIcons = { idle: "✦", connecting: "◌", running: "↗", pausing: "◌", paused: "Ⅱ", cancelling: "◌", done: "✓", cancelled: "Ⅱ", error: "!" };
  if (taskStatusCard) taskStatusCard.dataset.state = state;
  if (taskStateBadge) {
    taskStateBadge.textContent = stateLabels[state] || "空闲中";
    taskStateBadge.dataset.state = state;
  }
  if (taskStateIcon) taskStateIcon.textContent = stateIcons[state] || "✦";
  if (taskStateDescription) taskStateDescription.textContent = description;
  if (taskProgressTrack) taskProgressTrack.hidden = state !== "running";
  if (railToggleButton) railToggleButton.dataset.state = state;
  if (state === "done" || state === "idle" || state === "cancelled" || state === "error") {
    void refreshPreviewServices();
  }
}

function sendPlanAdjust(action, extra = {}) {
  if (!activeRunId || !socket || socket.readyState !== WebSocket.OPEN) return;
  socket.send(JSON.stringify({
    type: "plan.adjust",
    run_id: activeRunId,
    base_version: currentPlanVersion,
    action,
    ...extra,
  }));
}

let currentPlanPermissionPreview = null;
let pendingAutoApproveScopeVersion = null;
let pendingApprovalAfterPlanApprove = null;

function sendPlanApprove(scopeVersion) {
  if (activeRunId && socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({
      type: "plan.approve",
      run_id: activeRunId,
      scope_version: scopeVersion,
    }));
    return;
  }
  if (!currentPlanPermissionPreview || currentPlanPermissionPreview.approved || currentPlanPermissionPreview.delivery_blocked) {
    return;
  }
  const instruction = `已批准当前开发计划范围 v${scopeVersion}，请立即在隔离副本中按计划实施并运行全部必验检查。`;
  pendingAutoApproveScopeVersion = scopeVersion;
  addMessage("user", "你", instruction);
  beginRecentTask(instruction);
  setBusy(true);
  currentAssistantBubble = null;
  connect()
    .then((ws) => {
      ws.send(JSON.stringify({
        type: "run.start",
        instruction,
        task_name: `批准范围 v${scopeVersion} 并实施`,
        thread_id: threadId || undefined,
        workspace: currentWorkingDirectory || undefined,
        execution_mode: executionModeSelect?.value || "standard",
      }));
    })
    .catch((error) => {
      pendingAutoApproveScopeVersion = null;
      setBusy(false);
      finishCurrentTask("error", "无法连接到 Agent，批准范围未提交。请检查服务后重试。");
      addNotice(error.message, true);
    });
}

function sendPlanRevoke(reason = "用户在工作台撤销开发计划授权") {
  if (!activeRunId || !socket || socket.readyState !== WebSocket.OPEN) return;
  socket.send(JSON.stringify({
    type: "plan.revoke",
    run_id: activeRunId,
    reason,
  }));
}

function setRailOpen(open) {
  const app = document.querySelector("main.chat-app");
  if (!app) return;
  app.dataset.railOpen = open ? "true" : "false";
  railToggleButton?.setAttribute("aria-expanded", open ? "true" : "false");
}

function setSidebarCollapsed(collapsed) {
  const app = document.querySelector("main.chat-app");
  if (!app) return;
  app.dataset.sidebarCollapsed = collapsed ? "true" : "false";
  sidebarToggleButton?.setAttribute("aria-expanded", collapsed ? "false" : "true");
  sidebarToggleButton?.setAttribute("aria-label", collapsed ? "展开侧边栏" : "收起侧边栏");
  if (sidebarToggleButton) sidebarToggleButton.title = collapsed ? "展开侧边栏" : "收起侧边栏";
}

sidebarToggleButton?.addEventListener("click", () => {
  const collapsed = document.querySelector("main.chat-app")?.dataset.sidebarCollapsed === "true";
  setSidebarCollapsed(!collapsed);
});

railToggleButton?.addEventListener("click", () => {
  const isOpen = document.querySelector("main.chat-app")?.dataset.railOpen === "true";
  setRailOpen(!isOpen);
});

railCloseButton?.addEventListener("click", () => setRailOpen(false));

function getActiveTodoKey(runId) {
  return runId || activeRunId || "latest";
}

function ensureInlineTodoCard(runId) {
  const key = getActiveTodoKey(runId);
  let card = inlineTodoCards.get(key);
  if (card) return card;

  const root = document.createElement("section");
  root.className = "execution-todo-inline";
  root.dataset.state = "running";

  const details = document.createElement("details");
  details.open = true;

  const summary = document.createElement("summary");
  const dot = document.createElement("span");
  dot.className = "execution-todo-inline-dot";
  dot.setAttribute("aria-hidden", "true");
  const title = document.createElement("span");
  title.className = "execution-todo-inline-title";
  title.textContent = "本轮执行清单";
  const meta = document.createElement("span");
  meta.className = "execution-todo-inline-meta";
  const caret = document.createElement("span");
  caret.className = "execution-todo-inline-caret";
  caret.setAttribute("aria-hidden", "true");
  caret.textContent = "▸";
  summary.append(dot, title, meta, caret);

  const body = document.createElement("div");
  body.className = "execution-todo-inline-body";

  const preview = document.createElement("details");
  preview.className = "plan-permission-preview";
  preview.hidden = true;
  const previewSummary = document.createElement("summary");
  previewSummary.textContent = "权限预览";
  const previewContent = document.createElement("pre");
  preview.append(previewSummary, previewContent);

  const list = document.createElement("ul");
  list.className = "execution-todo-list";
  list.setAttribute("aria-live", "polite");
  list.setAttribute("aria-relevant", "additions text");

  body.append(preview, list);
  details.append(summary, body);
  root.append(details);

  card = { key, root, details, meta, list, preview, previewSummary, previewContent, userToggled: false, hadActive: false };
  details.addEventListener("toggle", () => {
    if (card.programmaticToggle) return;
    card.userToggled = true;
  });
  inlineTodoCards.set(key, card);

  const welcome = $("#welcome");
  if (welcome) {
    welcome.remove();
    messages.classList.remove("empty-state");
  }
  if (runId && runId === activeRunId && typeof messages.querySelectorAll === "function") {
    const userMsgs = messages.querySelectorAll(".message.user");
    const lastUser = userMsgs.length ? userMsgs[userMsgs.length - 1] : null;
    if (lastUser && typeof lastUser.after === "function") {
      lastUser.after(root);
    } else {
      messages.append(root);
    }
  } else {
    messages.append(root);
  }
  scrollToBottom();
  return card;
}

function setInlineTodoOpen(card, open) {
  if (!card) return;
  card.programmaticToggle = true;
  card.details.open = Boolean(open);
  card.programmaticToggle = false;
}

function renderPlanPermissionPreview(preview, runId = activeRunId) {
  const key = getActiveTodoKey(runId);
  const card = inlineTodoCards.get(key);
  if (!preview || typeof preview !== "object" || !Number.isInteger(preview.scope_version)) {
    currentPlanPermissionPreview = null;
    if (card) {
      card.preview.querySelectorAll(".plan-approve-btn, .plan-revoke-btn").forEach((button) => button.remove());
      card.preview.hidden = true;
      card.previewContent.textContent = "";
    }
    return;
  }
  currentPlanPermissionPreview = preview;
  if (!card) return;
  const commands = (items) => Array.isArray(items) && items.length
    ? items.map((item) => `${(item.argv || []).join(" ")}（${item.cwd || "."}）`).join("；") : "未列明";
  const values = (items) => Array.isArray(items) && items.length ? items.join("、") : "未列明";
  const budget = preview.budget || {};
  const used = budget.used || {};
  const rem = budget.remaining || {};
  const fmtBudget = (label, maxVal, usedVal, remVal, unit = "") => {
    const maxText = Number(maxVal) > 0 ? `${maxVal}${unit}` : "未设置";
    if (remVal === undefined && usedVal === undefined) return `${label} ${maxText}`;
    const usedText = usedVal === null || usedVal === undefined ? "未知" : `${usedVal}${unit}`;
    const remText = remVal === null || remVal === undefined ? "未知" : `${remVal}${unit}`;
    return `${label} ${usedText}/${maxText}（剩余 ${remText}）`;
  };
  const costText = budget.cost_status === "known" && used.cost_usd !== null && used.cost_usd !== undefined
    ? (Number(budget.max_run_cost_usd) > 0
      ? `$${used.cost_usd}/$${budget.max_run_cost_usd}（剩余 $${rem.cost_usd ?? "未知"}）`
      : `$${used.cost_usd}`)
    : (Number(budget.max_run_cost_usd) > 0 ? `未知（上限 $${budget.max_run_cost_usd}）` : "未知");
  const statusLabel = preview.delivery_blocked
    ? "禁止交付"
    : (preview.revoked ? "已撤销" : (preview.approved ? "已授权" : "待授权"));
  card.previewSummary.textContent = `权限预览 · 范围 v${preview.scope_version} · ${statusLabel}`;
  const lines = [
    `拟写入路径：${values(preview.write_paths)}`,
    `测试脚本：${commands(preview.test_scripts)}`,
    `构建脚本：${commands(preview.build_scripts)}`,
    `其他命令：${commands(preview.other_commands)}`,
    `验收实例：${values(preview.acceptance_targets)}`,
    `验收项：${values(preview.acceptance_ids)}`,
    `预算：${fmtBudget("模型调用", budget.max_model_calls, used.model_calls, rem.model_calls)}；${fmtBudget("工具调用", budget.max_tool_calls, used.tool_calls, rem.tool_calls)}；${fmtBudget("Token", budget.max_run_tokens, used.tokens, rem.tokens)}；${fmtBudget("时长", budget.max_run_duration_seconds, used.duration_seconds, rem.duration_seconds, " 秒")}；费用 ${costText}`,
    `额外审批：${values(preview.additional_approvals)}`,
  ];
  if (preview.authorization_id && (preview.approved || preview.revoked)) {
    lines.push(`授权编号：${preview.authorization_id}`);
  }
  if (preview.revoked) {
    lines.push(`撤销原因：${preview.revoke_reason || "用户已撤销授权，后续写入已禁止"}`);
  }
  const diff = preview.permission_diff;
  if (diff && typeof diff === "object" && diff.has_diff) {
    const diffParts = [];
    if (Array.isArray(diff.added_write_paths) && diff.added_write_paths.length) {
      diffParts.push(`+ 写入路径：${diff.added_write_paths.join("、")}`);
    }
    if (Array.isArray(diff.removed_write_paths) && diff.removed_write_paths.length) {
      diffParts.push(`- 写入路径：${diff.removed_write_paths.join("、")}`);
    }
    if (Array.isArray(diff.added_commands) && diff.added_commands.length) {
      diffParts.push(`+ 命令：${commands(diff.added_commands)}`);
    }
    if (Array.isArray(diff.removed_commands) && diff.removed_commands.length) {
      diffParts.push(`- 命令：${commands(diff.removed_commands)}`);
    }
    if (Array.isArray(diff.added_targets) && diff.added_targets.length) {
      diffParts.push(`+ 验收实例：${diff.added_targets.join("、")}`);
    }
    if (Array.isArray(diff.removed_targets) && diff.removed_targets.length) {
      diffParts.push(`- 验收实例：${diff.removed_targets.join("、")}`);
    }
    if (diffParts.length) {
      lines.push(`权限差异（对比 v${diff.base_scope_version || 0}）：${diffParts.join("；")}`);
    }
  }
  if (preview.delivery_blocked) {
    lines.push(`交付状态：已阻止（${preview.delivery_block_reason || "用户跳过了必验步骤，须明确修改需求并重新确认"}）`);
  }
  card.previewContent.textContent = lines.join("\n");
  for (const existingBtn of card.preview.querySelectorAll(".plan-approve-btn, .plan-revoke-btn")) {
    existingBtn.remove();
  }
  if (activeRunId && preview.approved && !preview.revoked) {
    const revokeBtn = document.createElement("button");
    revokeBtn.type = "button";
    revokeBtn.className = "execution-todo-btn plan-revoke-btn";
    revokeBtn.textContent = "撤销授权";
    revokeBtn.addEventListener("click", () => {
      sendPlanRevoke("用户在工作台撤销开发计划授权");
    });
    card.preview.append(revokeBtn);
  } else if (!preview.approved && !preview.revoked && !preview.delivery_blocked && preview.scope_version > 0) {
    const approveBtn = document.createElement("button");
    approveBtn.type = "button";
    approveBtn.className = "execution-todo-btn plan-approve-btn";
    approveBtn.textContent = `批准范围 v${preview.scope_version}`;
    approveBtn.addEventListener("click", () => {
      sendPlanApprove(preview.scope_version);
    });
    card.preview.append(approveBtn);
  }
  card.preview.hidden = false;
}

function renderExecutionTodos(todos, planVersion = currentPlanVersion, runId = activeRunId) {
  currentPlanVersion = Number.isInteger(planVersion) && planVersion > 0 ? planVersion : 0;
  const executionTodos = Array.isArray(todos)
    ? todos.filter((todo) => todo && typeof todo.content === "string").map((todo) => ({
      id: typeof todo.id === "string" ? todo.id : "",
      content: todo.content,
      status: ["pending", "in_progress", "completed", "failed", "skipped"].includes(todo.status) ? todo.status : "pending",
      reason: typeof todo.reason === "string" ? todo.reason : "",
    }))
    : [];
  currentPlanTodos = executionTodos;
  const key = getActiveTodoKey(runId);

  if (!executionTodos.length) {
    renderPlanPermissionPreview(null, runId);
    const existing = inlineTodoCards.get(key);
    if (existing) {
      existing.root.remove();
      inlineTodoCards.delete(key);
    }
    return;
  }

  const card = ensureInlineTodoCard(runId);
  card.list.replaceChildren();
  const hasActive = executionTodos.some((todo) => todo.status === "pending" || todo.status === "in_progress");
  const failed = executionTodos.filter((todo) => todo.status === "failed").length;
  card.root.dataset.state = failed ? "error" : (hasActive ? "running" : "done");

  if (card.hadActive && !hasActive) {
    card.userToggled = false;
  }
  card.hadActive = hasActive;
  if (!card.userToggled) {
    setInlineTodoOpen(card, hasActive);
  }

  const completed = executionTodos.filter((todo) => todo.status === "completed").length;
  const inProgress = executionTodos.filter((todo) => todo.status === "in_progress").length;
  const skipped = executionTodos.filter((todo) => todo.status === "skipped").length;
  card.meta.textContent = `${completed}/${executionTodos.length} 已完成${inProgress ? ` · ${inProgress} 项进行中` : ""}${failed ? ` · ${failed} 项失败` : ""}${skipped ? ` · ${skipped} 项跳过` : ""}`;

  const marks = { pending: "·", in_progress: "↗", completed: "✓", failed: "!", skipped: "–" };
  for (const todo of executionTodos) {
    const item = document.createElement("li");
    item.className = "execution-todo";
    item.dataset.state = todo.status;
    const mark = document.createElement("span");
    mark.className = "execution-todo-mark";
    mark.setAttribute("aria-hidden", "true");
    mark.textContent = marks[todo.status];
    const copy = document.createElement("span");
    copy.className = "execution-todo-copy";
    const content = document.createElement("span");
    content.textContent = todo.content;
    copy.append(content);
    if (todo.status === "failed" && todo.reason) {
      const reasonLine = document.createElement("small");
      reasonLine.textContent = todo.reason;
      copy.append(reasonLine);
    }
    item.append(mark, copy);
    card.list.append(item);
  }
  scrollToBottom();
}

const runStatusLabels = {
  running: "执行中",
  succeeded: "本轮结束",
  failed: "失败",
  paused: "已暂停",
  cancelled: "已取消",
  interrupted: "已中断",
};

function formatRunDate(value) {
  if (!value) return "时间未知";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "时间未知";
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit",
  }).format(date);
}

function formatRunDuration(duration) {
  if (!Number.isFinite(duration)) return "耗时未知";
  return duration < 1000 ? `${duration} ms` : `${(duration / 1000).toFixed(1)} 秒`;
}

async function apiError(response, fallback) {
  let body = {};
  try { body = await response.json(); } catch {}
  return new Error(body.detail || fallback);
}

function resetMemoryForm() {
  memoryId.value = "";
  memoryRevision.value = "";
  memoryType.value = "preference";
  memoryExpirationPolicy.value = "never";
  memoryContent.value = "";
  memoryForm.hidden = true;
}

function editMemory(record) {
  memoryId.value = record.id;
  memoryRevision.value = String(record.revision);
  memoryType.value = record.memory_type;
  memoryExpirationPolicy.value = record.expiration_policy || "never";
  memoryContent.value = record.content;
  memoryForm.hidden = false;
  memoryContent.focus();
}

function renderMemories() {
  memoryList.replaceChildren();
  if (!memoryRecords.length) {
    const empty = document.createElement("div");
    empty.className = "memory-empty";
    empty.textContent = memoryScope.value === "project"
      ? "当前项目还没有长期记忆。"
      : "还没有跨项目共享的用户记忆。";
    memoryList.append(empty);
    return;
  }

  for (const record of memoryRecords) {
    const item = document.createElement("article");
    item.className = "memory-item";

    const head = document.createElement("div");
    head.className = "memory-item-head";
    const badge = document.createElement("span");
    badge.className = "memory-badge";
    const typeLabels = { preference: "偏好", fact: "事实", experience: "任务经验" };
    badge.textContent = `${typeLabels[record.memory_type] || "事实"}${record.disabled ? " · 已禁用" : ""}`;
    const time = document.createElement("span");
    time.className = "memory-item-time";
    time.textContent = `更新于 ${formatRunDate(record.updated_at)}`;
    head.append(badge, time);

    const content = document.createElement("p");
    content.className = "memory-item-content";
    content.textContent = record.content;

    // 来源由后端根据可信入口写入，界面只展示，不能由表单伪造。
    const sourceLabels = { agent: "Agent 工具", settings: "设置页", legacy: "旧版本" };
    const expirationLabels = {
      never: "永不过期",
      "30_days": "30 天有效",
      "90_days": "90 天有效",
      "365_days": "365 天有效",
    };
    const meta = document.createElement("div");
    meta.className = "memory-item-meta";
    const createdBy = sourceLabels[record.created_source] || "未知入口";
    const updatedBy = sourceLabels[record.updated_source] || "未知入口";
    const expiration = record.expires_at
      ? `到期于 ${formatRunDate(record.expires_at)}`
      : (expirationLabels[record.expiration_policy] || "永不过期");
    meta.textContent = `由${createdBy}创建 · 最近由${updatedBy}修改 · ${expiration} · 修订 ${record.revision}`;

    const actions = document.createElement("div");
    actions.className = "memory-item-actions";
    const toggle = document.createElement("button");
    toggle.className = "memory-action";
    toggle.type = "button";
    toggle.textContent = record.disabled ? "启用" : "禁用";
    toggle.addEventListener("click", () => void toggleMemoryDisabled(record, toggle));
    const edit = document.createElement("button");
    edit.className = "memory-action";
    edit.type = "button";
    edit.textContent = "编辑";
    edit.addEventListener("click", () => editMemory(record));
    const remove = document.createElement("button");
    remove.className = "memory-action danger";
    remove.type = "button";
    remove.textContent = "删除";
    remove.addEventListener("click", () => void removeMemory(record, remove));
    actions.append(toggle, edit, remove);

    item.append(head, content, meta, actions);
    memoryList.append(item);
  }
}

async function loadMemories() {
  memoryStatus.textContent = "正在加载…";
  memoryList.setAttribute("aria-busy", "true");
  try {
    const query = memorySearchInput?.value.trim() || "";
    const response = await serviceFetch(
      `/memories?scope=${encodeURIComponent(memoryScope.value)}&limit=100&offset=0&query=${encodeURIComponent(query)}`,
    );
    if (!response.ok) throw await apiError(response, "读取长期记忆失败");
    const result = await response.json();
    memoryRecords = Array.isArray(result.items) ? result.items : [];
    renderMemories();
    memoryStatus.textContent = `${memoryRecords.length} 条`;
  } catch (error) {
    memoryRecords = [];
    renderMemories();
    memoryStatus.textContent = error.message;
  } finally {
    memoryList.removeAttribute("aria-busy");
  }
}

async function saveMemoryFromForm(event) {
  event.preventDefault();
  const content = memoryContent.value.trim();
  if (!content) {
    memoryStatus.textContent = "记忆内容不能为空";
    memoryContent.focus();
    return;
  }

  const id = memoryId.value;
  const method = id ? "PUT" : "POST";
  const path = id ? `/memories/${encodeURIComponent(id)}` : "/memories";
  memoryStatus.textContent = id ? "正在保存修改…" : "正在保存…";
  try {
    const response = await serviceFetch(path, {
      method,
      body: {
        scope: memoryScope.value,
        memory_type: memoryType.value,
        content,
        expiration_policy: memoryExpirationPolicy.value,
        ...(id ? { expected_revision: Number(memoryRevision.value) } : {}),
      },
    });
    if (!response.ok) {
      const error = await apiError(response, "保存长期记忆失败");
      // 409 表示编辑期间记录已被其他入口改动。立即刷新可以把最新
      // 内容和修订号展示给用户，避免在旧表单上继续覆盖。
      if (response.status === 409) {
        resetMemoryForm();
        await loadMemories();
      }
      throw error;
    }
    resetMemoryForm();
    await loadMemories();
  } catch (error) {
    memoryStatus.textContent = error.message;
  }
}

async function removeMemory(record, button) {
  // 第一次点击只把按钮切成确认态，第二次点击才真正请求删除。
  // 不使用原生 confirm，避免阻塞 WebView 事件循环，也让确认目标始终可见。
  if (button.dataset.confirming !== "true") {
    button.dataset.confirming = "true";
    button.textContent = "确认删除";
    window.setTimeout(() => {
      if (button.isConnected) {
        button.dataset.confirming = "false";
        button.textContent = "删除";
      }
    }, 4000);
    return;
  }
  button.disabled = true;
  memoryStatus.textContent = "正在删除…";
  try {
    const response = await serviceFetch(
      `/memories/${encodeURIComponent(record.id)}?scope=${encodeURIComponent(memoryScope.value)}&expected_revision=${encodeURIComponent(record.revision)}`,
      { method: "DELETE" },
    );
    if (!response.ok) {
      const error = await apiError(response, "删除长期记忆失败");
      if (response.status === 409) await loadMemories();
      throw error;
    }
    resetMemoryForm();
    await loadMemories();
  } catch (error) {
    memoryStatus.textContent = error.message;
  }
}

async function toggleMemoryDisabled(record, button) {
  button.disabled = true;
  memoryStatus.textContent = record.disabled ? "正在启用…" : "正在禁用…";
  try {
    const response = await serviceFetch(
      `/memories/${encodeURIComponent(record.id)}/disabled`,
      {
        method: "PATCH",
        body: {
          scope: memoryScope.value,
          disabled: !record.disabled,
          expected_revision: Number(record.revision),
        },
      },
    );
    if (!response.ok) {
      const error = await apiError(response, "更新记忆状态失败");
      if (response.status === 409) await loadMemories();
      throw error;
    }
    await loadMemories();
  } catch (error) {
    memoryStatus.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function clearMemoriesInScope() {
  if (clearMemoriesButton.dataset.confirming !== "true") {
    clearMemoriesButton.dataset.confirming = "true";
    clearMemoriesButton.textContent = "确认全清";
    window.setTimeout(() => {
      if (clearMemoriesButton.isConnected) {
        clearMemoriesButton.dataset.confirming = "false";
        clearMemoriesButton.textContent = "全清";
      }
    }, 4000);
    return;
  }
  clearMemoriesButton.disabled = true;
  clearMemoriesButton.dataset.confirming = "false";
  clearMemoriesButton.textContent = "全清";
  memoryStatus.textContent = "正在清空…";
  try {
    const response = await serviceFetch(
      `/memories?scope=${encodeURIComponent(memoryScope.value)}&confirm=true`,
      { method: "DELETE" },
    );
    if (!response.ok) throw await apiError(response, "清空长期记忆失败");
    resetMemoryForm();
    await loadMemories();
  } catch (error) {
    memoryStatus.textContent = error.message;
  } finally {
    clearMemoriesButton.disabled = false;
  }
}

function updateHistoryControls() {
  refreshHistoryButton.disabled = sessionHistoryLoading || historyLoading;
  historyScope.disabled = sessionHistoryLoading || historyLoading;
  sessionHistoryLoadMoreButton.disabled = sessionHistoryLoading;
  historyLoadMoreButton.disabled = historyLoading;
  clearHistoryButton.disabled = historyLoading || historyOffset === 0;
}

function historyPath(path, scope = historyScope.value) {
  return `${path}${path.includes("?") ? "&" : "?"}scope=${scope}`;
}

function restoreHistorySelection() {
  let raw = null;
  try {
    raw = localStorage.getItem(historyPreferenceKey(currentWorkingDirectory, historyScope.value));
  } catch {
    // WebView 存储不可用时仍可使用本轮筛选。
  }
  const selected = parseHistorySelection(raw);
  historyDateStart.value = selected.start;
  historyDateEnd.value = selected.end;
}

function applyHistorySelection() {
  try {
    historyDateRange(historyDateStart.value, historyDateEnd.value);
  } catch (error) {
    historyStatus.textContent = error.message;
    return;
  }
  try {
    localStorage.setItem(
      historyPreferenceKey(currentWorkingDirectory, historyScope.value),
      JSON.stringify({ start: historyDateStart.value, end: historyDateEnd.value }),
    );
  } catch {
    // 存储失败只影响重启恢复，不影响当前筛选。
  }
  void loadRunHistory(true);
}

function closeThreadContextMenu() {
  if (activeThreadContextMenu) {
    activeThreadContextMenu.remove();
    activeThreadContextMenu = null;
  }
}

document.addEventListener("click", closeThreadContextMenu);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeThreadContextMenu();
});

async function patchThreadMeta(targetThreadId, payload) {
  const response = await serviceFetch(`/threads/${encodeURIComponent(targetThreadId)}`, {
    method: "PATCH",
    body: payload,
  });
  if (!response.ok) throw await apiError(response, "更新会话信息失败");
  await Promise.all([loadSidebarThreads(), historyDialog?.open ? loadThreadHistory(true) : Promise.resolve()]);
}

function openThreadContextMenu(event, session) {
  event.preventDefault();
  closeThreadContextMenu();
  const menu = document.createElement("div");
  menu.className = "thread-context-menu";
  menu.style.left = `${Math.min(event.clientX, window.innerWidth - 160)}px`;
  menu.style.top = `${Math.min(event.clientY, window.innerHeight - 100)}px`;

  const renameBtn = document.createElement("button");
  renameBtn.type = "button";
  renameBtn.textContent = "重命名会话";
  renameBtn.addEventListener("click", async () => {
    closeThreadContextMenu();
    const nextTitle = window.prompt("请输入新的会话标题：", session.title || "");
    if (nextTitle === null) return;
    try {
      await patchThreadMeta(session.thread_id, { title: nextTitle.trim() });
    } catch (error) {
      addNotice(error.message, true);
    }
  });

  const pinBtn = document.createElement("button");
  pinBtn.type = "button";
  pinBtn.textContent = session.pinned ? "取消置顶" : "置顶会话";
  pinBtn.addEventListener("click", async () => {
    closeThreadContextMenu();
    try {
      await patchThreadMeta(session.thread_id, { pinned: !session.pinned });
    } catch (error) {
      addNotice(error.message, true);
    }
  });

  menu.append(renameBtn, pinBtn);
  document.body.append(menu);
  activeThreadContextMenu = menu;
}

function compactThreadTitle(raw, maxLen = 22) {
  const original = String(raw || "").trim();
  if (!original) return "未命名会话";
  // 短标题（含用户手动重命名）保持原样
  if (original.length <= maxLen && !/[(\（]/.test(original)) return original;
  let cleaned = original
    .replace(/\s+/g, " ")
    .replace(/\([^)]{8,}\)/g, "")
    .replace(/^(先?不要修改任何文件[，,、\s]*)/i, "")
    .replace(/^请先用\s*write_todos\s*/i, "")
    .trim();
  const firstClause = cleaned.split(/[；;。\n]/)[0].trim();
  if (firstClause.length >= 4) cleaned = firstClause;
  if (!cleaned) cleaned = original;
  return cleaned.length > maxLen ? `${cleaned.slice(0, maxLen)}…` : cleaned;
}

function renderSidebarThread(session) {
  const item = document.createElement("button");
  item.type = "button";
  item.className = `thread-item${session.thread_id === threadId ? " active" : ""}`;
  item.dataset.threadId = session.thread_id;
  item.title = `${session.title || "未命名会话"}（右键可重命名或置顶）`;
  const title = document.createElement("span");
  title.className = "thread-item-title";
  if (session.pinned) {
    const pin = document.createElement("span");
    pin.className = "thread-pin-badge";
    pin.textContent = "📌";
    title.append(pin);
  }
  title.append(document.createTextNode(compactThreadTitle(session.title)));
  if (runningThreadIds.has(session.thread_id)) {
    const running = document.createElement("span");
    running.className = "thread-running-badge";
    running.textContent = "运行中";
    title.append(running);
  }
  const meta = document.createElement("span");
  meta.className = "thread-item-meta";
  meta.textContent = `${session.message_count || 0} 条消息`;
  item.append(title, meta);
  item.addEventListener("click", () => recoverThread({
    thread_id: session.thread_id,
    instruction: session.title,
  }));
  item.addEventListener("contextmenu", (event) => openThreadContextMenu(event, session));
  return item;
}

async function loadSidebarThreads({ reset = true, silent = false } = {}) {
  const request = ++sidebarRequest;
  if (reset) sidebarThreadLimit = SIDEBAR_INITIAL_THREADS;
  if (!silent) sidebarThreadStatus.textContent = "正在加载会话…";
  try {
    const response = await serviceFetch(`/threads?limit=${sidebarThreadLimit + 1}&offset=0`);
    if (!response.ok) throw await apiError(response, "读取会话列表失败");
    const payload = await response.json();
    if (request !== sidebarRequest) return;
    if (!Array.isArray(payload.threads)) throw new Error("会话列表格式无效");
    const hasMore = Boolean(payload.has_more) || payload.threads.length > sidebarThreadLimit;
    sidebarHasMoreThreads = hasMore;
    const visibleThreads = payload.threads.slice(0, sidebarThreadLimit);
    sidebarThreadList.replaceChildren(...visibleThreads.map(renderSidebarThread));
    sidebarThreadStatus.textContent = visibleThreads.length ? "" : "还没有已保存的会话";
    if (sidebarThreadExpandButton) {
      if (hasMore) {
        sidebarThreadExpandButton.textContent = "显示更多";
        sidebarThreadExpandButton.hidden = false;
      } else if (sidebarThreadLimit > SIDEBAR_INITIAL_THREADS && visibleThreads.length > SIDEBAR_INITIAL_THREADS) {
        sidebarThreadExpandButton.textContent = "收起";
        sidebarThreadExpandButton.hidden = false;
      } else {
        sidebarThreadExpandButton.hidden = true;
      }
    }
  } catch (error) {
    if (request !== sidebarRequest || silent) return;
    sidebarThreadList.replaceChildren();
    sidebarThreadStatus.textContent = error.message;
    if (sidebarThreadExpandButton) sidebarThreadExpandButton.hidden = true;
  }
}

let sidebarSyncTimer = null;
let lastSidebarRunsSig = "";

async function syncBackgroundRunsToSidebar() {
  if ((typeof document !== "undefined" && document.hidden) || !serviceOrigin) return;
  try {
    const resp = await serviceFetch(historyPath("/runs?limit=10&offset=0", "current"));
    if (!resp.ok) return;
    const runs = await resp.json();
    if (!Array.isArray(runs)) return;
    const nextRunning = new Set();
    for (const r of runs) {
      if (r && r.status === "running" && r.thread_id) nextRunning.add(r.thread_id);
    }
    if (activeRunId && threadId) nextRunning.add(threadId);
    const sig = runs.slice(0, 6).map((r) => `${r.run_id || ""}:${r.status || ""}`).join("|");
    const runningChanged = nextRunning.size !== runningThreadIds.size
      || [...nextRunning].some((id) => !runningThreadIds.has(id));
    if (runningChanged || (lastSidebarRunsSig && sig !== lastSidebarRunsSig)) {
      runningThreadIds.clear();
      for (const id of nextRunning) runningThreadIds.add(id);
      lastSidebarRunsSig = sig;
      void loadSidebarThreads({ reset: false, silent: true });
    } else if (!lastSidebarRunsSig) {
      lastSidebarRunsSig = sig;
      if (nextRunning.size) {
        for (const id of nextRunning) runningThreadIds.add(id);
        void loadSidebarThreads({ reset: false, silent: true });
      }
    }
  } catch {
    // 后台轮询静默忽略瞬时异常。
  }
}

function startSidebarBackgroundSync() {
  if (sidebarSyncTimer || typeof setInterval !== "function") return;
  void syncBackgroundRunsToSidebar();
  sidebarSyncTimer = setInterval(() => { void syncBackgroundRunsToSidebar(); }, 5000);
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) void syncBackgroundRunsToSidebar();
    });
  }
}

function renderHistoryThread(session) {
  const item = document.createElement("article");
  item.className = "history-session-item";
  item.addEventListener("contextmenu", (event) => openThreadContextMenu(event, session));

  const title = document.createElement("div");
  title.className = "history-session-title";
  if (session.pinned) {
    const pin = document.createElement("span");
    pin.className = "thread-pin-badge";
    pin.textContent = "📌";
    title.append(pin);
  }
  title.append(document.createTextNode(session.title || "未命名会话"));
  if (runningThreadIds.has(session.thread_id)) {
    const running = document.createElement("span");
    running.className = "thread-running-badge";
    running.textContent = "运行中";
    title.append(running);
  }

  const meta = document.createElement("div");
  meta.className = "history-session-meta";
  meta.textContent = `${session.pinned ? "已置顶 · " : ""}${session.message_count || 0} 条消息 · 会话 ${session.thread_id.slice(-8)}`;

  const preview = document.createElement("div");
  preview.className = "history-session-preview";
  preview.textContent = session.preview || "没有可预览的消息";

  const actions = document.createElement("div");
  actions.className = "history-item-actions";
  const restore = document.createElement("button");
  restore.type = "button";
  restore.className = "history-action";
  restore.textContent = "打开并继续对话";
  restore.disabled = Boolean(activeRunId);
  restore.addEventListener("click", () => recoverThread({
    thread_id: session.thread_id,
    instruction: session.title,
  }, historyScope.value));

  const pinToggle = document.createElement("button");
  pinToggle.type = "button";
  pinToggle.className = "history-action";
  pinToggle.textContent = session.pinned ? "取消置顶" : "置顶";
  pinToggle.addEventListener("click", async () => {
    try {
      await patchThreadMeta(session.thread_id, { pinned: !session.pinned });
    } catch (error) {
      sessionHistoryStatus.textContent = error.message;
    }
  });

  const rename = document.createElement("button");
  rename.type = "button";
  rename.className = "history-action";
  rename.textContent = "重命名";
  rename.addEventListener("click", async () => {
    const nextTitle = window.prompt("请输入新的会话标题：", session.title || "");
    if (nextTitle === null) return;
    try {
      await patchThreadMeta(session.thread_id, { title: nextTitle.trim() });
    } catch (error) {
      sessionHistoryStatus.textContent = error.message;
    }
  });

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "history-action danger";
  remove.textContent = "删除会话";
  remove.addEventListener("click", async () => {
    if (!window.confirm("删除整个会话会清除 Checkpointer 记忆和关联运行记录，且无法恢复。继续吗？")) return;
    try {
      const response = await serviceFetch(historyPath(`/threads?thread_id=${encodeURIComponent(session.thread_id)}`), { method: "DELETE" });
      if (!response.ok) throw await apiError(response, "删除会话失败");
      if (threadId === session.thread_id) newChatButton.click();
      await Promise.all([loadThreadHistory(true), loadRunHistory(true), loadSidebarThreads()]);
    } catch (error) {
      sessionHistoryStatus.textContent = error.message;
    }
  });

  actions.append(restore, pinToggle, rename, remove);
  item.append(title, meta, preview, actions);
  return item;
}

async function loadThreadHistory(reset = false) {
  if (sessionHistoryLoading) return;
  const searchQuery = sessionSearchInput?.value?.trim() || "";
  if (reset) {
    sessionHistoryOffset = 0;
    sessionHistoryHasMore = false;
    sessionHistoryList.replaceChildren();
  }
  sessionHistoryLoading = true;
  updateHistoryControls();
  sessionHistoryStatus.textContent = searchQuery
    ? `正在搜索“${searchQuery}”…`
    : (sessionHistoryOffset ? `已加载 ${sessionHistoryOffset} 个会话，正在读取更多…` : "正在加载会话…");
  try {
    const endpoint = searchQuery
      ? historyPath(`/threads/search?q=${encodeURIComponent(searchQuery)}&limit=50`)
      : historyPath(`/threads?limit=50&offset=${sessionHistoryOffset}`);
    const response = await serviceFetch(endpoint);
    if (!response.ok) throw await apiError(response, "读取会话列表失败");
    const payload = await response.json();
    if (!Array.isArray(payload.threads)) throw new Error("会话列表格式无效");
    for (const session of payload.threads) sessionHistoryList.append(renderHistoryThread(session));
    sessionHistoryOffset += payload.threads.length;
    sessionHistoryHasMore = searchQuery ? false : Boolean(payload.has_more);
    sessionHistoryLoadMoreButton.hidden = !sessionHistoryHasMore;
    if (sessionHistoryOffset === 0) {
      const empty = document.createElement("div");
      empty.className = "history-empty";
      empty.textContent = searchQuery
        ? `未找到包含“${searchQuery}”的历史会话。`
        : "暂无历史会话。已保存的 Checkpointer 会话会显示在这里。";
      sessionHistoryList.append(empty);
      sessionHistoryStatus.textContent = searchQuery ? "没有匹配会话" : "暂无历史会话";
    } else {
      sessionHistoryStatus.textContent = searchQuery
        ? `找到 ${sessionHistoryOffset} 个匹配会话`
        : `已加载 ${sessionHistoryOffset} 个会话${sessionHistoryHasMore ? "，可继续向前翻阅" : ""}`;
    }
  } catch (error) {
    sessionHistoryStatus.textContent = error.message;
  } finally {
    sessionHistoryLoading = false;
    updateHistoryControls();
  }
}

function renderHistoryRun(run) {
  const item = document.createElement("article");
  item.className = "history-item";

  const header = document.createElement("div");
  header.className = "history-item-head";
  const titleGroup = document.createElement("div");
  titleGroup.style.minWidth = "0";
  const title = document.createElement("div");
  title.className = "history-item-title";
  title.textContent = run.task_name || "未命名任务";
  const meta = document.createElement("div");
  meta.className = "history-item-meta";
  meta.textContent = `${formatRunDate(run.started_at)} · ${formatRunDuration(run.duration_ms)} · ${run.trigger || "未知来源"}`;
  titleGroup.append(title, meta);
  const status = document.createElement("span");
  status.className = "history-status-badge";
  status.dataset.state = run.status || "";
  status.textContent = runStatusLabels[run.status] || run.status || "状态未知";
  header.append(titleGroup, status);

  const instruction = document.createElement("div");
  instruction.className = "history-instruction";
  instruction.textContent = run.instruction || "（没有任务指令）";

  item.append(header, instruction);
  const metrics = document.createElement("details");
  metrics.className = "history-output";
  const metricsSummary = document.createElement("summary");
  metricsSummary.textContent = `运行指标 · ${run.model_provider && run.model_name ? `${run.model_provider}/${run.model_name}` : "模型未知"}`;
  const metricsBody = document.createElement("pre");
  const known = (value, suffix = "") => value == null ? "未知" : `${value}${suffix}`;
  metricsBody.textContent = [
    `运行 ID：${run.run_id}`,
    `模型调用：${known(run.model_calls)} 次；失败：${known(run.model_errors)} 次；耗时：${known(run.model_duration_ms, " 毫秒")}`,
    `工具调用：${known(run.tool_calls)} 次；失败：${known(run.tool_errors)} 次；耗时：${known(run.tool_duration_ms, " 毫秒")}`,
    `输入 Token：${known(run.input_tokens)}；输出 Token：${known(run.output_tokens)}；合计：${known(run.total_tokens)}`,
    `估算费用：${run.estimated_cost == null ? "未知（没有已核实价格）" : run.estimated_cost}`,
  ].join("\n");
  const calls = document.createElement("div");
  calls.textContent = "正在读取调用记录…";
  metrics.append(metricsSummary, metricsBody, calls);
  metrics.addEventListener("toggle", () => {
    if (metrics.open && !metrics.dataset.loaded) {
      metrics.dataset.loaded = "true";
      void loadCallsForRun(run, calls, historyScope.value);
    }
  });
  item.append(metrics);
  const checks = document.createElement("div");
  checks.className = "history-checks";
  checks.textContent = "正在读取检查记录…";
  item.append(checks);
  void loadChecksForRun(run, checks, historyScope.value);
  const approvals = document.createElement("div");
  approvals.className = "history-checks";
  approvals.textContent = "正在读取审批记录…";
  item.append(approvals);
  void loadApprovalsForRun(run, approvals, historyScope.value);
  const recordedText = run.output || run.error;
  if (recordedText) {
    const output = document.createElement("details");
    output.className = "history-output";
    const summary = document.createElement("summary");
    summary.textContent = run.error ? "查看错误信息" : "查看运行输出";
    const content = document.createElement("pre");
    content.textContent = recordedText;
    output.append(summary, content);
    item.append(output);
  }

  const actions = document.createElement("div");
  actions.className = "history-item-actions";
  const restore = document.createElement("button");
  restore.type = "button";
  restore.className = "history-action";
  restore.textContent = "打开历史会话";
  restore.disabled = Boolean(activeRunId) || run.status === "running";
  if (run.status === "running") restore.title = "任务仍在运行；刷新历史状态后再打开会话";
  restore.addEventListener("click", () => recoverThread(run, historyScope.value));

  if ((run.status === "interrupted" || run.status === "paused") && historyScope.value === "current") {
    const takeoverBtn = document.createElement("button");
    takeoverBtn.type = "button";
    takeoverBtn.className = "history-action";
    takeoverBtn.textContent = "接管与继续";
    takeoverBtn.disabled = Boolean(activeRunId);
    takeoverBtn.addEventListener("click", async () => {
      if (!await recoverThread(run, "current")) return;
      await loadTakeoverCard(run.run_id);
      historyDialog.close();
    });
    actions.append(takeoverBtn);

    if (run.status === "interrupted") {
      const resume = document.createElement("button");
      resume.type = "button";
      resume.className = "history-action";
      resume.textContent = "尝试安全续跑";
      resume.disabled = Boolean(activeRunId);
      resume.title = "只允许从待执行的只读工具步骤继续；审批必须重新进行";
      resume.addEventListener("click", async () => {
        if (!await recoverThread(run, "current")) return;
        await launchTakeoverResume(run);
      });
      actions.append(resume);
    }
  }

  const deleteRun = document.createElement("button");
  deleteRun.type = "button";
  deleteRun.className = "history-action danger";
  deleteRun.textContent = "删除此记录";
  deleteRun.addEventListener("click", async () => {
    if (!window.confirm("删除这条运行记录？会话记忆会保留。")) return;
    try {
      const response = await serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}`), { method: "DELETE" });
      if (!response.ok) throw await apiError(response, "删除运行记录失败");
      await loadRunHistory(true);
    } catch (error) {
      historyStatus.textContent = error.message;
    }
  });

  const deleteThread = document.createElement("button");
  deleteThread.type = "button";
  deleteThread.className = "history-action danger";
  deleteThread.textContent = "删除整个会话";
  deleteThread.addEventListener("click", async () => {
    if (!window.confirm("删除整个会话会清除该会话的 Checkpointer 记忆和所有关联运行记录，且无法恢复。继续吗？")) return;
    try {
      const response = await serviceFetch(historyPath(`/threads?thread_id=${encodeURIComponent(run.thread_id)}`), { method: "DELETE" });
      if (!response.ok) throw await apiError(response, "删除会话失败");
      if (threadId === run.thread_id) newChatButton.click();
      await Promise.all([loadThreadHistory(true), loadRunHistory(true), loadSidebarThreads()]);
    } catch (error) {
      historyStatus.textContent = error.message;
    }
  });
  const reportPath = extractVerifiedReportPath(run.output);
  if (reportPath) {
    const locate = document.createElement("button");
    locate.type = "button";
    locate.className = "history-action";
    locate.textContent = "定位报告";
    locate.title = reportPath;
    locate.addEventListener("click", () => revealWorkspaceFile(reportPath));
    actions.append(restore, locate, deleteRun, deleteThread);
  } else {
    actions.append(restore, deleteRun, deleteThread);
  }
  item.append(actions);
  return item;
}

function renderCheckModel(check, container, repair) {
  const details = document.createElement("details");
  details.className = "history-output";
  const summary = document.createElement("summary");
  const argv = Array.isArray(check.argv) ? check.argv.join(" ") : "（参数不可恢复）";
  summary.textContent = `${check.category || "检查"} · ${check.status || "未知状态"} · ${argv}`;
  const body = document.createElement("pre");
  body.textContent = [
    `目录：${check.cwd || "（未知）"}`,
    `超时：${check.timeout_seconds ?? "（未知）"} 秒`,
    `退出码：${check.exit_code ?? "（无）"}`,
    `本次轮次：${check.repair_round ?? 0}`,
    `累计尝试：${check.repair_rounds ?? 0}`,
    `备份：${(check.repair_backup_ids || []).join("、") || "（无）"}`,
    `修复状态：${(check.repair_sessions || []).map((session) => `${session.status}（${session.attempts} 轮）`).join("、") || "（无）"}`,
    "输出摘要：",
    check.output_summary || "（无输出）",
  ].join("\n");
  details.append(summary, body);
  container.append(details);
  if (check.repairable && repair) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "history-action";
    button.textContent = "修复此检查";
    button.addEventListener("click", repair);
    container.append(button);
  }
}

async function loadChecksForRun(run, container, scope = "current") {
  try {
    const response = await serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}/checks`, scope));
    if (!response.ok) throw await apiError(response, "读取检查记录失败");
    const checks = await response.json();
    container.replaceChildren();
    if (!checks.length) {
      container.textContent = "这次运行没有开发检查记录。";
      return;
    }
    for (const check of checks) {
      const canRepair = scope === "current" && check.repairable;
      renderCheckModel(check, container, canRepair ? async () => {
        if (await recoverThread(run, scope)) startRepair({ runId: run.run_id, callId: check.call_id });
      } : null);
    }
  } catch (error) {
    container.textContent = error.message;
  }
}

async function loadApprovalsForRun(run, container, scope = "current") {
  try {
    const response = await serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}/approvals`, scope));
    if (!response.ok) throw await apiError(response, "读取审批记录失败");
    const approvals = await response.json();
    container.replaceChildren();
    if (!approvals.length) {
      container.textContent = "这次运行没有持久审批记录；旧运行可能未记录。";
      return;
    }
    const outcomes = { approved: "已批准", rejected: "已拒绝", timed_out: "已超时", cancelled: "已取消", failed: "审批失败" };
    const statuses = { running: "执行中", succeeded: "执行成功", failed: "执行失败", interrupted: "执行中断" };
    for (const approval of approvals) {
      const details = document.createElement("details");
      details.className = "history-output";
      const summary = document.createElement("summary");
      const commandStatus = approval.command_status;
      const execution = commandStatus || approval.execution_status;
      summary.textContent = `审批 · ${approval.tool_name} · ${outcomes[approval.outcome] || approval.outcome} · ${statuses[execution] || execution || "未执行或状态未知"}`;
      const body = document.createElement("pre");
      body.textContent = [
        `调用 ID：${approval.call_id}`,
        `风险等级：${approval.risk_level}`,
        `决定时间：${formatRunDate(approval.decided_at * 1000)}`,
        `执行耗时：${approval.execution_duration_ms == null ? "未知" : `${approval.execution_duration_ms} 毫秒`}`,
        `命令退出码：${approval.exit_code == null ? "无记录" : approval.exit_code}`,
        `备份 ID：${(approval.backup_ids || []).join("、") || "无记录"}`,
      ].join("\n");
      details.append(summary, body);
      container.append(details);
    }
  } catch (error) {
    container.textContent = error.message;
  }
}

async function loadCallsForRun(run, container, scope = "current") {
  try {
    const [callsResp, ctxResp] = await Promise.all([
      serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}/calls`, scope)),
      serviceFetch(historyPath(`/runs/${encodeURIComponent(run.run_id)}/context`, scope)),
    ]);
    if (!callsResp.ok) throw await apiError(callsResp, "读取调用记录失败");
    const calls = await callsResp.json();
    const ctxData = ctxResp.ok ? await ctxResp.json().catch(() => ({})) : {};
    container.replaceChildren();
    if (ctxData.context_debug) {
      const dbg = ctxData.context_debug;
      const box = document.createElement("pre");
      box.className = "memory-item-content";
      box.textContent = [
        `上下文调试：估算输入 ${dbg.estimated_input_tokens ?? "未知"} / 预算 ${dbg.budget_tokens ?? "未知"} tokens`,
        `系统提示：${dbg.system_chars ?? 0} 字符（约 ${dbg.system_tokens_approx ?? 0} tokens） · 可用工具 ${dbg.available_tools_count ?? 0} 个`,
        `注入情况：Skill=${dbg.skill_injected ? `${dbg.skill_chars} 字符` : "无"} · MCP=${dbg.mcp_injected ? `${dbg.mcp_chars} 字符` : "无"} · 记忆=${dbg.memory_injected ? `${dbg.memory_chars} 字符` : "无"}`,
        `消息压缩：原始 ${dbg.raw_messages_count ?? 0} 条 → 发送 ${dbg.sent_messages_count ?? 0} 条 · ${dbg.compacted ? `已压缩（摘要 ${dbg.compacted_summary_chars ?? 0} 字符）` : "未压缩"}`,
      ].join("\n");
      container.append(box);
    }
    if (!calls.length) {
      const empty = document.createElement("div");
      empty.textContent = "没有逐次调用记录；旧运行可能未记录。";
      container.append(empty);
      return;
    }
    for (const call of calls) {
      const line = document.createElement("div");
      const tokens = call.kind === "model"
        ? ` · Token ${call.total_tokens == null ? "未知" : call.total_tokens}` : "";
      line.textContent = `${formatRunDate(call.finished_at * 1000)} · ${call.kind === "model" ? "模型" : call.name || "工具"} · ${call.status === "succeeded" ? "成功" : "失败"} · ${call.duration_ms} 毫秒${tokens}${call.error_type ? ` · ${call.error_type}` : ""}`;
      container.append(line);
    }
  } catch (error) {
    container.textContent = error.message;
  }
}

async function loadChecksForChat(runId) {
  try {
    const response = await serviceFetch(historyPath(`/runs/${encodeURIComponent(runId)}/checks`));
    if (!response.ok) return;
    const checks = await response.json();
    for (const check of checks) {
      const card = toolCards.get(check.call_id);
      if (!card?.details || card.checkRendered) continue;
      card.checkRendered = true;
      renderCheckModel(check, card.details, check.repairable
        ? () => startRepair({ runId, callId: check.call_id }) : null);
    }
    if (checks.length) {
      const latest = checks[checks.length - 1];
      if (!engineeringState.lastCheck || engineeringState.lastCheck.callId === latest.call_id) {
        engineeringState.lastCheck = {
          callId: latest.call_id,
          runId,
          argv: Array.isArray(latest.argv) ? latest.argv : [],
          status: latest.status || "failed",
          exitCode: latest.exit_code ?? null,
          durationMs: engineeringState.lastCheck?.durationMs ?? null,
          category: latest.category || "",
        };
        renderEngineeringVerify();
      }
    }
  } catch {
    // 聊天工具结果仍保留原始回执；历史面板可再次查询持久化检查记录。
  }
}

async function loadRunHistory(reset = false) {
  if (reset) {
    historyGeneration += 1;
    historyOffset = 0;
    historyHasMore = false;
    historyList.replaceChildren();
  }
  if (historyLoading) {
    if (reset) historyReloadPending = true;
    return;
  }
  const generation = historyGeneration;
  historyLoading = true;
  updateHistoryControls();
  historyStatus.textContent = historyOffset ? `已加载 ${historyOffset} 条记录，正在读取更多…` : "正在加载运行记录…";
  try {
    const range = historyDateRange(historyDateStart.value, historyDateEnd.value);
    const params = new URLSearchParams({ limit: "50", offset: String(historyOffset) });
    if (range.startedAfter !== null) params.set("started_after", String(range.startedAfter));
    if (range.startedBefore !== null) params.set("started_before", String(range.startedBefore));
    const response = await serviceFetch(historyPath(`/runs?${params}`));
    if (!response.ok) throw await apiError(response, "读取运行记录失败");
    const runs = await response.json();
    if (generation !== historyGeneration) return;
    if (!Array.isArray(runs) || !runs.every(isHistoryRunRecord)) {
      throw new Error("运行记录格式无效：缺少运行编号或开始时间");
    }
    for (const run of runs) historyList.append(renderHistoryRun(run));
    historyOffset += runs.length;
    historyHasMore = runs.length === 50;
    clearHistoryButton.disabled = historyOffset === 0;
    historyLoadMoreButton.hidden = !historyHasMore;
    if (historyOffset === 0) {
      const empty = document.createElement("div");
      empty.className = "history-empty";
      const filtered = historyDateStart.value || historyDateEnd.value;
      empty.textContent = filtered
        ? "该日期范围内没有运行记录。"
        : "还没有运行记录。提交任务后，历史会显示在这里。";
      historyList.append(empty);
      historyStatus.textContent = filtered ? "该日期范围内无记录" : "暂无运行记录";
    } else {
      historyStatus.textContent = `已加载 ${historyOffset} 条记录${historyHasMore ? "，可继续向前翻阅" : ""}`;
    }
  } catch (error) {
    if (generation === historyGeneration) historyStatus.textContent = error.message;
  } finally {
    historyLoading = false;
    updateHistoryControls();
    if (historyReloadPending) {
      historyReloadPending = false;
      void loadRunHistory(false);
    }
  }
}

async function recoverThread(run, scope = "current") {
  if (sendButton.disabled) return false;
  const request = ++recoveryRequest;
  stopHistoryRunWatch();
  try {
    const response = await serviceFetch(historyPath(`/threads/messages?thread_id=${encodeURIComponent(run.thread_id)}`, scope));
    if (!response.ok) throw await apiError(response, "读取会话内容失败");
    const snapshot = await response.json();
    if (request !== recoveryRequest) return false;
    threadId = snapshot.thread_id || run.thread_id;
    activeRunId = null;
    currentTask = null;
    currentAssistantBubble = null;
    toolCards.clear();
    toolRecordGroups.clear();
    activeStepToolGroups.clear();
    clearLiveThinking();
    inlineTodoCards.clear();
    closePendingApprovals();
    renderExecutionTodos([], 0);
    messages.replaceChildren();
    messages.classList.remove("empty-state");

    const historyMessages = Array.isArray(snapshot.messages) ? snapshot.messages : [];
    if (!run?.status || !run?.run_id) {
      try {
        const runsResp = await serviceFetch(historyPath("/runs?limit=20&offset=0", scope));
        if (runsResp.ok) {
          const runsPayload = await runsResp.json();
          const matched = Array.isArray(runsPayload)
            ? runsPayload.find((item) => item && item.thread_id === (snapshot.thread_id || run.thread_id))
            : null;
          if (matched) run = { ...run, ...matched };
        }
      } catch (_err) {
        // 补查运行状态失败不阻塞打开历史会话。
      }
      if (request !== recoveryRequest) return false;
    }
    const historyPlans = Array.isArray(snapshot.plans) && snapshot.plans.length
      ? snapshot.plans
      : (snapshot.plan && Array.isArray(snapshot.plan.todos) ? [snapshot.plan] : []);
    const usedPlans = new Set();

    const renderHistoryPlanForTurn = (userText, hasTodoSignal, isLastTurn) => {
      let matchedIndex = -1;
      const trimmedUser = (userText || "").trim();
      if (trimmedUser) {
        matchedIndex = historyPlans.findIndex((p, idx) => !usedPlans.has(idx) && (p.run_instruction || "").trim() === trimmedUser);
      }
      if (matchedIndex === -1 && hasTodoSignal) {
        matchedIndex = historyPlans.findIndex((_, idx) => !usedPlans.has(idx));
      }
      if (matchedIndex === -1 && isLastTurn && historyPlans.length === 1 && !usedPlans.has(0)) {
        matchedIndex = 0;
      }
      if (matchedIndex === -1) return;
      usedPlans.add(matchedIndex);
      const planItem = historyPlans[matchedIndex];
      if (!planItem || !Array.isArray(planItem.todos) || !planItem.todos.length) return;
      const planKey = planItem.run_id || `history-${matchedIndex}`;
      renderExecutionTodos(planItem.todos, planItem.plan_version, planKey);
      if (isLastTurn) {
        renderPlanPermissionPreview(planItem.permission_preview, planKey);
      }
      const historyCard = inlineTodoCards.get(getActiveTodoKey(planKey));
      if (historyCard) setInlineTodoOpen(historyCard, false);
    };

    const turns = [];
    for (const message of historyMessages) {
      if (message.role === "user" || !turns.length) {
        turns.push({ userText: message.role === "user" ? (message.content || "") : "", messages: [message], hasTodo: false });
      } else {
        const curTurn = turns[turns.length - 1];
        curTurn.messages.push(message);
        if ((message.role === "tool" && message.name === "write_todos")
          || (message.role === "assistant" && typeof message.content === "string" && message.content.includes("write_todos("))) {
          curTurn.hasTodo = true;
        }
      }
    }
    const isHistoryToolMessage = (msg) => {
      if (!msg) return false;
      if (msg.role === "tool") return true;
      return msg.role === "assistant"
        && typeof msg.content === "string"
        && msg.content.startsWith("调用工具：");
    };

    const appendHistoryToolGroup = (items) => {
      if (!items.length) return;
      const container = document.createElement("section");
      container.className = "tool-record-group";
      container.dataset.state = "done";
      const details = document.createElement("details");
      details.open = false;
      const summary = document.createElement("summary");
      summary.className = "tool-record-summary";
      const title = document.createElement("span");
      title.className = "tool-record-title";
      const resultCount = items.filter((m) => m.role === "tool").length;
      const toolLabel = resultCount > 0 ? `${resultCount} 次工具调用` : `${items.length} 条记录`;
      title.textContent = "执行过程";
      const meta = document.createElement("span");
      meta.className = "tool-record-meta";
      meta.textContent = `${toolLabel}（点击展开）`;
      const caret = document.createElement("span");
      caret.className = "tool-record-caret";
      caret.setAttribute("aria-hidden", "true");
      caret.textContent = "⌄";
      summary.append(title, meta, caret);
      const list = document.createElement("div");
      list.className = "tool-record-list";
      const grouped = [];
      for (let i = 0; i < items.length; i += 1) {
        const cur = items[i];
        const next = items[i + 1];
        if (cur.role !== "tool" && next && next.role === "tool") {
          grouped.push({ call: cur, result: next });
          i += 1;
        } else if (cur.role === "tool") {
          grouped.push({ call: null, result: cur });
        } else {
          grouped.push({ call: cur, result: null });
        }
      }
      for (const pair of grouped) {
        const entry = document.createElement("details");
        entry.className = "history-tool-item";
        entry.open = false;
        const entrySummary = document.createElement("summary");
        entrySummary.className = "history-tool-summary";
        const roleLabel = document.createElement("span");
        roleLabel.className = "history-tool-role";
        const toolName = pair.result?.name || (String(pair.call?.content || "").match(/^调用工具：([^(]+)/)?.[1] || "调用").trim();
        roleLabel.textContent = pair.result ? `工具 · ${toolName}` : "调用参数";
        const preview = document.createElement("span");
        preview.className = "history-tool-preview";
        const previewSource = pair.result?.content || pair.call?.content || "";
        const firstLine = String(previewSource).replace(/\s+/g, " ").trim();
        preview.textContent = firstLine.length > 72 ? `${firstLine.slice(0, 71)}…` : firstLine;
        const itemCaret = document.createElement("span");
        itemCaret.className = "tool-record-caret";
        itemCaret.setAttribute("aria-hidden", "true");
        itemCaret.textContent = "⌄";
        entrySummary.append(roleLabel, preview, itemCaret);
        const body = document.createElement("pre");
        body.className = "history-tool-body";
        if (pair.call && pair.result) {
          body.textContent = `${pair.call.content || ""}\n\n返回结果：\n${pair.result.content || ""}`;
        } else {
          body.textContent = (pair.result?.content || pair.call?.content || "");
        }
        entry.append(entrySummary, body);
        list.append(entry);
      }
      details.append(summary, list);
      container.append(details);
      messages.append(container);
    };

    turns.forEach((turn, idx) => {
      const skipLiveTools = run.status === "running" && idx === turns.length - 1;
      let pendingTools = [];
      const flushTools = () => {
        if (!pendingTools.length) return;
        if (!skipLiveTools) appendHistoryToolGroup(pendingTools);
        pendingTools = [];
      };
      for (const message of turn.messages) {
        if (isHistoryToolMessage(message)) {
          pendingTools.push(message);
          continue;
        }
        flushTools();
        if (message.role === "user") addMessage("user", "你", message.content || "");
        else addMessage("assistant", "Agent", message.content || "");
      }
      flushTools();
      renderHistoryPlanForTurn(turn.userText, turn.hasTodo, idx === turns.length - 1);
    });
    if (!historyMessages.length) {
      addMessage("user", "你", run.instruction || "（没有任务指令）");
      if (run.output) addMessage("assistant", "Agent", run.output);
      else if (run.error) addNotice(`该次运行未完成：${run.error}`, true);
      addNotice("没有找到保存的对话消息；显示的是运行记录快照。后续消息不会重发这次任务。");
    }
    if (snapshot.truncated) addNotice("会话较长，当前只显示最近 500 条消息；继续对话仍沿用完整会话记忆。");
    if (scope === "legacy") addNotice(`发送下一条消息后，这个旧会话将归入「${directoryLabel(currentWorkingDirectory)}」。`);
    if (run.status === "interrupted") addNotice("这次运行在服务重启时中断；当前展示的是已保存内容。已执行操作不会回滚。", true);
    if (run.status === "cancelled") addNotice("这次运行已取消；已执行操作不会回滚，请先核对成果再继续。", true);
    if (run.status === "failed" && historyMessages.length && run.error) addNotice(`该次运行失败：${run.error}`, true);
    if (run.status === "running") startHistoryRunWatch(run, scope, request);
    // 若仍有未匹配到具体轮次的计划快照，按时间顺序补挂在末尾并折叠。
    historyPlans.forEach((planItem, idx) => {
      if (usedPlans.has(idx) || !planItem || !Array.isArray(planItem.todos) || !planItem.todos.length) return;
      const planKey = planItem.run_id || `history-${idx}`;
      renderExecutionTodos(planItem.todos, planItem.plan_version, planKey);
      if (idx === historyPlans.length - 1) {
        renderPlanPermissionPreview(planItem.permission_preview, planKey);
      }
      const historyCard = inlineTodoCards.get(getActiveTodoKey(planKey));
      if (historyCard) setInlineTodoOpen(historyCard, false);
    });
    const reportPath = extractVerifiedReportPath(run?.output);
    if (reportPath) {
      const notice = addNotice(`已记录报告成果：${reportPath}`);
      appendReportLocation(notice, reportPath);
    }

    setBusy(false);
    if (run.status !== "running") {
      setTaskState("idle", "已打开历史会话，可发送新消息；未完成任务不会自动续跑。");
    }
    lastCompletedRunId = run?.run_id || null;
    const lastUserMsg = [...historyMessages].reverse().find((m) => m.role === "user");
    lastUserInstruction = lastUserMsg?.content || run?.instruction || "";
    lastUserAttachments = [];
    if (!lastCompletedRunId && threadId) {
      // 从“历史会话”列表打开时不带 run_id；异步回查最新一轮以补齐“重新生成”按钮和本轮用量统计。
      void (async () => {
        try {
          const runsResp = await serviceFetch(historyPath("/runs?limit=50&offset=0", scope));
          if (!runsResp.ok) return;
          const runsList = await runsResp.json();
          const latestRun = Array.isArray(runsList)
            ? runsList.find((item) => item.thread_id === threadId && item.status !== "running")
            : null;
          if (latestRun?.run_id && threadId === (snapshot.thread_id || run.thread_id) && !activeRunId) {
            lastCompletedRunId = latestRun.run_id;
            updateRegenerateButton();
            void refreshUsagePanel(latestRun.run_id, threadId);
          }
        } catch {
          // 回查失败不阻塞历史会话查看
        }
      })();
    }
    updateRegenerateButton();
    void refreshUsagePanel(lastCompletedRunId, threadId);
    void loadSidebarThreads();
    document.querySelectorAll(".nav-item").forEach((button) => {
      const active = button.dataset.navTarget === "chat";
      button.classList.toggle("active", active);
      if (active) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    });
    historyDialog.close();
    document.querySelector("main.chat-app").dataset.railOpen = "false";
    input.focus();
    return true;
  } catch (error) {
    if (request !== recoveryRequest) return false;
    if (historyDialog.open) historyStatus.textContent = error.message;
    else sidebarThreadStatus.textContent = error.message;
    return false;
  }
}

async function clearRunHistory() {
  if (historyLoading) return;
  const range = currentWorkingDirectory ? historyScope.selectedOptions[0].textContent : "全部";
  if (!window.confirm(`清空「${range}」的运行记录？保存的会话记忆会保留。`)) return;
  try {
    const response = await serviceFetch(historyPath("/runs"), { method: "DELETE" });
    if (!response.ok) throw await apiError(response, "清空运行记录失败");
    await loadRunHistory(true);
  } catch (error) {
    historyStatus.textContent = error.message;
  }
}

function renderRecentTasks() {
  if (!recentTaskList) return;
  recentTaskList.replaceChildren();
  if (!recentTasks.length) {
    const empty = document.createElement("li");
    empty.className = "recent-empty";
    empty.textContent = "完成的任务会显示在这里";
    recentTaskList.append(empty);
    return;
  }
  for (const task of recentTasks) {
    const item = document.createElement("li");
    item.className = "recent-task";
    item.dataset.state = task.state;
    const mark = document.createElement("span");
    mark.className = "recent-task-mark";
    mark.textContent = task.state === "done" ? "✓" : ["running", "pausing", "cancelling"].includes(task.state) ? "◌" : task.state === "error" ? "!" : "Ⅱ";
    const copy = document.createElement("span");
    copy.className = "recent-task-copy";
    const title = document.createElement("strong");
    title.textContent = task.instruction;
    const meta = document.createElement("small");
    const labels = { connecting: "正在连接", running: "执行中", pausing: "正在暂停", paused: "已暂停", cancelling: "正在取消", done: "本轮结束", cancelled: "已取消", error: "未完成" };
    meta.textContent = `${labels[task.state] || "任务"} · ${new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit" }).format(task.createdAt)}`;
    copy.append(title, meta);
    item.append(mark, copy);
    recentTaskList.append(item);
  }
}

async function loadArtifacts() {
  const request = ++artifactRequest;
  const workspace = currentWorkingDirectory;
  artifactList.replaceChildren();
  const empty = document.createElement("li");
  empty.className = "artifact-empty";
  if (!workspace || !serviceAccessToken) {
    empty.textContent = "连接并选择工作目录后显示成果";
    artifactList.append(empty);
    return;
  }
  empty.textContent = "正在读取成果…";
  artifactList.append(empty);
  try {
    const response = await serviceFetch("/artifacts");
    if (!response.ok) throw await apiError(response, "读取成果失败");
    const artifacts = await response.json();
    if (request !== artifactRequest || workspace !== currentWorkingDirectory) return;
    if (!Array.isArray(artifacts)) throw new Error("成果数据格式无效");
    artifactList.replaceChildren();
    if (!artifacts.length) {
      empty.textContent = "当前目录暂无已核验报告";
      artifactList.append(empty);
      return;
    }
    for (const artifact of artifacts) {
      const item = document.createElement("li");
      item.className = "artifact-item";
      const name = document.createElement("strong");
      name.textContent = artifact.name;
      const path = document.createElement("small");
      path.textContent = artifact.path;
      const details = document.createElement("small");
      const size = new Intl.NumberFormat("zh-CN").format(artifact.size_bytes);
      details.textContent = `${size} 字节 · ${new Date(artifact.modified_at).toLocaleString("zh-CN")}`;
      const previewBtn = document.createElement("button");
      previewBtn.type = "button";
      previewBtn.textContent = "预览";
      previewBtn.addEventListener("click", () => {
        if (workspace !== currentWorkingDirectory) return;
        void openArtifactPreview(artifact.relative_path || artifact.path);
      });
      const locate = document.createElement("button");
      locate.type = "button";
      locate.textContent = "在 Finder 中定位";
      locate.addEventListener("click", () => {
        if (workspace !== currentWorkingDirectory) return;
        revealWorkspaceFile(artifact.path);
      });
      item.append(name, path, details, previewBtn, locate);
      artifactList.append(item);
    }
  } catch (error) {
    if (request !== artifactRequest || workspace !== currentWorkingDirectory) return;
    empty.textContent = error.message;
    artifactList.replaceChildren(empty);
  }
}

function beginRecentTask(instruction) {
  currentTask = { instruction, state: "connecting", createdAt: new Date() };
  recentTasks.unshift(currentTask);
  if (recentTasks.length > 4) recentTasks.pop();
  renderRecentTasks();
  setTaskState("connecting", "已收到任务，正在建立执行连接。");
}

function finishCurrentTask(state, description) {
  if (currentTask) {
    currentTask.state = state;
    renderRecentTasks();
  }
  setTaskState(state, description);
}

function setBusy(busy) {
  if (busy) recoveryRequest++;
  if (busy) closeDirectoryMenu();
  sendButton.disabled = busy;
  input.disabled = busy;
  newChatButton.disabled = busy;
  // 任务运行期间锁定目录和会话入口，避免同一轮任务跨工作区。
  if (workingDirectoryButton) workingDirectoryButton.disabled = busy;
  sidebarChooseDirectory.disabled = busy;
  document.querySelectorAll(".saved-directory, .directory-menu-trigger, .thread-item").forEach((item) => { item.disabled = busy; });
  pauseButton.classList.toggle("hidden", !busy);
  cancelButton.classList.toggle("hidden", !busy);
  sendButton.classList.toggle("hidden", busy);
  if (executionModeSelect) executionModeSelect.classList.toggle("hidden", busy);
  const modelBtn = document.querySelector("#modelSwitchButton");
  if (modelBtn) modelBtn.disabled = busy;
  if (busy) document.querySelector("#modelSwitchMenu")?.classList.add("hidden");
  sendButton.classList?.toggle?.("is-busy", busy);
  pauseButton.disabled = false;
  pauseButton.title = "暂停";
  pauseButton.setAttribute("aria-label", "暂停");
  cancelButton.disabled = false;
  cancelButton.title = "取消（Esc）";
  cancelButton.setAttribute("aria-label", "取消");
}

function scrollToBottom() {
  messages.scrollTop = messages.scrollHeight;
}

async function launchTakeoverResume(run, { instruction = "", planTodos = null, planVersion = null, reauthorizePlan = false } = {}) {
  beginRecentTask(`继续：${run.task_name || run.instruction || "暂停任务"}`);
  setBusy(true);
  currentAssistantBubble = null;
  try {
    const ws = await connect();
    const payload = {
      type: "run.resume",
      source_run_id: run.run_id,
      thread_id: run.thread_id,
      workspace: currentWorkingDirectory || undefined,
    };
    if (instruction.trim()) payload.instruction = instruction.trim();
    if (Array.isArray(planTodos) && planTodos.length) {
      payload.plan_todos = planTodos;
      if (typeof planVersion === "number") payload.plan_version = planVersion;
    }
    if (reauthorizePlan) payload.reauthorize_plan = true;
    ws.send(JSON.stringify(payload));
  } catch (error) {
    setBusy(false);
    finishCurrentTask("error", "无法连接到 Agent，任务未继续。");
    addNotice(error.message, true);
  }
}

async function loadTakeoverCard(runId) {
  if (loadedTakeoverRunIds.has(runId)) return;
  try {
    const response = await serviceFetch(historyPath(`/runs/${encodeURIComponent(runId)}/takeover`, "current"));
    if (!response.ok) return;
    const data = await response.json();
    loadedTakeoverRunIds.add(runId);
    const card = document.createElement("article");
    card.className = "takeover-card";

    const head = document.createElement("div");
    head.className = "takeover-head";
    const title = document.createElement("span");
    title.textContent = `人工接管 · ${runStatusLabels[data.run.status] || data.run.status}`;
    const badge = document.createElement("span");
    badge.className = "history-status-badge";
    badge.dataset.state = data.run.status;
    badge.textContent = runStatusLabels[data.run.status] || data.run.status;
    head.append(title, badge);
    card.append(head);

    const meta = document.createElement("div");
    meta.className = "takeover-meta";
    const completedCalls = (data.calls || []).filter((c) => c.kind === "tool" && c.status === "succeeded").length;
    const failedCalls = (data.calls || []).filter((c) => c.kind === "tool" && c.status === "failed").length;
    const approvedBackups = (data.approvals || []).flatMap((a) => a.backup_ids || []);
    const checkSummary = (data.checks || []).map((c) => `${c.category}(退出码 ${c.exit_code ?? "?"})`).join("、") || "无";
    meta.textContent = `已完成工具 ${completedCalls} 项（失败 ${failedCalls} 项） · 文件备份 ${approvedBackups.length} 份 · 检查结果：${checkSummary}`;
    card.append(meta);

    const rec = data.recovery_context;
    if (rec && rec.has_dev_task) {
      const recLine = document.createElement("div");
      recLine.className = "takeover-meta";
      const budget = rec.budget_summary || {};
      const remModel = budget.remaining_model_calls ?? "?";
      const remTool = budget.remaining_tool_calls ?? "?";
      const issueCount = Array.isArray(rec.issue_rounds) ? rec.issue_rounds.length : 0;
      const maxRound = (rec.issue_rounds || []).reduce((m, i) => Math.max(m, i.rounds_used || 0), 0);
      const changedCount = (rec.file_changes_summary?.expected || []).length;
      const unknownCount = (rec.file_changes_summary?.unknown || []).length;
      const pendingWrites = Array.isArray(rec.pending_write_verifications) ? rec.pending_write_verifications.length : 0;
      recLine.textContent = `开发任务 ${rec.task_id} · 计划改动 ${changedCount} 个（未知 ${unknownCount}） · 问题 ${issueCount} 项（最高 ${maxRound}/3 轮） · 剩余预算：模型 ${remModel} 次 / 工具 ${remTool} 次` + (pendingWrites ? ` · 待核实写入 ${pendingWrites} 项` : "");
      card.append(recLine);
    }

    if (Array.isArray(data.baseline_warnings) && data.baseline_warnings.length) {
      const warn = document.createElement("div");
      warn.className = "takeover-warning";
      warn.textContent = `基线提示：${data.baseline_warnings.map((w) => `${w.path || w.backup_id}: ${w.reason}`).join("；")}`;
      card.append(warn);
    }

    const editableTodos = Array.isArray(data.todos) ? data.todos.map((t) => ({ ...t })) : [];
    if (editableTodos.length) {
      const list = document.createElement("div");
      list.className = "takeover-todos";
      editableTodos.forEach((todo) => {
        const row = document.createElement("div");
        row.className = "takeover-todo-row";
        const stateTag = document.createElement("span");
        stateTag.textContent = todo.status === "completed" ? "✓" : todo.status === "skipped" ? "↷" : "○";
        const text = document.createElement("input");
        text.type = "text";
        text.value = todo.content || "";
        text.disabled = todo.status !== "pending";
        text.addEventListener("input", () => {
          todo.content = text.value;
          todo.adjusted_by = "user";
        });
        row.append(stateTag, text);
        if (todo.status === "pending" || todo.status === "in_progress") {
          const skipLabel = document.createElement("label");
          const skipBox = document.createElement("input");
          skipBox.type = "checkbox";
          skipBox.addEventListener("change", () => {
            if (skipBox.checked) {
              todo.status = "skipped";
              todo.reason = "用户接管时跳过";
              todo.adjusted_by = "user";
            } else {
              todo.status = "pending";
              delete todo.reason;
            }
          });
          skipLabel.append(skipBox, " 跳过");
          row.append(skipLabel);
        }
        list.append(row);
      });
      card.append(list);
    }

    const extraInput = document.createElement("textarea");
    extraInput.className = "takeover-input";
    extraInput.rows = 2;
    extraInput.placeholder = data.can_auto_resume
      ? "可补充信息或调整要求（留空则从安全边界直接续跑只读步骤）…"
      : "请补充继续指令或说明下一步要求（旧批准不复用，写操作仍需逐次审批）…";
    card.append(extraInput);

    if (data.resume_block_reason && !data.can_takeover_resume) {
      const block = document.createElement("div");
      block.className = "takeover-warning";
      block.textContent = data.resume_block_reason;
      card.append(block);
    }

    const actionRow = document.createElement("div");
    actionRow.className = "takeover-actions";
    let reauthorizeBox = null;
    if (rec?.can_reauthorize) {
      const reauthLabel = document.createElement("label");
      reauthLabel.style.cssText = "display:inline-flex;align-items:center;gap:6px;font-size:12px;";
      reauthorizeBox = document.createElement("input");
      reauthorizeBox.type = "checkbox";
      reauthorizeBox.checked = false;
      reauthLabel.append(reauthorizeBox, "确认并重新授权继续（核对原目录、副本与未决写入）");
      actionRow.append(reauthLabel);
    }
    const resumeBtn = document.createElement("button");
    resumeBtn.type = "button";
    resumeBtn.className = "history-action";
    resumeBtn.textContent = "从安全边界继续";
    resumeBtn.disabled = !data.can_takeover_resume || Boolean(activeRunId);
    resumeBtn.addEventListener("click", async () => {
      const note = extraInput.value.trim();
      const reauth = Boolean(reauthorizeBox?.checked);
      if (!data.can_auto_resume && !note && !reauth) {
        addNotice("当前检查点需要补充说明或确认重新授权才能从安全边界继续。", true);
        extraInput.focus();
        return;
      }
      resumeBtn.disabled = true;
      await launchTakeoverResume(data.run, {
        instruction: note || (reauth ? "确认恢复授权，请直接基于当前已完成的清单进度继续执行剩余未完成步骤（仅在必要时局部核对变更文件）。" : ""),
        planTodos: editableTodos.length ? editableTodos : null,
        planVersion: typeof currentPlanVersion === "number" ? currentPlanVersion : null,
        reauthorizePlan: reauth,
      });
    });
    actionRow.append(resumeBtn);
    card.append(actionRow);

    messages.append(card);
    scrollToBottom();
  } catch (_) {
    // 接管卡片加载失败不阻塞用户继续输入新对话
  }
}

function formatCost(cost) {
  if (cost == null || Number.isNaN(Number(cost))) return "未知";
  const val = Number(cost);
  return `$${val < 0.01 ? val.toFixed(6) : val.toFixed(4)}`;
}

async function refreshUsagePanel(targetRunId = null, targetThreadId = threadId) {
  if (!usageRunTokens) return;
  try {
    if (targetRunId) {
      const [runResp, ctxResp] = await Promise.all([
        serviceFetch(`/runs/${encodeURIComponent(targetRunId)}`),
        serviceFetch(`/runs/${encodeURIComponent(targetRunId)}/context`).catch(() => null),
      ]);
      if (runResp.ok) {
        const r = await runResp.json();
        usageRunTokens.textContent = r.total_tokens == null ? "—" : `${r.input_tokens ?? 0} / ${r.output_tokens ?? 0}（${r.total_tokens}）`;
        usageRunDuration.textContent = r.duration_ms == null ? "—" : formatRunDuration(r.duration_ms);
        usageRunCost.textContent = formatCost(r.estimated_cost);
        if (usageCostBadge) usageCostBadge.textContent = r.estimated_cost == null ? "未配价格" : formatCost(r.estimated_cost);
      }
      if (ctxResp && ctxResp.ok) {
        const ctxData = await ctxResp.json();
        const cached = ctxData?.context_debug?.cached_tokens;
        usageRunCached.textContent = cached == null ? "—" : String(cached);
      }
    }
    if (targetThreadId) {
      const metricsResp = await serviceFetch(`/metrics?thread_id=${encodeURIComponent(targetThreadId)}`);
      if (metricsResp.ok) {
        const m = await metricsResp.json();
        usageThreadTokens.textContent = m.total_tokens == null ? `${m.runs || 0} 轮` : `${m.total_tokens}（${m.runs || 0} 轮）`;
        usageThreadDuration.textContent = m.duration_ms == null ? "—" : formatRunDuration(m.duration_ms);
        usageThreadCost.textContent = formatCost(m.estimated_cost);
      }
    }
  } catch {
    // 指标读取失败不阻断对话主流程
  }
}

function updateRegenerateButton() {
  messages?.querySelectorAll(".msg-regen-btn").forEach((el) => el.remove());
  if (activeRunId || !lastCompletedRunId || !lastUserInstruction || !threadId) return;
  const assistantRows = messages?.querySelectorAll(".message.assistant") || [];
  const lastRow = assistantRows[assistantRows.length - 1];
  const caption = lastRow?.querySelector(".message-label");
  if (!caption) return;
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "msg-regen-btn";
  btn.textContent = "重新生成";
  btn.title = "重新生成最后一轮回复（注意：不会撤销上一轮已发生的副作用）";
  btn.addEventListener("click", async () => {
    if (activeRunId || sendButton.disabled) return;
    addNotice("正在重新生成最后一轮回复（注意：不会撤销上一轮已发生的副作用，如文件修改或命令执行）。", "warning");
    const regenTarget = lastCompletedRunId;
    const regenInstruction = lastUserInstruction;
    const regenAttachments = [...lastUserAttachments];
    setBusy(true);
    currentAssistantBubble = null;
    try {
      const ws = await connect();
      ws.send(JSON.stringify({
        type: "run.start",
        instruction: regenInstruction,
        task_name: regenInstruction.slice(0, 30),
        thread_id: threadId,
        workspace: currentWorkingDirectory || undefined,
        execution_mode: executionModeSelect?.value || "standard",
        regenerate_of: regenTarget,
        attachments: regenAttachments.length ? regenAttachments : undefined,
      }));
    } catch (error) {
      setBusy(false);
      addNotice(error.message, true);
    }
  });
  caption.append(btn);
}

function stripVerificationFooter(text) {
  if (typeof text !== "string") return "";
  return text.replace(/\n{1,2}\[系统核验\][\s\S]*$/, "").trimEnd();
}

function setMessageContent(bubble, text, formatted = false) {
  if (formatted) {
    bubble.classList.add("markdown-body");
    bubble.replaceChildren(renderMarkdown(stripVerificationFooter(text)));
  } else {
    bubble.classList.remove("markdown-body");
    bubble.textContent = text;
  }
}

function addMessage(role, label, text = "") {
  const welcome = $("#welcome");
  if (welcome) {
    welcome.remove();
    messages.classList.remove("empty-state");
  }
  const row = document.createElement("article");
  row.className = `message ${role}`;
  const content = document.createElement("div");
  content.className = "message-content";
  const caption = document.createElement("div");
  caption.className = "message-label";
  caption.textContent = role === "user" ? "" : label;
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  setMessageContent(bubble, text, role === "assistant" && label === "Agent");
  if (role === "user") {
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "msg-edit-btn";
    editBtn.textContent = "编辑重发";
    editBtn.addEventListener("click", () => {
      input.value = bubble.textContent || text;
      input.focus();
    });
    caption.append(editBtn);
  }
  content.append(caption, bubble);
  row.append(content);
  messages.append(row);
  scrollToBottom();
  return bubble;
}

function extractVerifiedReportPath(text) {
  if (typeof text !== "string" || !text.includes("[系统核验]")) return "";
  const match = text.match(/^文件：(.+)$/m);
  return match ? match[1].trim() : "";
}

function revealWorkspaceFile(path) {
  if (typeof path !== "string" || !path) return;
  if (window.parent !== window) {
    window.parent.postMessage({ type: "automation-agent.reveal-file", path }, window.location.origin);
  } else {
    addNotice(`文件位置：${path}（在桌面应用中支持直接在 Finder 定位）`);
  }
}

function appendReportLocation(notice, path) {
  if (!notice || !path) return;
  const button = document.createElement("button");
  button.type = "button";
  button.className = "notice-action";
  button.textContent = "在 Finder 中定位";
  button.title = path;
  button.addEventListener("click", () => revealWorkspaceFile(path));
  notice.append(button);
  scrollToBottom();
}

function addNotice(text, tone = "info") {
  const notice = document.createElement("div");
  // 保留旧调用的布尔参数兼容，新增 warning 用于不会结束当前任务的问题。
  if (typeof tone === "boolean") tone = tone ? "error" : "info";
  notice.className = `run-notice${tone === "info" ? "" : ` ${tone}`}`;
  notice.textContent = text;
  messages.append(notice);
  scrollToBottom();
  return notice;
}

function updateLiveThinking(label = "正在思考下一步…") {
  if (!liveThinkingEl) {
    liveThinkingEl = document.createElement("div");
    liveThinkingEl.className = "live-thinking-indicator";
    const dots = document.createElement("span");
    dots.className = "live-thinking-dots";
    dots.setAttribute("aria-hidden", "true");
    dots.innerHTML = "<span></span><span></span><span></span>";
    const textEl = document.createElement("span");
    textEl.className = "live-thinking-text";
    const timeEl = document.createElement("span");
    timeEl.className = "live-thinking-time";
    liveThinkingEl.append(dots, textEl, timeEl);
    liveThinkingEl._textEl = textEl;
    liveThinkingEl._timeEl = timeEl;
    if (!Number.isFinite(liveThinkingStartedAt) || liveThinkingStartedAt <= 0) {
      liveThinkingStartedAt = Date.now();
    }
  }
  if (liveThinkingEl._textEl) liveThinkingEl._textEl.textContent = label;
  const refreshTime = () => {
    if (!liveThinkingEl?._timeEl) return;
    const sec = Math.max(0, Math.round((Date.now() - liveThinkingStartedAt) / 1000));
    liveThinkingEl._timeEl.textContent = sec >= 60 ? `${Math.floor(sec / 60)}m ${sec % 60}s` : `${sec}s`;
  };
  refreshTime();
  if (!liveThinkingTimer && typeof setInterval === "function") {
    liveThinkingTimer = setInterval(refreshTime, 1000);
  }
  messages.append(liveThinkingEl);
  scrollToBottom();
}

function clearLiveThinking() {
  if (liveThinkingTimer && typeof clearInterval === "function") {
    clearInterval(liveThinkingTimer);
  }
  liveThinkingTimer = null;
  if (liveThinkingEl && typeof liveThinkingEl.remove === "function") {
    liveThinkingEl.remove();
  }
  liveThinkingEl = null;
  liveThinkingStartedAt = 0;
}

function formatToolTimelineAction(name, args, state = "running") {
  const safeArgs = args && typeof args === "object" ? args : {};
  const shortPath = (p) => {
    if (typeof p !== "string" || !p.trim()) return "";
    const parts = p.trim().split("/").filter(Boolean);
    return parts.length > 2 ? parts.slice(-2).join("/") : p.trim();
  };
  let verb = state === "running" ? "Running" : "Executed";
  let target = name || "tool";
  if (["read_file", "code_outline", "file_info", "read_json"].includes(name)) {
    verb = state === "running" ? "Analyzing" : "Analyzed";
    const p = shortPath(safeArgs.path);
    const range = Number.isInteger(safeArgs.offset) && Number.isInteger(safeArgs.limit)
      ? ` #L${safeArgs.offset}-${safeArgs.offset + safeArgs.limit}`
      : "";
    target = p ? `${p}${range}` : name;
  } else if (["edit_file", "edit_files", "write_file", "append_file", "save_json", "restore_file_backup"].includes(name)) {
    verb = state === "running" ? "Editing" : (name === "write_file" ? "Created" : "Edited");
    if (name === "edit_files" && Array.isArray(safeArgs.edits) && safeArgs.edits.length) {
      const first = shortPath(safeArgs.edits[0]?.path);
      target = safeArgs.edits.length > 1 ? `${first} 等 ${safeArgs.edits.length} 个文件` : (first || name);
    } else {
      target = shortPath(safeArgs.path) || name;
    }
  } else if (["search_text", "search_files", "list_files", "directory_tree", "inspect_project_entries", "trace_call_path", "analyze_feature_impact"].includes(name)) {
    verb = state === "running" ? "Searching" : "Searched";
    const detail = safeArgs.query || safeArgs.pattern || safeArgs.symbol || shortPath(safeArgs.path);
    target = detail ? `${name} · ${String(detail).slice(0, 48)}` : name;
  } else if (name === "run_command") {
    verb = state === "running" ? "Running" : "Ran";
    const cmd = Array.isArray(safeArgs.argv) ? safeArgs.argv.join(" ") : "";
    target = cmd ? cmd.slice(0, 72) : "run_command";
  } else if (name === "run_local_acceptance") {
    verb = state === "running" ? "Verifying" : "Verified";
    const cmdText = Array.isArray(safeArgs.start_command) && safeArgs.start_command.length
      ? ` · ${safeArgs.start_command.join(" ").slice(0, 48)}`
      : "";
    const stepText = Array.isArray(safeArgs.script_steps) && safeArgs.script_steps.length
      ? ` · ${safeArgs.script_steps.length} 步`
      : "";
    target = `run_local_acceptance (${safeArgs.case || safeArgs.mode || "auto"}${cmdText}${stepText})`;
  } else if (safeArgs.path || safeArgs.query || safeArgs.title) {
    target = `${name} · ${String(shortPath(safeArgs.path) || safeArgs.query || safeArgs.title).slice(0, 48)}`;
  }
  return { verb, target };
}

function getToolRecordGroup(event) {
  const runId = event.run_id || activeRunId || "latest";
  let group = toolRecordGroups.get(runId);
  if (group) return group;
  const container = document.createElement("section");
  container.className = "tool-record-group";
  container.dataset.state = "running";
  const details = document.createElement("details");
  details.open = false;
  const summary = document.createElement("summary");
  summary.className = "tool-record-summary";
  const title = document.createElement("span");
  title.className = "tool-record-title";
  title.textContent = "执行过程";
  const meta = document.createElement("span");
  meta.className = "tool-record-meta";
  meta.textContent = "进行中";
  const caret = document.createElement("span");
  caret.className = "tool-record-caret";
  caret.setAttribute("aria-hidden", "true");
  caret.textContent = "⌄";
  summary.append(title, meta, caret);
  const list = document.createElement("div");
  list.className = "tool-record-list";
  details.append(summary, list);
  container.append(details);

  const todoCard = typeof inlineTodoCards !== "undefined" ? inlineTodoCards.get(runId) : null;
  if (todoCard?.root && typeof todoCard.root.after === "function") {
    todoCard.root.after(container);
  } else {
    messages.append(container);
  }
  group = { container, details, list, title, meta, count: 0, active: 0, failed: 0, startedAt: Date.now(), userToggled: false };
  details.addEventListener("toggle", () => {
    if (!group.programmaticToggle) group.userToggled = true;
  });
  toolRecordGroups.set(runId, group);
  return group;
}

function demoteAssistantBubbleToTimeline(runId) {
  if (!currentAssistantBubble) return;
  const rawText = (currentAssistantBubble.dataset?.rawText || currentAssistantBubble.textContent || "").trim();
  const messageEl = typeof currentAssistantBubble.closest === "function"
    ? currentAssistantBubble.closest(".message")
    : currentAssistantBubble.parentElement?.parentElement;
  if (messageEl && typeof messageEl.remove === "function") {
    messageEl.remove();
  }
  currentAssistantBubble = null;
  if (!rawText) return;
  const group = getToolRecordGroup({ run_id: runId });
  const firstLine = rawText.split(/\r?\n/)[0].trim();
  const shortLine = firstLine.length > 90 ? `${firstLine.slice(0, 89)}…` : firstLine;
  const note = document.createElement("div");
  note.className = "timeline-note";
  note.textContent = shortLine;
  if (rawText.length > shortLine.length) {
    note.title = rawText;
  }
  group.list.append(note);
}

function updateToolRecordGroup(group) {
  group.container.dataset.state = group.active ? "running" : group.failed ? "error" : "done";
  const elapsedSec = Math.max(0, Math.round((Date.now() - (group.startedAt || Date.now())) / 1000));
  const timeLabel = elapsedSec >= 60 ? `${Math.floor(elapsedSec / 60)}m ${elapsedSec % 60}s` : `${elapsedSec}s`;
  group.meta.textContent = group.active
    ? `${group.count} 步 · ${timeLabel}`
    : `${group.count} 步 · ${timeLabel}${group.failed ? " · 有失败" : ""}`;
}

function finishToolRecordGroup(runId, status) {
  activeStepToolGroups.delete(runId);
  const group = toolRecordGroups.get(runId);
  if (!group) return;
  group.active = 0;
  group.container.dataset.state = status === "error" ? "error" : "done";
  const elapsedSec = Math.max(0, Math.round((Date.now() - (group.startedAt || Date.now())) / 1000));
  const timeLabel = elapsedSec >= 60 ? `${Math.floor(elapsedSec / 60)}m ${elapsedSec % 60}s` : `${elapsedSec}s`;
  group.meta.textContent = `${group.count} 步 · ${timeLabel} · ${status === "cancelled" ? "已取消" : status === "error" ? "已中断" : group.failed ? "有失败" : "已完成"}`;
  if (!group.userToggled) {
    group.programmaticToggle = true;
    group.details.open = false;
    group.programmaticToggle = false;
  }
}

function addToolActivity(event) {
  const activity = document.createElement("div");
  activity.className = "activity";
  activity.dataset.state = "running";
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  const { verb, target } = formatToolTimelineAction(event.name, event.args, "running");
  const verbEl = document.createElement("span");
  verbEl.className = "activity-verb";
  verbEl.textContent = verb;
  const label = document.createElement("span");
  label.className = "activity-tool";
  label.textContent = target;
  const meta = document.createElement("span");
  meta.className = "activity-meta";
  meta.textContent = "执行中 ›";
  summary.append(verbEl, label, meta);
  details.append(summary);
  if (event.args && Object.keys(event.args).length) {
    const args = document.createElement("div");
    args.className = "activity-body";
    args.textContent = `参数\n${JSON.stringify(event.args, null, 2)}`;
    details.append(args);
  }
  activity.append(details);
  const group = getToolRecordGroup(event);
  group.count++;
  group.active++;
  updateToolRecordGroup(group);
  group.list.append(activity);
  toolCards.set(event.call_id, {
    activity, details, verbEl, label, meta,
    name: event.name || "工具",
    runId: event.run_id,
    args: event.args || {},
    recordGroup: group,
  });
  scrollToBottom();
}

// 固定面板只显示最早一项。重复事件或并行工具的后续请求不会收起用户正在看的 diff。
function renderNextApproval() {
  const event = pendingApprovals.values().next().value;
  if (!event) {
    approvalPanel.hidden = true;
    delete approvalPanel.dataset.callId;
    $("#approvalAnnouncement").textContent = "";
    return;
  }
  if (approvalPanel.dataset.callId === event.call_id) return;
  const hadFocus = approvalPanel.contains(document.activeElement);
  approvalPanel.dataset.callId = event.call_id;
  $("#approvalTitle").textContent = `等待审批 · ${event.name}`;
  $("#approvalRisk").textContent = riskLabels[event.risk_level] || "工具调用";
  $("#approvalDescription").textContent = toolDescriptions[event.name] || "请核对这次工具调用的参数。";

  const args = event.args || {};
  const diff = typeof args.diff === "string" ? args.diff : "";
  const groupPaths = Array.isArray(args.files) ? args.files.map((file) => file.path).join("、") : "";
  const entries = Object.entries(args);
  let previewText = "";
  let detailsSummary = diff ? "查看变更差异" : "查看完整参数";
  let detailsBody = diff || JSON.stringify(args, null, 2);
  let autoOpenDetails = Boolean(groupPaths) || event.risk_level === "external_read";

  if (event.name === "install_skill") {
    const scopeLabel = args.source === "user" ? "用户级 (skills/)" : "工作区级 (.axu/skills/)";
    const enableLabel = args.enabled ? "安装后立即启用" : "安装后暂不启用";
    const originLine = args.url
      ? `来源 URL：${args.url}`
      : `SKILL.md 正文（${(args.content || "").length} 字符，纯文本不执行脚本）`;
    previewText = `Skill：${args.skill_id || "-"} · 作用域：${scopeLabel} · ${enableLabel}\n${originLine}`;
    detailsSummary = args.url ? "查看 Skill 来源与完整参数" : "查看 SKILL.md 正文与完整参数";
    detailsBody = args.url
      ? `skill_id: ${args.skill_id || ""}\nsource: ${args.source || "workspace"}\nenabled: ${Boolean(args.enabled)}\nurl: ${args.url}`
      : `skill_id: ${args.skill_id || ""}\nsource: ${args.source || "workspace"}\nenabled: ${Boolean(args.enabled)}\n\n--- SKILL.md 正文 ---\n${args.content || ""}`;
    autoOpenDetails = true;
  } else if (event.name === "configure_mcp_server") {
    const envVars = Array.isArray(args.env_vars) && args.env_vars.length
      ? args.env_vars.map((v) => `\${${v}}`).join("、")
      : "无";
    const targetLine = args.transport === "streamable_http"
      ? `URL：${args.url || "-"}`
      : `命令：${args.command || "-"} ${Array.isArray(args.args) ? args.args.join(" ") : ""} · 目录：${args.cwd || "."}`;
    previewText = `MCP 服务：${args.name || "-"} · transport：${args.transport || "-"} · ${args.enabled ? "立即启用" : "保存为停用"}\n${targetLine}\n引用变量：${envVars} · 沙箱：${args.sandbox || "-"}`;
    detailsSummary = "查看完整 MCP 配置与参数";
    detailsBody = JSON.stringify(args, null, 2);
    autoOpenDetails = true;
  } else if (event.name === "git_stage") {
    const paths = Array.isArray(args.paths) ? args.paths : [];
    const actionLabel = args.action === "unstage" ? "取消暂存" : "暂存";
    previewText = `分支：${args.branch || "(未知)"} · ${actionLabel} ${paths.length} 个路径\n路径：${paths.join("、") || "-"}`;
    detailsSummary = "查看待暂存文件与变更摘要";
    detailsBody = [
      `分支：${args.branch || "-"}`,
      `操作：${actionLabel}`,
      `路径列表：\n${paths.map((p) => `  - ${p}`).join("\n") || "  (无)"}`,
      "",
      "变更摘要：",
      args.diff_summary || "（无文本 diff）",
    ].join("\n");
    autoOpenDetails = true;
  } else if (event.name === "git_commit") {
    const stagedFiles = Array.isArray(args.staged_files) ? args.staged_files : [];
    previewText = `分支：${args.branch || "(未知)"} · 待提交 ${stagedFiles.length} 个文件\nCommit Message：${args.message || "-"}`;
    detailsSummary = diff ? "查看待提交文件列表与 diff 摘要" : "查看待提交文件列表";
    detailsBody = [
      `分支：${args.branch || "-"}`,
      `Commit Message：${args.message || "-"}`,
      "",
      `待提交文件（${stagedFiles.length}）：`,
      stagedFiles.map((f) => `  ${f}`).join("\n") || "  (无)",
      "",
      args.diff_summary ? `Diff 摘要：\n${args.diff_summary}\n` : "",
      diff ? `Diff 详情：\n${diff}` : "",
    ].filter(Boolean).join("\n");
    autoOpenDetails = true;
  } else if (event.name === "git_branch") {
    const actionLabels = { list: "列出本地分支", create: "新建并切换分支", switch: "切换分支" };
    previewText = `当前分支：${args.current_branch || "(未知)"} · 操作：${actionLabels[args.action] || args.action}${args.name ? ` · 目标分支：${args.name}` : ""}`;
    detailsSummary = "查看分支操作参数";
    detailsBody = JSON.stringify(args, null, 2);
    autoOpenDetails = true;
  } else if (["run_command", "install_python_dependency"].includes(event.name) && Array.isArray(args.argv)) {
    const scriptNote = args.project_script
      ? `\n项目脚本：${args.project_script}`
      : (args.repro_script_path ? `\n复现脚本：${args.repro_script_path}` : "");
    previewText = `命令：${JSON.stringify(args.argv)} · 目录：${args.cwd || "."} · 超时：${args.timeout_seconds ?? "?"} 秒${scriptNote}`;
    if (args.script_content) {
      detailsSummary = `查看复现脚本正文（${args.repro_script_path || ".axu-repro"}）`;
      detailsBody = `${args.script_content}\n\n---\n完整审批参数：\n${JSON.stringify(args, null, 2)}`;
      autoOpenDetails = true;
    }
  } else if (event.name === "run_local_acceptance") {
    const startCmd = Array.isArray(args.start_command) && args.start_command.length
      ? ` · 启动：${JSON.stringify(args.start_command)}`
      : "";
    const stepCount = Array.isArray(args.script_steps) ? ` · 步骤：${args.script_steps.length} 步` : "";
    previewText = `类型：${args.case || "auto"} · 阶段：${args.phase || "verify"} · 端口：${args.port ?? 0}${startCmd}${stepCount}`;
    if (startCmd || stepCount) {
      detailsSummary = "查看声明式验收启动命令与步骤摘要";
      autoOpenDetails = true;
    }
  } else if (diff) {
    previewText = `${groupPaths || args.path || "文件"} · ${args.summary || "内容将发生变化"}`;
  } else {
    previewText = entries.slice(0, 3).map(([key, value]) => {
      const preview = typeof value === "string" ? value : JSON.stringify(value);
      return `${key}=${preview.length > 72 ? preview.slice(0, 72) + "…" : preview}`;
    }).join(" · ");
  }

  $("#approvalPreview").textContent = previewText;
  $("#approvalDetails").open = autoOpenDetails;
  $("#approvalSummary").textContent = detailsSummary;
  $("#approvalArgs").textContent = detailsBody;
  $("#approvalArgs").classList.toggle("approval-diff", Boolean(diff));
  const sessionButton = $("#approvalSessionButton");
  if (sessionButton) {
    sessionButton.hidden = !event.allow_session;
    sessionButton.textContent = event.name === "fetch_web_page" ? "本会话允许同域名" : "本会话允许同类";
  }
  const editToggle = $("#approvalEditToggle");
  const editWrap = $("#approvalEditWrap");
  const editInput = $("#approvalEditArgs");
  if (editToggle && editWrap && editInput) {
    editToggle.hidden = !event.editable_args;
    editWrap.hidden = true;
    editToggle.textContent = "修改参数";
    editInput.value = event.editable_args ? JSON.stringify(args, null, 2) : "";
  }
  approvalPanel.hidden = false;
  $("#approvalAnnouncement").textContent = `等待审批：${event.name}。${groupPaths || args.path || ""}`;
  if (hadFocus) $("#approvalTitle").focus({ preventScroll: true });
}

function dismissApproval(event) {
  if (pendingApprovals.get(event.call_id)?.run_id !== event.run_id) return;
  pendingApprovals.delete(event.call_id);
  renderNextApproval();
}

approvalPanel.addEventListener("click", (click) => {
  const button = click.target.closest("button");
  const event = pendingApprovals.get(approvalPanel.dataset.callId);
  // 双击的第二下仍属于刚做完的决定，不能顺手批准接替它的新调用。
  if (!button || !event || click.detail > 1 || activeRunId !== event.run_id) return;
  if (button.value === "toggle-edit") {
    const editWrap = $("#approvalEditWrap");
    if (editWrap) {
      editWrap.hidden = !editWrap.hidden;
      button.textContent = editWrap.hidden ? "修改参数" : "收起修改";
      if (!editWrap.hidden) $("#approvalEditArgs")?.focus();
    }
    return;
  }
  if (socket?.readyState !== WebSocket.OPEN) {
    closePendingApprovals();
    addNotice("连接已关闭，本次审批无法提交。", true);
    return;
  }
  const approved = button.value === "allow" || button.value === "session";
  let scope = button.value === "session" ? "session" : "once";
  let modifiedArgs;
  const editWrap = $("#approvalEditWrap");
  const editInput = $("#approvalEditArgs");
  if (approved && event.editable_args && editWrap && !editWrap.hidden && editInput) {
    try {
      const parsed = JSON.parse(editInput.value);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        addNotice("修改后的参数必须是 JSON 对象。", true);
        return;
      }
      modifiedArgs = parsed;
      scope = "once";
    } catch {
      addNotice("修改后的参数不是合法 JSON，请检查后再提交。", true);
      return;
    }
  }
  const payload = {
    type: "approval.respond", run_id: event.run_id, call_id: event.call_id,
    approved, scope, ...(modifiedArgs ? { modified_args: modifiedArgs } : {}),
  };
  const planGuardedTools = new Set([
    "write_file", "edit_file", "edit_files", "append_file",
    "delete_file", "move_file", "copy_file", "run_command",
  ]);
  const needsPlanApproveFirst = Boolean(
    approved
    && event.run_id
    && event.run_id === activeRunId
    && planGuardedTools.has(event.name)
    && currentPlanPermissionPreview
    && !currentPlanPermissionPreview.approved
    && !currentPlanPermissionPreview.delivery_blocked
    && Number(currentPlanPermissionPreview.scope_version || 0) > 0
    && (
      (Array.isArray(currentPlanPermissionPreview.write_paths) && currentPlanPermissionPreview.write_paths.length > 0)
      || (Array.isArray(currentPlanPermissionPreview.required_commands) && currentPlanPermissionPreview.required_commands.length > 0)
    )
  );
  try {
    if (needsPlanApproveFirst) {
      // 存在未批准的开发计划时，先发送 plan.approve 建立隔离工作副本与计划授权，
      // 收到服务端 plan.updated(approved=true) 后再自动发出本次工具 approval.respond，避免直接改写原目录。
      const targetScope = Number(currentPlanPermissionPreview.scope_version);
      pendingApprovalAfterPlanApprove = {
        runId: event.run_id,
        scopeVersion: targetScope,
        payload,
        event,
        modifiedArgs,
        scope,
      };
      socket.send(JSON.stringify({
        type: "plan.approve",
        run_id: event.run_id,
        scope_version: targetScope,
      }));
      addNotice(`正在批准计划范围 v${targetScope} 并创建隔离工作副本，完成后将自动继续执行 ${event.name}。`);
      dismissApproval(event);
      return;
    }
    socket.send(JSON.stringify(payload));
    if (approved && modifiedArgs) {
      addNotice(`已按修改后的参数批准 ${event.name}。`);
    } else if (approved && scope === "session") {
      if (event.name === "fetch_web_page") {
        let origin = "该域名";
        try {
          origin = new URL(String(event.args?.url || "")).origin;
        } catch (_err) {
          origin = "该域名";
        }
        addNotice(`已在本会话允许同域名抓取 ${origin}（切换工作区或断线后失效）。`);
      } else {
        addNotice(`已在本会话允许同类工具 ${event.name}（切换工作区或断线后失效）。`);
      }
    }
  } catch {
    pendingApprovalAfterPlanApprove = null;
    addNotice("审批决定未能送达，请检查连接状态。", true);
  }
  dismissApproval(event);
});

function closePendingApprovals() {
  pendingApprovals.clear();
  pendingApprovalAfterPlanApprove = null;
  renderNextApproval();
}

function startRepair(source) {
  if (activeRunId || !threadId) return;
  const instruction = "修复刚才失败的开发检查，严格使用受控修复流程。每轮严格串行：相关文件有多处修改时只调用一次 edit_files，一处修改可调用 edit_file；等待整组差异审批和写入完成，再只调用来源中的原检查命令一次。最多三轮；不得修改原检查命令或降低测试期望。";
  addMessage("user", "你", instruction);
  beginRecentTask(instruction);
  setBusy(true);
  void connect().then((ws) => {
    ws.send(JSON.stringify({
      type: "run.start", instruction, task_name: "修复失败检查", thread_id: threadId,
      execution_mode: executionModeSelect?.value || "standard",
      workspace: currentWorkingDirectory || undefined,
      repair_source_run_id: source.runId, repair_source_call_id: source.callId,
    }));
  }).catch((error) => {
    setBusy(false);
    finishCurrentTask("error", "无法启动修复任务。");
    addNotice(error.message, true);
  });
}

const seenEventSequenceByRun = new Map();

function jumpToToolCard(callId) {
  const card = toolCards.get(callId);
  if (!card) return;
  if (card.recordGroup?.details) card.recordGroup.details.open = true;
  if (card.details) card.details.open = true;
  card.activity?.scrollIntoView({ behavior: "smooth", block: "center" });
}

function triggerFileRollback(fileItem) {
  const backupId = Array.isArray(fileItem?.backupIds) ? fileItem.backupIds[0] : "";
  if (!backupId) return;
  input.value = `请使用 restore_file_backup(backup_id="${backupId}", path="${fileItem.path}") 回滚该文件的本次修改。`;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.focus();
  addNotice(`已在输入框预填 ${fileItem.path} 的回滚指令（备份 ${backupId}），确认后发送并审批即可恢复。`);
}

function isReproScriptPath(filePath) {
  const normalized = String(filePath || "").replace(/\\/g, "/").replace(/^\.\//, "");
  return normalized.startsWith(".axu-repro/") || normalized.includes("/.axu-repro/");
}

const NON_VERIFICATION_CMD_CATEGORIES = new Set([
  "python_env_local",
  "python_env_setup",
  "python_dependency",
  "node_dependency",
  "repro_script",
]);

function isProjectCheckCommand(argv, cmdResult, eventType) {
  const category = String(cmdResult?.category || "");
  if (NON_VERIFICATION_CMD_CATEGORIES.has(category)) return false;
  const parts = Array.isArray(argv) ? argv.map((x) => String(x).replace(/\\/g, "/")) : [];
  if (parts.some((p) => p.replace(/^\.\//, "").startsWith(".axu-repro/") || p.includes("/.axu-repro/"))) {
    return false;
  }
  const head = (parts[0] || "").split("/").pop().toLowerCase();
  if ((head === "npm" || head === "pnpm") && ["ci", "install"].includes(parts[1])) return false;
  if (head === "uv" && (["venv", "sync"].includes(parts[1]) || (parts[1] === "pip" && parts[2] === "install"))) return false;
  if (head.startsWith("python") && (
    parts.slice(1, 4).includes("venv")
    || parts.slice(1, 4).join(" ") === "-m pip install"
    || parts.slice(1, 5).join(" ") === "-I -m pip install"
  )) {
    return false;
  }
  // 被白名单校验直接拒绝、未真正启动子进程的 tool.error 不污染右侧「工程验收」
  if (eventType === "tool.error" && !category && cmdResult?.exit_code == null) return false;
  return true;
}

function renderEngineeringVerify() {
  if (!engineeringCheckBadge || !engineeringFileList || !engineeringEmpty) return;
  const check = engineeringState.lastCheck;
  if (check) {
    const statusMap = { succeeded: "通过", failed: "失败", timed_out: "超时" };
    const statusText = statusMap[check.status] || check.status || "已执行";
    const durationText = check.durationMs != null ? ` · ${check.durationMs} ms` : "";
    engineeringCheckBadge.dataset.state = check.status || "idle";
    engineeringCheckBadge.textContent = `${statusText}${durationText}`;
    if (engineeringCheckRow && engineeringCheckCmd && engineeringCheckMeta) {
      engineeringCheckRow.hidden = false;
      engineeringCheckCmd.textContent = (check.argv || []).join(" ") || "run_command";
      const exitText = check.exitCode != null ? `退出码 ${check.exitCode}` : "";
      const catText = check.category ? `${check.category}` : "";
      engineeringCheckMeta.textContent = [catText, exitText, check.durationMs != null ? `${check.durationMs} ms` : ""].filter(Boolean).join(" · ") || statusText;
    }
    if (engineeringJumpCheckBtn) {
      engineeringJumpCheckBtn.onclick = () => jumpToToolCard(check.callId);
      engineeringJumpCheckBtn.hidden = !toolCards.has(check.callId);
    }
  } else {
    engineeringCheckBadge.dataset.state = "idle";
    engineeringCheckBadge.textContent = "未检查";
    if (engineeringCheckRow) engineeringCheckRow.hidden = true;
  }

  engineeringFileList.replaceChildren();
  const files = Array.from(engineeringState.files.values());
  engineeringEmpty.hidden = Boolean(check || files.length);
  for (const item of files) {
    const li = document.createElement("li");
    li.className = "engineering-file-item";
    const pathSpan = document.createElement("span");
    pathSpan.className = "engineering-file-path";
    pathSpan.textContent = item.path;
    pathSpan.title = item.path;
    const actions = document.createElement("div");
    actions.className = "engineering-row-actions";
    const viewBtn = document.createElement("button");
    viewBtn.type = "button";
    viewBtn.className = "engineering-btn";
    viewBtn.textContent = "查看";
    viewBtn.addEventListener("click", () => jumpToToolCard(item.callId));
    actions.append(viewBtn);
    if (Array.isArray(item.backupIds) && item.backupIds.length) {
      const rollbackBtn = document.createElement("button");
      rollbackBtn.type = "button";
      rollbackBtn.className = "engineering-btn rollback";
      rollbackBtn.textContent = "回滚";
      rollbackBtn.title = `使用备份 ${item.backupIds[0]} 回滚`;
      rollbackBtn.addEventListener("click", () => triggerFileRollback(item));
      actions.append(rollbackBtn);
    }
    li.append(pathSpan, actions);
    engineeringFileList.append(li);
  }
}

function renderExperienceSuggestionCard(event) {
  if (!event || !event.suggestion || !messages) return;
  const card = document.createElement("section");
  card.className = "experience-card";
  const heading = document.createElement("div");
  heading.className = "experience-card-title";
  heading.textContent = "任务经验沉淀建议（需确认后保存）";
  const body = document.createElement("p");
  body.className = "experience-card-text";
  body.textContent = event.suggestion;
  const actions = document.createElement("div");
  actions.className = "experience-card-actions";
  const dismissBtn = document.createElement("button");
  dismissBtn.type = "button";
  dismissBtn.className = "history-action";
  dismissBtn.textContent = "忽略";
  dismissBtn.addEventListener("click", () => card.remove());
  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "history-action";
  saveBtn.textContent = "确认保存到记忆";
  saveBtn.addEventListener("click", async () => {
    saveBtn.disabled = true;
    try {
      const resp = await serviceFetch("/memories", {
        method: "POST",
        body: { content: event.suggestion, kind: "experience", scope: "workspace" },
      });
      if (!resp.ok) throw await apiError(resp, "保存经验失败");
      addNotice("已将任务经验保存到当前工作区长期记忆。", "success");
      card.remove();
    } catch (error) {
      saveBtn.disabled = false;
      addNotice(error.message, true);
    }
  });
  actions.append(dismissBtn, saveBtn);
  card.append(heading, body, actions);
  messages.append(card);
  scrollToBottom();
}

function showEvent(event) {
  if (event && event.run_id && typeof event.sequence === "number") {
    const prevSeq = seenEventSequenceByRun.get(event.run_id) ?? 0;
    if (event.sequence <= prevSeq) return;
    seenEventSequenceByRun.set(event.run_id, event.sequence);
  }
  if (event.type === "run.start") {
    activeRunId = event.run_id;
    if (event.thread_id && typeof runningThreadIds !== "undefined") runningThreadIds.add(event.thread_id);
    if (typeof lastCompletedRunId !== "undefined") lastCompletedRunId = null;
    if (typeof updateRegenerateButton === "function") updateRegenerateButton();
    currentPlanTodos = [];
    currentPlanVersion = 0;
    // 授权只在本轮有效。恢复旧计划时，审批按钮必须由新运行的权限快照生成。
    if (typeof renderPlanPermissionPreview === "function") {
      renderPlanPermissionPreview(event.permission_preview);
    }
    if (pendingAutoApproveScopeVersion !== null && event.permission_preview?.scope_version === pendingAutoApproveScopeVersion) {
      const scopeToApprove = pendingAutoApproveScopeVersion;
      pendingAutoApproveScopeVersion = null;
      sendPlanApprove(scopeToApprove);
    }
    threadId = event.thread_id || threadId;
    if (engineeringState.runId !== event.run_id) {
      engineeringState.runId = event.run_id;
      engineeringState.files.clear();
      engineeringState.lastCheck = null;
      engineeringState.previewCache.clear();
      renderEngineeringVerify();
    }
    if (currentTask) {
      currentTask.state = "running";
      renderRecentTasks();
    }
    setTaskState("running", "Agent 正在处理任务，执行过程会显示在对话中。");
    if (typeof updateLiveThinking === "function") updateLiveThinking("正在思考…");
  } else if (event.type === "model.fallback") {
    addNotice(`主模型暂时不可用（${event.reason || "异常"}），已自动降级至备用模型 ${event.to_model || ""}。`, "warning");
  } else if (event.type === "experience.suggestion") {
    if (typeof renderExperienceSuggestionCard === "function") renderExperienceSuggestionCard(event);
  } else if (event.type === "model.text") {
    const chunk = event.text || "";
    if (!currentAssistantBubble && !chunk.trim()) return;
    if (!currentAssistantBubble) {
      activeStepToolGroups.delete(event.run_id || activeRunId || "latest");
      currentAssistantBubble = addMessage("assistant", "Agent", "");
    }
    const assistantText = (currentAssistantBubble.dataset.rawText || "") + chunk;
    currentAssistantBubble.dataset.rawText = assistantText;
    setMessageContent(currentAssistantBubble, assistantText, true);
    if (typeof updateLiveThinking === "function") updateLiveThinking("正在输出…");
    scrollToBottom();
  } else if (event.type === "plan.updated") {
    renderExecutionTodos(event.todos, event.plan_version, event.run_id);
    renderPlanPermissionPreview(event.permission_preview, event.run_id);
    if (
      pendingApprovalAfterPlanApprove
      && event.permission_preview?.approved
      && event.run_id === pendingApprovalAfterPlanApprove.runId
      && Number(event.permission_preview.scope_version || 0) === pendingApprovalAfterPlanApprove.scopeVersion
    ) {
      const queued = pendingApprovalAfterPlanApprove;
      pendingApprovalAfterPlanApprove = null;
      if (socket && socket.readyState === WebSocket.OPEN) {
        try {
          socket.send(JSON.stringify(queued.payload));
        } catch {
          addNotice("计划已批准，但后续工具审批发送失败，请重试。", true);
        }
      }
    }
    if (event.actor === "user" && event.summary) {
      addNotice(`计划 v${event.plan_version}：${event.summary}`);
    }
  } else if (event.type === "tool.start") {
    demoteAssistantBubbleToTimeline(event.run_id);
    if (event.name === "write_todos") {
      // 工具可能因字段校验失败而不更新状态；先暂存，成功回执后再展示。
      toolCards.set(event.call_id, { executionTodo: true, todos: event.args?.todos });
      if (typeof updateLiveThinking === "function") updateLiveThinking("正在更新执行清单…");
    } else {
      addToolActivity(event);
      const act = formatToolTimelineAction(event.name, event.args, "running");
      if (typeof updateLiveThinking === "function") updateLiveThinking(`${act.verb} ${act.target}…`);
    }
    dismissApproval(event);
  } else if (event.type === "tool.end" || event.type === "tool.error") {
    demoteAssistantBubbleToTimeline(event.run_id);
    let card = toolCards.get(event.call_id);
    if (card?.executionTodo || event.name === "write_todos") {
      toolCards.delete(event.call_id);
      if (event.type === "tool.end" && card?.executionTodo) {
        if (currentPlanVersion === 0) {
          renderExecutionTodos(card.todos);
        }
      } else if (event.type === "tool.error") {
        // 模型参数校验失败时会自动重试，不向对话流输出长段原始错误。
      }
      currentAssistantBubble = null;
      return;
    }
    if (!card) {
      addToolActivity(event);
      card = toolCards.get(event.call_id);
    }
    const finalState = event.type === "tool.error" ? "error" : "done";
    card.activity.dataset.state = finalState;
    if (card.verbEl && card.label) {
      const formatted = formatToolTimelineAction(card.name || event.name, card.args, finalState);
      card.verbEl.textContent = formatted.verb;
      card.label.textContent = formatted.target;
    }
    card.meta.textContent = event.type === "tool.error"
      ? `失败${event.duration_ms == null ? "" : ` · ${event.duration_ms} ms`} ›`
      : `${event.duration_ms ?? 0} ms ›`;
    if (card.recordGroup && !card.recordFinished) {
      card.recordFinished = true;
      card.recordGroup.active = Math.max(0, card.recordGroup.active - 1);
      if (event.type === "tool.error") card.recordGroup.failed++;
      updateToolRecordGroup(card.recordGroup);
    }
    const result = event.result_preview || event.message;
    if (result) {
      const body = document.createElement("div");
      body.className = "activity-body";
      body.textContent = result;
      card.details.append(body);
    }
    dismissApproval(event);
    if (event.type === "tool.end" && ["edit_file", "edit_files", "write_file", "append_file", "save_json", "restore_file_backup"].includes(event.name)) {
      const cached = engineeringState.previewCache.get(event.call_id);
      const backupIds = Array.isArray(event.backup_ids) ? event.backup_ids : [];
      if (event.name === "edit_files") {
        const fileEntries = Array.isArray(cached?.files) ? cached.files : (Array.isArray(card?.args?.edits) ? card.args.edits : []);
        fileEntries.forEach((entry, idx) => {
          const filePath = entry?.path;
          if (!filePath || isReproScriptPath(filePath)) return;
          const itemBackups = backupIds.length === fileEntries.length ? [backupIds[idx]] : backupIds;
          engineeringState.files.set(filePath, {
            path: filePath,
            backupIds: itemBackups,
            callId: event.call_id,
            toolName: event.name,
            diff: cached?.diff || "",
          });
        });
      } else {
        const filePath = cached?.path || card?.args?.path;
        if (filePath && !isReproScriptPath(filePath)) {
          engineeringState.files.set(filePath, {
            path: filePath,
            backupIds,
            callId: event.call_id,
            toolName: event.name,
            diff: cached?.diff || "",
          });
        }
      }
      renderEngineeringVerify();
    } else if (event.name === "run_command") {
      const cmdResult = event.command_result || {};
      const argv = Array.isArray(card?.args?.argv) ? card.args.argv : [];
      if (isProjectCheckCommand(argv, cmdResult, event.type)) {
        const status = cmdResult.status || (event.type === "tool.error" ? "failed" : "succeeded");
        engineeringState.lastCheck = {
          callId: event.call_id,
          runId: event.run_id,
          argv,
          status,
          exitCode: cmdResult.exit_code ?? null,
          durationMs: event.duration_ms ?? null,
          category: cmdResult.category || "",
        };
        renderEngineeringVerify();
      }
    }
    if (event.repair_status) {
      addNotice(event.repair_message || "受控修复已结束。", event.repair_status === "succeeded" ? "success" : "warning");
    }
    currentAssistantBubble = null;
    if (!card.recordGroup || card.recordGroup.active === 0) {
      if (typeof updateLiveThinking === "function") updateLiveThinking("正在思考下一步…");
    }
  } else if (event.type === "approval.request") {
    if (event.run_id !== activeRunId || cancelButton.disabled || pendingApprovals.has(event.call_id)) return;
    demoteAssistantBubbleToTimeline(event.run_id);
    if (event.args && (event.args.diff || event.args.files || event.args.path)) {
      engineeringState.previewCache.set(event.call_id, {
        diff: event.args.diff || "",
        files: event.args.files || null,
        path: event.args.path || "",
      });
    }
    pendingApprovals.set(event.call_id, event);
    renderNextApproval();
    if ((typeof document !== "undefined" && document.hidden) || reattachedRunIds.has(event.run_id)) {
      void sendDesktopNotification("阿序需要审批", `工具 ${event.name} 等待你的确认。`);
    }
  } else if (event.type === "approval.expired") {
    if (pendingApprovals.get(event.call_id)?.run_id === event.run_id) {
      addNotice("本次审批已超时，工具未执行。", "warning");
    }
    dismissApproval(event);
  } else if (event.type === "run.end") {
    if (typeof clearLiveThinking === "function") clearLiveThinking();
    finishToolRecordGroup(event.run_id, "done");
    if (currentAssistantBubble) {
      setMessageContent(currentAssistantBubble, event.output || currentAssistantBubble.dataset.rawText || "（没有文本输出）", true);
    } else if (event.output) {
      addMessage("assistant", "Agent", event.output);
    }
    const todoCard = typeof inlineTodoCards !== "undefined" && typeof getActiveTodoKey === "function"
      ? inlineTodoCards.get(getActiveTodoKey(event.run_id))
      : null;
    if (todoCard) {
      todoCard.userToggled = false;
      if (typeof setInlineTodoOpen === "function") setInlineTodoOpen(todoCard, false);
    }
    const repairDone = event.repair_status === "succeeded";
    const repairStopped = Boolean(event.repair_status) && !repairDone;
    const reportCheck = event.report_verification;
    const reportFailed = reportCheck?.status === "failed";
    const baseOutcome = reportCheck?.message || event.repair_message
      || `本轮结束 · ${event.duration_ms ?? 0} ms · ${event.messages ?? 0} 条消息`;
    const outcomeText = reportCheck?.path ? `${baseOutcome} · ${reportCheck.path}` : baseOutcome;
    const notice = addNotice(outcomeText, reportFailed ? "error" : repairStopped ? "warning" : "success");
    if (reportCheck?.path && typeof appendReportLocation === "function") {
      appendReportLocation(notice, reportCheck.path);
    }
    if (reportCheck?.status === "passed") void loadArtifacts();
    closePendingApprovals();
    activeRunId = null;
    if (typeof renderPlanPermissionPreview === "function") {
      // 规划轮次正常结束时，保留尚未授权的权限预览。
      const keepPending = typeof currentPlanPermissionPreview !== "undefined"
        && currentPlanPermissionPreview
        && !currentPlanPermissionPreview.approved
        && !currentPlanPermissionPreview.revoked
        && !currentPlanPermissionPreview.delivery_blocked
        && currentPlanPermissionPreview.scope_version > 0
        ? currentPlanPermissionPreview
        : null;
      renderPlanPermissionPreview(keepPending, event.run_id);
    }
    if (typeof inlineTodoCards !== "undefined" && typeof getActiveTodoKey === "function"
      && inlineTodoCards.has(getActiveTodoKey(event.run_id))
      && typeof currentPlanTodos !== "undefined" && currentPlanTodos.length) {
      renderExecutionTodos(currentPlanTodos, currentPlanVersion, event.run_id);
      const doneCard = inlineTodoCards.get(getActiveTodoKey(event.run_id));
      if (doneCard && typeof setInlineTodoOpen === "function") setInlineTodoOpen(doneCard, false);
    }
    void loadChecksForChat(event.run_id);
    setBusy(false);
    // run.end 仅表示模型结束本轮，任务是否达成要以答复和工具结果为准。
    finishCurrentTask(reportFailed || repairStopped ? "error" : "done",
      reportCheck?.message || event.repair_message || (repairDone ? "检查通过，修复完成。" : "本轮运行已结束，请查看答复和工具执行结果。"));
    currentAssistantBubble = null;
    if (typeof threadId !== "undefined" && threadId && typeof runningThreadIds !== "undefined") runningThreadIds.delete(threadId);
    if (typeof lastCompletedRunId !== "undefined") lastCompletedRunId = event.run_id;
    if (typeof updateRegenerateButton === "function") updateRegenerateButton();
    if (typeof refreshUsagePanel === "function") void refreshUsagePanel(event.run_id, threadId);
    void loadSidebarThreads();
    if ((typeof document !== "undefined" && document.hidden) || reattachedRunIds.has(event.run_id)) {
      void sendDesktopNotification(
        reportFailed || repairStopped ? "阿序任务未通过" : "阿序任务已完成",
        reportCheck?.message || event.repair_message || "后台任务已结束，请打开阿序查看结果。",
      );
    }
    reattachedRunIds.delete(event.run_id);
    input.focus();
  } else if (event.type === "run.paused") {
    if (typeof clearLiveThinking === "function") clearLiveThinking();
    if (typeof toolRecordGroups !== "undefined" && toolRecordGroups.has(event.run_id)) demoteAssistantBubbleToTimeline(event.run_id);
    finishToolRecordGroup(event.run_id, "cancelled");
    addNotice(event.reason || "已在安全边界暂停；已完成的操作已保留。", "warning");
    closePendingApprovals();
    activeRunId = null;
    pendingAutoApproveScopeVersion = null;
    renderPlanPermissionPreview(null, event.run_id);
    if (Array.isArray(event.todos) && event.todos.length && typeof renderExecutionTodos === "function") {
      renderExecutionTodos(event.todos, event.plan_version || 0, event.run_id);
    }
    setBusy(false);
    finishCurrentTask("paused", "任务已在安全边界暂停，可接管查看结果、补充信息或继续。");
    currentAssistantBubble = null;
    if (typeof threadId !== "undefined" && threadId && typeof runningThreadIds !== "undefined") runningThreadIds.delete(threadId);
    if (typeof lastCompletedRunId !== "undefined") lastCompletedRunId = event.run_id;
    if (typeof updateRegenerateButton === "function") updateRegenerateButton();
    if (typeof refreshUsagePanel === "function") void refreshUsagePanel(event.run_id, threadId);
    void loadSidebarThreads();
    void loadTakeoverCard(event.run_id);
    if ((typeof document !== "undefined" && document.hidden) || reattachedRunIds.has(event.run_id)) {
      void sendDesktopNotification("阿序任务已暂停", event.reason || "任务已在安全边界暂停，请打开阿序处理。");
    }
    input.focus();
  } else if (event.type === "run.cancelled") {
    if (typeof clearLiveThinking === "function") clearLiveThinking();
    if (typeof toolRecordGroups !== "undefined" && toolRecordGroups.has(event.run_id)) demoteAssistantBubbleToTimeline(event.run_id);
    finishToolRecordGroup(event.run_id, "cancelled");
    addNotice(event.reason || "本轮已取消；已执行操作不会回滚。");
    closePendingApprovals();
    activeRunId = null;
    pendingAutoApproveScopeVersion = null;
    if (typeof renderPlanPermissionPreview === "function") {
      renderPlanPermissionPreview(null, event.run_id);
    }
    if (typeof inlineTodoCards !== "undefined" && typeof getActiveTodoKey === "function"
      && inlineTodoCards.has(getActiveTodoKey(event.run_id))
      && typeof currentPlanTodos !== "undefined" && currentPlanTodos.length) {
      renderExecutionTodos(currentPlanTodos, currentPlanVersion, event.run_id);
      const cancelCard = inlineTodoCards.get(getActiveTodoKey(event.run_id));
      if (cancelCard && typeof setInlineTodoOpen === "function") setInlineTodoOpen(cancelCard, false);
    }
    setBusy(false);
    finishCurrentTask("cancelled", "任务已取消；请先核对已执行操作，再决定后续指令。");
    currentAssistantBubble = null;
    if (typeof threadId !== "undefined" && threadId && typeof runningThreadIds !== "undefined") runningThreadIds.delete(threadId);
    if (typeof lastCompletedRunId !== "undefined") lastCompletedRunId = event.run_id;
    if (typeof updateRegenerateButton === "function") updateRegenerateButton();
    if (typeof refreshUsagePanel === "function") void refreshUsagePanel(event.run_id, threadId);
    void loadSidebarThreads();
    input.focus();
  } else if (event.type === "run.error") {
    // recoverable 错误只说明某条命令无效（例如重复应答），不代表 run 已结束。
    const message = event.message || "发生未知错误";
    addNotice(
      event.recoverable ? `可恢复问题 · ${message}` : `任务未完成 · ${message}`,
      event.recoverable ? "warning" : "error",
    );
    if (!event.recoverable && (!event.run_id || event.run_id === activeRunId)) {
      if (typeof clearLiveThinking === "function") clearLiveThinking();
      const targetRunId = event.run_id || activeRunId;
      if (typeof toolRecordGroups !== "undefined" && toolRecordGroups.has(targetRunId)) demoteAssistantBubbleToTimeline(targetRunId);
      finishToolRecordGroup(targetRunId, "error");
      closePendingApprovals();
      activeRunId = null;
      if (typeof renderPlanPermissionPreview === "function") {
        renderPlanPermissionPreview(null, event.run_id);
      }
      if (typeof inlineTodoCards !== "undefined" && typeof getActiveTodoKey === "function"
        && inlineTodoCards.has(getActiveTodoKey(event.run_id))
        && typeof currentPlanTodos !== "undefined" && currentPlanTodos.length) {
        renderExecutionTodos(currentPlanTodos, currentPlanVersion, event.run_id);
        const errCard = inlineTodoCards.get(getActiveTodoKey(event.run_id));
        if (errCard && typeof setInlineTodoOpen === "function") setInlineTodoOpen(errCard, false);
      }
      setBusy(false);
      finishCurrentTask("error", "任务未能完成，请查看对话中的错误信息。");
      currentAssistantBubble = null;
      void loadSidebarThreads();
      input.focus();
    }
  } else if (event.type === "run.progress") {
    addNotice(event.note || "正在处理");
  }
}

const reattachedRunIds = new Set();

async function sendDesktopNotification(title, body) {
  const tauriInvoke = window.__TAURI__?.core?.invoke || window.parent?.__TAURI__?.core?.invoke;
  if (typeof tauriInvoke !== "function") return;
  try {
    await tauriInvoke("send_system_notification", { title: String(title || ""), body: String(body || "") });
  } catch {
    // 通知失败不影响主流程。
  }
}

async function restoreActiveBackgroundRuns(targetSocket) {
  try {
    const response = await serviceFetch(historyPath("/runs/active", "current"));
    if (!response.ok) return;
    const data = await response.json();
    const runs = Array.isArray(data?.runs) ? data.runs : [];
    const target = runs.find((r) => r.detached || r.plan_authorized);
    if (!target || !target.run_id) return;
    const afterSeq = seenEventSequenceByRun.get(target.run_id) ?? 0;
    const evResp = await serviceFetch(
      historyPath(`/runs/${encodeURIComponent(target.run_id)}/events?after_sequence=${afterSeq}`, "current"),
    );
    if (evResp.ok) {
      const evData = await evResp.json();
      const events = Array.isArray(evData?.events) ? evData.events : [];
      for (const ev of events) showEvent(ev);
    }
    activeRunId = target.run_id;
    threadId = target.thread_id || threadId;
    reattachedRunIds.add(target.run_id);
    setBusy(true);
    if (targetSocket && targetSocket.readyState === WebSocket.OPEN) {
      targetSocket.send(JSON.stringify({ type: "run.attach", run_id: target.run_id }));
    }
    addNotice(`已自动恢复连接至后台运行任务 · ${target.run_id}`);
  } catch {
    // 恢复查询失败时不打断正常连接流程。
  }
}

function connect() {
  if (socket && socket.readyState === WebSocket.OPEN) return Promise.resolve(socket);
  if (connectPromise) return connectPromise;
  setConnection("connecting", "正在连接");
  const url = new URL("/ws", `${serviceOrigin}/`);
  url.protocol = new URL(serviceOrigin).protocol === "https:" ? "wss:" : "ws:";
  connectionHost.textContent = new URL(serviceOrigin).host;
  // WebView 的 WebSocket API 无法设置 Authorization，改用握手子协议传入凭证。
  const protocols = serviceAccessToken ? ["automation-agent.v1", `bearer.${serviceAccessToken}`] : [];
  const currentSocket = new WebSocket(url, protocols);
  socket = currentSocket;
  let failed = false;
  connectPromise = new Promise((resolve, reject) => {
    let settled = false;
    const settleFailure = (message) => {
      if (settled) return;
      settled = true;
      if (socket === currentSocket) connectPromise = null;
      reject(new Error(message));
    };
    currentSocket.addEventListener("open", () => {
      if (socket !== currentSocket) return;
      settled = true;
      connectPromise = null;
      setConnection("connected", "已连接");
      void loadSidebarThreads();
      void loadArtifacts();
      void loadModelPresets();
      void recoverInterruptedRepairs();
      void restoreActiveBackgroundRuns(currentSocket);
      startSidebarBackgroundSync();
      resolve(currentSocket);
    }, { once: true });
    currentSocket.addEventListener("error", () => {
      if (socket !== currentSocket) return;
      failed = true;
      setConnection("error", "连接失败");
      settleFailure("无法连接 Agent 服务，请确认服务仍在运行。可点击“重试连接”，重试不会重发任务。");
    }, { once: true });
    currentSocket.addEventListener("message", (message) => {
      if (socket !== currentSocket) return;
      try { showEvent(JSON.parse(message.data)); }
      catch { addNotice("服务返回了无法解析的事件。", true); }
    });
    currentSocket.addEventListener("close", () => {
      if (socket !== currentSocket) {
        settleFailure("Agent 服务连接已切换。");
        return;
      }
      connectPromise = null;
      setConnection(failed ? "error" : "idle", failed ? "连接失败" : "连接已关闭");
      if (!settled) settleFailure("Agent 服务连接已关闭。请检查服务状态后重试。");
      if (activeRunId) {
        const disconnectedRunId = activeRunId;
        const keepInBackground = Boolean(
          typeof currentPlanPermissionPreview !== "undefined"
          && currentPlanPermissionPreview
          && currentPlanPermissionPreview.approved
          && !currentPlanPermissionPreview.revoked
        );
        if (keepInBackground) {
          reattachedRunIds.add(disconnectedRunId);
          addNotice("连接中断；已授权开发任务仍在本地后台继续运行，重连后将自动补发事件并恢复进度。");
          return;
        }
        closePendingApprovals();
        activeRunId = null;
        setBusy(false);
        finishCurrentTask("error", "连接中断，任务终态待查询；已执行操作不会回滚。");
        const notice = addNotice("连接中断；服务将请求取消本轮，当前调用可能仍在结束。已执行操作不会回滚，重连不会重发任务。", true);
        const checkStatus = document.createElement("button");
        checkStatus.type = "button";
        checkStatus.className = "history-action";
        checkStatus.textContent = "查询本轮状态";
        checkStatus.addEventListener("click", async () => {
          checkStatus.disabled = true;
          try {
            const response = await serviceFetch(historyPath(`/runs/${encodeURIComponent(disconnectedRunId)}`, "current"));
            if (!response.ok) throw await apiError(response, "查询运行状态失败");
            const run = await response.json();
            const state = runStatusLabels[run.status] || "状态未知";
            const detail = run.status === "running" ? "当前调用仍可能执行；稍后再次查询。"
              : run.error || "请查看历史和工作目录中的实际结果。";
            addNotice(`本轮状态：${state}。${detail} 已执行操作不会回滚。`);
          } catch (error) {
            addNotice(`无法确认本轮状态：${error.message}。请重连后查询，或切回原工作目录查看历史。`, true);
          } finally {
            checkStatus.disabled = false;
          }
        });
        const openHistory = document.createElement("button");
        openHistory.type = "button";
        openHistory.className = "history-action";
        openHistory.textContent = "查看历史会话";
        openHistory.addEventListener("click", () => {
          historyDialog.showModal();
          void loadThreadHistory(true);
          void loadRunHistory(true);
        });
        notice.append(checkStatus, openHistory);
      }
    });
  });
  return connectPromise;
}

retryConnectionButton.addEventListener("click", async () => {
  retryConnectionButton.disabled = true;
  try {
    await connect();
    addNotice("已连接到 Agent 服务。重试没有发送或重发任务。");
  } catch (error) {
    addNotice(error.message, true);
  } finally {
    retryConnectionButton.disabled = false;
  }
});

form.addEventListener("submit", async (submitEvent) => {
  submitEvent.preventDefault();
  const instruction = input.value.trim();
  if (!instruction || sendButton.disabled) return;
  const sendingAttachments = [...pendingAttachments];
  const attachmentPaths = sendingAttachments.map((item) => item.path);

  addMessage("user", "你", instruction);
  lastUserInstruction = instruction;
  lastUserAttachments = attachmentPaths;
  beginRecentTask(instruction);
  input.value = "";
  pendingAttachments = [];
  renderComposerAttachments();
  setBusy(true);
  currentAssistantBubble = null;

  try {
    const ws = await connect();
    ws.send(JSON.stringify({
      type: "run.start",
      instruction,
      task_name: instruction.slice(0, 30),
      thread_id: threadId || undefined,
      workspace: currentWorkingDirectory || undefined,
      execution_mode: executionModeSelect?.value || "standard",
      attachments: attachmentPaths.length ? attachmentPaths : undefined,
    }));
  } catch (error) {
    setBusy(false);
    finishCurrentTask("error", "无法连接到 Agent，任务未提交。请检查服务后重试。");
    addNotice(error.message, true);
    input.value = instruction;
    pendingAttachments = sendingAttachments;
    renderComposerAttachments();
    input.focus();
  }
});

pauseButton.addEventListener("click", () => {
  if (socket && socket.readyState === WebSocket.OPEN && activeRunId) {
    socket.send(JSON.stringify({ type: "pause", run_id: activeRunId }));
    pauseButton.disabled = true;
    pauseButton.title = "正在暂停…";
    pauseButton.setAttribute("aria-label", "正在暂停…");
    finishCurrentTask("pausing", "已请求暂停，正在等待当前调用完成并在安全边界停下。");
  }
});

cancelButton.addEventListener("click", () => {
  if (socket && socket.readyState === WebSocket.OPEN && activeRunId) {
    socket.send(JSON.stringify({ type: "cancel", run_id: activeRunId }));
    cancelButton.disabled = true;
    cancelButton.title = "正在取消…";
    cancelButton.setAttribute("aria-label", "正在取消…");
    closePendingApprovals();
    finishCurrentTask("cancelling", "已请求取消，正在等待当前调用退出；已完成的操作不会回滚。");
  }
});

newChatButton.addEventListener("click", () => {
  if (activeRunId) return;
  recoveryRequest++;
  sidebarThreadList.querySelector(".active")?.classList.remove("active");
  threadId = null;
  activeRunId = null;
  currentTask = null;
  currentAssistantBubble = null;
  toolCards.clear();
  toolRecordGroups.clear();
  activeStepToolGroups.clear();
  clearLiveThinking();
  inlineTodoCards.clear();
  renderExecutionTodos([], 0);
  closePendingApprovals();
  messages.innerHTML = `<div class="welcome" id="welcome"><img class="welcome-mark" src="./assets/automation-agent-logo.png" alt="" aria-hidden="true"><div class="welcome-copy"><h2>你好，我是阿序 <span aria-hidden="true">✦</span></h2></div></div>`;
  messages.classList.add("empty-state");
  setBusy(false);
  setTaskState("idle", "随时待命，开始你的任务吧。");
  input.focus();
});

document.getElementById("welcomePrompts")?.addEventListener("click", (event) => {
  const chip = event.target.closest(".welcome-prompt-chip");
  if (!chip || input.disabled) return;
  const prompt = chip.dataset.prompt || "";
  if (!prompt) return;
  input.value = prompt;
  input.focus();
  input.setSelectionRange(prompt.length, prompt.length);
});

document.querySelectorAll(".nav-item[data-nav-target]").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll(".nav-item").forEach((item) => {
      const active = item === button;
      item.classList.toggle("active", active);
      if (active) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    });
    const targetId = button.dataset.navTarget;
    if (targetId === "chat") {
      document.querySelector("main.chat-app").dataset.railOpen = "false";
      input.focus();
      return;
    }
    if (targetId === "history") {
      historyDialog.showModal();
      void loadThreadHistory(true);
      void loadRunHistory(true);
      return;
    }
    const compactLayout = window.matchMedia("(max-width: 860px)").matches;
    if (compactLayout) document.querySelector("main.chat-app").dataset.railOpen = "true";
    document.getElementById(targetId)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  });
});

closeHistoryButton.addEventListener("click", () => historyDialog.close());
sidebarChooseDirectory.addEventListener("click", () => requestDirectory());
$("#addDirectoryChoice").addEventListener("click", () => {
  directoryDialog.close();
  requestDirectory();
});
$("#closeDirectoryDialog").addEventListener("click", () => directoryDialog.close());
sidebarDirectoryCollapse.addEventListener("click", () => {
  const collapsed = sidebarProject.dataset.collapsed !== "true";
  sidebarProject.dataset.collapsed = String(collapsed);
  sidebarDirectoryCollapse.setAttribute("aria-expanded", String(!collapsed));
  sidebarDirectoryCollapse.setAttribute("aria-label", collapsed ? "展开工作目录会话" : "收起工作目录会话");
  sidebarDirectoryCollapse.title = collapsed ? "展开会话列表" : "收起会话列表";
});
sidebarThreadExpandButton?.addEventListener("click", () => {
  if (sidebarHasMoreThreads) {
    sidebarThreadLimit += SIDEBAR_EXPAND_STEP;
  } else {
    sidebarThreadLimit = SIDEBAR_INITIAL_THREADS;
  }
  void loadSidebarThreads({ reset: false });
});
refreshHistoryButton.addEventListener("click", () => {
  void loadThreadHistory(true);
  void loadRunHistory(true);
});
refreshArtifactsButton.addEventListener("click", () => { void loadArtifacts(); });
historyScope.addEventListener("change", () => {
  restoreHistorySelection();
  historyScopeHint.textContent = historyScope.value === "legacy"
    ? "旧版没有记录目录。打开旧会话并继续发送消息，即可归入当前目录。"
    : "打开历史会话后可发送新消息；未完成任务不会自动续跑。";
  void loadThreadHistory(true);
  void loadRunHistory(true);
});
historyDateStart.addEventListener("change", applyHistorySelection);
historyDateEnd.addEventListener("change", applyHistorySelection);
historyDateClear.addEventListener("click", () => {
  historyDateStart.value = "";
  historyDateEnd.value = "";
  applyHistorySelection();
});
sessionHistoryLoadMoreButton.addEventListener("click", () => {
  if (sessionHistoryHasMore) void loadThreadHistory(false);
});
historyLoadMoreButton.addEventListener("click", () => {
  if (historyHasMore) loadRunHistory(false);
});
clearHistoryButton.addEventListener("click", clearRunHistory);
historyDialog.addEventListener("close", () => {
  document.querySelectorAll(".nav-item").forEach((item) => {
    if (item.dataset.navTarget === "history") {
      item.classList.remove("active");
      item.removeAttribute("aria-current");
    } else if (item.dataset.navTarget === "chat") {
      item.classList.add("active");
      item.setAttribute("aria-current", "page");
    }
  });
});

sidebarSettingsButton.addEventListener("click", () => {
  document.querySelectorAll(".nav-item").forEach((item) => {
    const active = item === sidebarSettingsButton;
    item.classList.toggle("active", active);
    if (active) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
  document.querySelector("main.chat-app").dataset.railOpen = "false";
  settingsDialog.showModal();
});

settingsDialog.addEventListener("close", () => {
  sidebarSettingsButton.classList.remove("active");
  sidebarSettingsButton.removeAttribute("aria-current");
});
closeSettingsDialogButton.addEventListener("click", () => settingsDialog.close());
themeSelect.addEventListener("change", () => {
  applyTheme(themeSelect.value);
  try { localStorage.setItem("axu-theme", themeSelect.value); } catch { /* 本轮仍保留所选主题。 */ }
});

openMemorySettingsButton.addEventListener("click", () => {
  settingsDialog.close();
  resetMemoryForm();
  memoryDialog.showModal();
  void loadMemories();
});
async function loadWorkspaceRules() {
  workspaceRulesStatus.textContent = "加载中…";
  workspaceRulesPath.textContent = currentWorkingDirectory ? `当前工作目录：${currentWorkingDirectory}` : "当前工作目录";
  try {
    const response = await serviceFetch("/workspaces/rules");
    if (!response.ok) throw new Error((await response.json()).detail || "加载工作区规则失败");
    const data = await response.json();
    workspaceBlockedPaths.value = (data.blocked_paths || []).join("\n");
    workspaceReadOnlyPaths.value = (data.read_only_paths || []).join("\n");
    workspaceInstructions.value = data.instructions || "";
    workspaceRulesStatus.textContent = "已加载";
  } catch (err) {
    workspaceRulesStatus.textContent = err instanceof Error ? err.message : "加载工作区规则失败";
  }
}
openWorkspaceRulesButton.addEventListener("click", () => {
  settingsDialog.close();
  workspaceRulesDialog.showModal();
  void loadWorkspaceRules();
});
closeWorkspaceRulesDialogButton.addEventListener("click", () => workspaceRulesDialog.close());
workspaceRulesForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const splitLines = (text) => text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  workspaceRulesStatus.textContent = "保存中…";
  try {
    const response = await serviceFetch("/workspaces/rules", {
      method: "PUT",
      body: {
        blocked_paths: splitLines(workspaceBlockedPaths.value),
        read_only_paths: splitLines(workspaceReadOnlyPaths.value),
        instructions: workspaceInstructions.value.trim(),
      },
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "保存失败");
    workspaceBlockedPaths.value = (data.blocked_paths || []).join("\n");
    workspaceReadOnlyPaths.value = (data.read_only_paths || []).join("\n");
    workspaceInstructions.value = data.instructions || "";
    workspaceRulesStatus.textContent = "已保存";
  } catch (err) {
    workspaceRulesStatus.textContent = err instanceof Error ? err.message : "保存失败";
  }
});

function parseKvLines(text) {
  const result = {};
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) throw new Error(`格式应为 Key=Value：${line}`);
    result[line.slice(0, eq).trim()] = line.slice(eq + 1).trim();
  }
  return result;
}

function renderSkillsList(items) {
  skillsList.innerHTML = "";
  if (!items.length) {
    skillsList.innerHTML = '<div class="memory-empty">当前没有已发现的 Skill。</div>';
    return;
  }
  const sourceLabels = { builtin: "内置", user: "用户", workspace: "工作区" };
  for (const item of items) {
    const card = document.createElement("article");
    card.className = "memory-item";
    const head = document.createElement("div");
    head.className = "memory-item-head";
    const badge = document.createElement("span");
    badge.className = "memory-badge";
    badge.textContent = `${sourceLabels[item.source] || item.source} · ${item.enabled ? "已启用" : "已停用"}`;
    const metaId = document.createElement("span");
    metaId.className = "memory-item-time";
    metaId.textContent = item.id;
    head.append(badge, metaId);

    const body = document.createElement("p");
    body.className = "memory-item-content";
    body.textContent = `${item.name}：${item.description}`;

    const meta = document.createElement("div");
    meta.className = "memory-item-meta";
    meta.textContent = item.valid
      ? `路径：${item.path}${item.triggers && item.triggers.length ? ` · 触发词：${item.triggers.join("、")}` : ""}`
      : `校验失败：${item.error || "无效 SKILL.md"}`;

    const actions = document.createElement("div");
    actions.className = "memory-item-actions";
    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "memory-action";
    toggleBtn.textContent = item.enabled ? "停用" : "启用";
    toggleBtn.disabled = !item.valid && !item.enabled;
    toggleBtn.addEventListener("click", async () => {
      skillsStatus.textContent = "更新中…";
      try {
        const resp = await serviceFetch(`/skills/${encodeURIComponent(item.source)}/${encodeURIComponent(item.id)}`, {
          method: "PUT",
          body: { enabled: !item.enabled },
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || "更新 Skill 失败");
        await loadSkills();
      } catch (err) {
        skillsStatus.textContent = err instanceof Error ? err.message : "更新 Skill 失败";
      }
    });
    actions.append(toggleBtn);

    if (item.source !== "builtin") {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "memory-action danger";
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", async () => {
        skillsStatus.textContent = "删除中…";
        try {
          const resp = await serviceFetch(`/skills/${encodeURIComponent(item.source)}/${encodeURIComponent(item.id)}`, {
            method: "DELETE",
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "删除 Skill 失败");
          await loadSkills();
        } catch (err) {
          skillsStatus.textContent = err instanceof Error ? err.message : "删除 Skill 失败";
        }
      });
      actions.append(delBtn);
    }

    card.append(head, body, meta, actions);
    skillsList.append(card);
  }
}

async function loadSkills() {
  skillsStatus.textContent = "加载中…";
  try {
    const resp = await serviceFetch("/skills");
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "加载 Skills 失败");
    renderSkillsList(Array.isArray(data) ? data : []);
    skillsStatus.textContent = `共 ${Array.isArray(data) ? data.length : 0} 项`;
  } catch (err) {
    skillsStatus.textContent = err instanceof Error ? err.message : "加载 Skills 失败";
  }
}

openSkillsSettingsButton.addEventListener("click", () => {
  settingsDialog.close();
  skillForm.hidden = true;
  skillInstallForm.hidden = true;
  skillsDialog.showModal();
  void loadSkills();
});
closeSkillsDialogButton.addEventListener("click", () => skillsDialog.close());
installSkillButton.addEventListener("click", () => {
  skillForm.hidden = true;
  skillInstallForm.reset();
  skillInstallForm.hidden = false;
  skillInstallIdInput.focus();
});
cancelInstallSkillButton.addEventListener("click", () => { skillInstallForm.hidden = true; });
skillInstallForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  skillsStatus.textContent = "正在安装外部 Skill…";
  try {
    const resp = await serviceFetch("/skills/install", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source: skillInstallSourceInput.value,
        id: skillInstallIdInput.value.trim(),
        url: skillInstallUrlInput.value.trim(),
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || "安装失败");
    skillInstallForm.hidden = true;
    skillsStatus.textContent = `已安装 ${data.id}（默认停用，需手动启用）`;
    await loadSkills();
  } catch (err) {
    skillsStatus.textContent = err instanceof Error ? err.message : "安装失败";
  }
});
newSkillButton.addEventListener("click", () => {
  skillInstallForm.hidden = true;
  skillForm.reset();
  skillForm.hidden = false;
  skillIdInput.focus();
});
cancelSkillFormButton.addEventListener("click", () => { skillForm.hidden = true; });
skillForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  skillsStatus.textContent = "保存中…";
  try {
    const resp = await serviceFetch("/skills", {
      method: "POST",
      body: {
        source: skillSourceInput.value,
        id: skillIdInput.value.trim(),
        content: skillContentInput.value,
        enabled: skillEnabledInput.checked,
      },
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "保存 Skill 失败");
    skillForm.hidden = true;
    await loadSkills();
  } catch (err) {
    skillsStatus.textContent = err instanceof Error ? err.message : "保存 Skill 失败";
  }
});

function syncMcpTransportFields() {
  const isStdio = mcpTransportInput.value === "stdio";
  mcpHttpFields.hidden = isStdio;
  mcpStdioFields.hidden = !isStdio;
}
mcpTransportInput.addEventListener("change", syncMcpTransportFields);

function renderMcpList(items) {
  mcpList.innerHTML = "";
  if (!items.length) {
    mcpList.innerHTML = '<div class="memory-empty">暂无已配置的 MCP 服务。</div>';
    return;
  }
  for (const item of items) {
    const card = document.createElement("article");
    card.className = "memory-item";
    const head = document.createElement("div");
    head.className = "memory-item-head";
    const badge = document.createElement("span");
    badge.className = "memory-badge";
    const origin = item.source === "builtin" ? "内置" : "受控配置";
    badge.textContent = `${origin} · ${item.transport} · ${item.enabled ? "已启用" : "已停用"}`;
    const title = document.createElement("span");
    title.className = "memory-item-time";
    title.textContent = item.name;
    head.append(badge, title);

    const body = document.createElement("p");
    body.className = "memory-item-content";
    body.textContent = item.transport === "streamable_http"
      ? `URL：${item.url}`
      : `命令：${item.command} ${(item.args || []).join(" ")}`.trim();

    const meta = document.createElement("div");
    meta.className = "memory-item-meta";
    const tools = (item.cached_tools || []).map((t) => t.name).join("、");
    const probeText = item.last_probe_status === "ok"
      ? `探测成功（工具：${tools || "无"}）`
      : item.last_probe_status === "error"
        ? `探测失败：${item.last_probe_error || "连接异常"}`
        : "尚未探测工具清单";
    meta.textContent = probeText;

    const actions = document.createElement("div");
    actions.className = "memory-item-actions";
    if (item.source !== "builtin") {
      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "memory-action";
      toggleBtn.textContent = item.enabled ? "停用" : "启用";
      toggleBtn.addEventListener("click", async () => {
        mcpStatus.textContent = "更新中…";
        try {
          const resp = await serviceFetch(`/mcp/servers/${encodeURIComponent(item.name)}`, {
            method: "PUT",
            body: { enabled: !item.enabled },
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "更新 MCP 失败");
          await loadMcpServers();
        } catch (err) {
          mcpStatus.textContent = err instanceof Error ? err.message : "更新 MCP 失败";
        }
      });

      const probeBtn = document.createElement("button");
      probeBtn.type = "button";
      probeBtn.className = "memory-action";
      probeBtn.textContent = "探测工具";
      probeBtn.addEventListener("click", async () => {
        mcpStatus.textContent = `正在探测 ${item.name}…`;
        try {
          const resp = await serviceFetch(`/mcp/servers/${encodeURIComponent(item.name)}/probe`, {
            method: "POST",
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "探测失败");
          await loadMcpServers();
        } catch (err) {
          mcpStatus.textContent = err instanceof Error ? err.message : "探测失败";
        }
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "memory-action danger";
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", async () => {
        mcpStatus.textContent = "删除中…";
        try {
          const resp = await serviceFetch(`/mcp/servers/${encodeURIComponent(item.name)}`, {
            method: "DELETE",
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "删除 MCP 失败");
          await loadMcpServers();
        } catch (err) {
          mcpStatus.textContent = err instanceof Error ? err.message : "删除 MCP 失败";
        }
      });
      actions.append(toggleBtn, probeBtn, delBtn);
    }

    card.append(head, body, meta, actions);
    mcpList.append(card);
  }
}

async function loadMcpServers() {
  mcpStatus.textContent = "加载中…";
  try {
    const resp = await serviceFetch("/mcp/servers");
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "加载 MCP 服务失败");
    renderMcpList(Array.isArray(data) ? data : []);
    mcpStatus.textContent = `共 ${Array.isArray(data) ? data.length : 0} 项`;
  } catch (err) {
    mcpStatus.textContent = err instanceof Error ? err.message : "加载 MCP 服务失败";
  }
}

async function loadMcpSecrets() {
  try {
    const resp = await serviceFetch("/secrets/mcp");
    const data = await resp.json();
    if (!resp.ok) return;
    newMcpSecretButton.disabled = !data.supported;
    const keys = Array.isArray(data.keys) ? data.keys : [];
    mcpSecretsList.replaceChildren();
    if (!data.supported) {
      mcpSecretsList.textContent = "当前系统不支持 macOS Keychain。";
      return;
    }
    if (!keys.length) {
      mcpSecretsList.textContent = "当前尚未在 Keychain 登记 MCP 密钥。";
      return;
    }
    const label = document.createElement("span");
    label.textContent = "已存 Keychain 变量：";
    mcpSecretsList.append(label);
    for (const keyName of keys) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "memory-action danger";
      chip.style.marginLeft = "6px";
      chip.textContent = `${keyName} ×`;
      chip.title = `从 Keychain 删除 ${keyName}`;
      chip.addEventListener("click", async () => {
        await serviceFetch(`/secrets/mcp/${encodeURIComponent(keyName)}`, { method: "DELETE" });
        await loadMcpSecrets();
      });
      mcpSecretsList.append(chip);
    }
  } catch { /* 忽略 Keychain 列表读取异常，不阻塞服务管理。 */ }
}

openMcpSettingsButton.addEventListener("click", () => {
  settingsDialog.close();
  mcpForm.hidden = true;
  mcpSecretForm.hidden = true;
  syncMcpTransportFields();
  mcpDialog.showModal();
  void loadMcpServers();
  void loadMcpSecrets();
});
closeMcpDialogButton.addEventListener("click", () => mcpDialog.close());
newMcpSecretButton.addEventListener("click", () => {
  mcpSecretForm.hidden = !mcpSecretForm.hidden;
  if (!mcpSecretForm.hidden) {
    void loadMcpSecrets();
    mcpSecretNameInput.focus();
  }
});
cancelMcpSecretButton.addEventListener("click", () => { mcpSecretForm.hidden = true; });
mcpSecretForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  mcpStatus.textContent = "正在写入 Keychain…";
  try {
    const resp = await serviceFetch("/secrets/mcp", {
      method: "POST",
      body: { name: mcpSecretNameInput.value.trim(), value: mcpSecretValueInput.value },
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "写入 Keychain 失败");
    mcpSecretValueInput.value = "";
    mcpSecretNameInput.value = "";
    mcpStatus.textContent = `已存入 Keychain：\${${data.name}}`;
    await loadMcpSecrets();
  } catch (err) {
    mcpStatus.textContent = err instanceof Error ? err.message : "写入 Keychain 失败";
  }
});
newMcpButton.addEventListener("click", () => {
  mcpForm.reset();
  syncMcpTransportFields();
  mcpForm.hidden = false;
  mcpNameInput.focus();
});
cancelMcpFormButton.addEventListener("click", () => { mcpForm.hidden = true; });
mcpForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  mcpStatus.textContent = "保存中…";
  try {
    const transport = mcpTransportInput.value;
    const body = {
      name: mcpNameInput.value.trim(),
      transport,
      enabled: mcpEnabledInput.checked,
      url: transport === "streamable_http" ? mcpUrlInput.value.trim() : "",
      headers: transport === "streamable_http" ? parseKvLines(mcpHeadersInput.value) : {},
      command: transport === "stdio" ? mcpCommandInput.value.trim() : "",
      args: transport === "stdio" ? mcpArgsInput.value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean) : [],
      env: transport === "stdio" ? parseKvLines(mcpEnvInput.value) : {},
    };
    const resp = await serviceFetch("/mcp/servers", { method: "POST", body });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "保存 MCP 服务失败");
    mcpForm.hidden = true;
    await loadMcpServers();
  } catch (err) {
    mcpStatus.textContent = err instanceof Error ? err.message : "保存 MCP 服务失败";
  }
});

let desktopSchedulerEnabled = false;
let editingTaskName = null;

function openTaskFormForEdit(item) {
  editingTaskName = item.name;
  taskNameInput.value = item.name;
  taskCronInput.value = item.cron;
  taskInstructionInput.value = item.instruction;
  taskAllowWriteInput.checked = Boolean(item.allow_write);
  taskAllowExternalReadInput.checked = Boolean(item.allow_external_read);
  taskEnabledInput.checked = Boolean(item.enabled);
  taskForm.hidden = false;
  taskCronInput.focus();
}

function renderTasksList(tasks, jobs, missed) {
  tasksList.innerHTML = "";
  const nextByName = new Map((jobs || []).map((j) => [j.id || j.name, j.next_run ?? j.next_run_time]));
  if (!tasks.length) {
    tasksList.innerHTML = '<div class="memory-empty">暂无定时任务。</div>';
  } else {
    const disabledTitle = "请先在「服务设置」开启后台保活与定时调度";
    for (const item of tasks) {
      const card = document.createElement("article");
      card.className = "memory-item";
      const head = document.createElement("div");
      head.className = "memory-item-head";
      const badge = document.createElement("span");
      badge.className = "memory-badge";
      badge.textContent = `${item.cron} · ${item.enabled ? "已启用" : "已停用"}`;
      const nameEl = document.createElement("span");
      nameEl.className = "memory-item-time";
      nameEl.textContent = item.name;
      head.append(badge, nameEl);

      const body = document.createElement("p");
      body.className = "memory-item-content";
      body.textContent = item.instruction;

      const meta = document.createElement("div");
      meta.className = "memory-item-meta";
      const nextRun = nextByName.get(item.name);
      meta.textContent = nextRun ? `下次运行：${nextRun}` : "调度器未激活或未安排下次运行";

      const actions = document.createElement("div");
      actions.className = "memory-item-actions";

      const runBtn = document.createElement("button");
      runBtn.type = "button";
      runBtn.className = "memory-action";
      runBtn.textContent = "立即运行";
      runBtn.disabled = !desktopSchedulerEnabled;
      if (!desktopSchedulerEnabled) runBtn.title = disabledTitle;
      runBtn.addEventListener("click", async () => {
        tasksStatus.textContent = `正在触发「${item.name}」…`;
        try {
          const resp = await serviceFetch(`/tasks/${encodeURIComponent(item.name)}/run`, { method: "POST" });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "触发运行失败");
          tasksStatus.textContent = `已触发「${item.name}」手动运行，稍后可在左侧会话或历史记录查看。`;
          setTimeout(() => { void loadSidebarThreads(); }, 1000);
        } catch (err) {
          tasksStatus.textContent = err instanceof Error ? err.message : "触发运行失败";
        }
      });

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "memory-action";
      editBtn.textContent = "编辑";
      editBtn.disabled = !desktopSchedulerEnabled;
      if (!desktopSchedulerEnabled) editBtn.title = disabledTitle;
      editBtn.addEventListener("click", () => openTaskFormForEdit(item));

      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "memory-action";
      toggleBtn.textContent = item.enabled ? "停用" : "启用";
      toggleBtn.disabled = !desktopSchedulerEnabled;
      if (!desktopSchedulerEnabled) toggleBtn.title = disabledTitle;
      toggleBtn.addEventListener("click", async () => {
        tasksStatus.textContent = item.enabled ? "停用中…" : "启用中…";
        try {
          const resp = await serviceFetch(`/tasks/${encodeURIComponent(item.name)}`, {
            method: "PUT",
            body: {
              name: item.name,
              cron: item.cron,
              instruction: item.instruction,
              allow_write: Boolean(item.allow_write),
              allow_external_read: Boolean(item.allow_external_read),
              enabled: !item.enabled,
            },
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "更新任务状态失败");
          await loadTasks();
        } catch (err) {
          tasksStatus.textContent = err instanceof Error ? err.message : "更新任务状态失败";
        }
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "memory-action danger";
      delBtn.textContent = "删除";
      delBtn.disabled = !desktopSchedulerEnabled;
      if (!desktopSchedulerEnabled) delBtn.title = disabledTitle;
      delBtn.addEventListener("click", async () => {
        tasksStatus.textContent = "删除中…";
        try {
          const resp = await serviceFetch(`/tasks/${encodeURIComponent(item.name)}`, { method: "DELETE" });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "删除任务失败");
          if (editingTaskName === item.name) {
            editingTaskName = null;
            taskForm.hidden = true;
          }
          await loadTasks();
        } catch (err) {
          tasksStatus.textContent = err instanceof Error ? err.message : "删除任务失败";
        }
      });

      actions.append(runBtn, editBtn, toggleBtn, delBtn);
      card.append(head, body, meta, actions);
      tasksList.append(card);
    }
  }
  if (missed && missed.length) {
    const missedCard = document.createElement("article");
    missedCard.className = "memory-item";
    missedCard.innerHTML = `<div class="memory-item-head"><span class="memory-badge">错过触发记录（只读不补跑）</span><span class="memory-item-time">${missed.length} 条</span></div>`;
    const body = document.createElement("p");
    body.className = "memory-item-content";
    body.textContent = missed.slice(0, 5).map((m) => `${m.job_id || m.name || "job"} @ ${m.scheduled_run_time || m.missed_at || ""}`).join("\n");
    missedCard.append(body);
    tasksList.append(missedCard);
  }
}

async function loadTasks() {
  tasksStatus.textContent = "加载中…";
  try {
    const [healthResp, tasksResp, jobsResp, missedResp] = await Promise.all([
      serviceFetch("/health"),
      serviceFetch("/tasks"),
      serviceFetch("/jobs"),
      serviceFetch("/jobs/missed"),
    ]);
    const health = await healthResp.json();
    desktopSchedulerEnabled = Boolean(health?.scheduler);
    newTaskButton.disabled = !desktopSchedulerEnabled;
    tasksAuthHint.textContent = desktopSchedulerEnabled
      ? "后台保活与定时调度已授权：关闭窗口将隐藏至托盘继续运行。"
      : "当前未授权后台定时调度；请在「服务设置」开启后台保活与定时调度。";
    const tasks = tasksResp.ok ? await tasksResp.json() : [];
    const jobs = jobsResp.ok ? await jobsResp.json() : [];
    const missed = missedResp.ok ? await missedResp.json() : [];
    renderTasksList(Array.isArray(tasks) ? tasks : [], Array.isArray(jobs) ? jobs : [], Array.isArray(missed) ? missed : []);
    tasksStatus.textContent = `调度器：${desktopSchedulerEnabled ? "运行中" : "未启用"} · 共 ${Array.isArray(tasks) ? tasks.length : 0} 项`;
  } catch (err) {
    tasksStatus.textContent = err instanceof Error ? err.message : "加载定时任务失败";
  }
}

sidebarTasksButton.addEventListener("click", () => {
  editingTaskName = null;
  taskForm.hidden = true;
  tasksDialog.showModal();
  void loadTasks();
});
closeTasksDialogButton.addEventListener("click", () => tasksDialog.close());
newTaskButton.addEventListener("click", () => {
  editingTaskName = null;
  taskForm.reset();
  taskEnabledInput.checked = true;
  taskForm.hidden = false;
  taskNameInput.focus();
});
cancelTaskFormButton.addEventListener("click", () => {
  editingTaskName = null;
  taskForm.hidden = true;
});
taskForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  tasksStatus.textContent = "保存中…";
  try {
    const endpoint = editingTaskName
      ? `/tasks/${encodeURIComponent(editingTaskName)}`
      : "/tasks";
    const method = editingTaskName ? "PUT" : "POST";
    const resp = await serviceFetch(endpoint, {
      method,
      body: {
        name: taskNameInput.value.trim(),
        cron: taskCronInput.value.trim(),
        instruction: taskInstructionInput.value.trim(),
        allow_write: taskAllowWriteInput.checked,
        allow_external_read: taskAllowExternalReadInput.checked,
        enabled: taskEnabledInput.checked,
      },
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "保存任务失败");
    editingTaskName = null;
    taskForm.hidden = true;
    await loadTasks();
  } catch (err) {
    tasksStatus.textContent = err instanceof Error ? err.message : "保存任务失败";
  }
});

async function openArtifactPreview(targetPath) {
  artifactPreviewTitle.textContent = "成果预览";
  artifactPreviewMeta.textContent = `加载中：${targetPath}`;
  artifactPreviewBody.innerHTML = "";
  artifactPreviewDialog.showModal();
  try {
    const resp = await serviceFetch(`/artifacts/preview?path=${encodeURIComponent(targetPath)}`);
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "预览失败");
    artifactPreviewTitle.textContent = data.name || "成果预览";
    artifactPreviewMeta.textContent = `${data.relative_path} · ${data.kind}${data.truncated ? "（已截断）" : ""}`;
    if (data.kind === "image" && data.data_url) {
      const img = document.createElement("img");
      img.src = data.data_url;
      img.alt = data.name || "图片预览";
      img.style.maxWidth = "100%";
      img.style.maxHeight = "70vh";
      img.style.objectFit = "contain";
      artifactPreviewBody.replaceChildren(img);
    } else if (data.kind === "audio" && data.data_url) {
      const audio = document.createElement("audio");
      audio.controls = true;
      audio.src = data.data_url;
      audio.style.width = "100%";
      artifactPreviewBody.replaceChildren(audio);
    } else if (data.kind === "video" && data.data_url) {
      const video = document.createElement("video");
      video.controls = true;
      video.src = data.data_url;
      video.style.maxWidth = "100%";
      video.style.maxHeight = "70vh";
      artifactPreviewBody.replaceChildren(video);
    } else if (data.kind === "markdown" && typeof renderMarkdown === "function") {
      const box = document.createElement("div");
      box.className = "message-markdown";
      box.replaceChildren(renderMarkdown(data.content || ""));
      artifactPreviewBody.replaceChildren(box);
    } else {
      const pre = document.createElement("pre");
      pre.className = "memory-item-content";
      pre.textContent = data.content || "";
      artifactPreviewBody.replaceChildren(pre);
    }
  } catch (err) {
    artifactPreviewMeta.textContent = err instanceof Error ? err.message : "预览失败";
  }
}

closeArtifactPreviewDialogButton.addEventListener("click", () => artifactPreviewDialog.close());

exportChatButton.addEventListener("click", () => {
  const rows = Array.from(messages.querySelectorAll("article.message.user, article.message.assistant"));
  if (!rows.length) {
    historyStatus.textContent = "当前没有可导出的对话内容。";
    return;
  }
  const md = rows.map((row) => {
    const roleTitle = row.classList.contains("user") ? "## 用户" : "## Agent";
    const body = (row.querySelector(".bubble")?.textContent || "").trim();
    return `${roleTitle}\n\n${body}`;
  }).join("\n\n---\n\n");
  const blob = new Blob([`${md}\n`], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `axu-chat-${currentThreadId || "session"}.md`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

async function runLogSearch() {
  logSearchStatus.textContent = "正在检索日志…";
  try {
    const params = new URLSearchParams({ limit: "30" });
    const q = logSearchInput.value.trim();
    const src = logSourceSelect.value;
    if (q) params.set("q", q);
    if (src) params.set("source", src);
    const resp = await serviceFetch(`/logs/search?${params.toString()}`);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.detail || "检索失败");
    const items = Array.isArray(data.items) ? data.items : [];
    logSearchList.innerHTML = "";
    if (!items.length) {
      logSearchStatus.textContent = "未找到匹配的脱敏日志记录。";
      return;
    }
    logSearchStatus.textContent = `共 ${data.total ?? items.length} 条，当前展示 ${items.length} 条`;
    for (const item of items) {
      const card = document.createElement("div");
      card.className = "history-item";
      const meta = document.createElement("div");
      meta.className = "history-item-meta";
      meta.textContent = `[${item.source}] ${item.status} · ${item.timestamp_iso || ""} · run=${item.run_id}`;
      const body = document.createElement("div");
      body.className = "history-item-title";
      body.textContent = item.summary || "";
      card.append(meta, body);
      logSearchList.append(card);
    }
  } catch (err) {
    logSearchStatus.textContent = err instanceof Error ? err.message : "日志检索失败";
  }
}

async function downloadExportedLogs(format) {
  logSearchStatus.textContent = `正在导出 ${format.toUpperCase()}…`;
  try {
    const params = new URLSearchParams({ format, limit: "500" });
    const q = logSearchInput.value.trim();
    const src = logSourceSelect.value;
    if (q) params.set("q", q);
    if (src) params.set("source", src);
    const resp = await serviceFetch(`/logs/export?${params.toString()}`);
    if (!resp.ok) throw new Error("导出失败");
    const text = await resp.text();
    const blob = new Blob([text], { type: format === "csv" ? "text/csv;charset=utf-8" : "application/x-ndjson;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `axu-logs.${format}`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    logSearchStatus.textContent = `已导出 ${format.toUpperCase()} 日志。`;
  } catch (err) {
    logSearchStatus.textContent = err instanceof Error ? err.message : "导出失败";
  }
}

logSearchButton.addEventListener("click", () => { void runLogSearch(); });
logSearchInput.addEventListener("keydown", (event) => {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === "Enter") {
    event.preventDefault();
    void runLogSearch();
  }
});
logExportJsonlButton.addEventListener("click", () => { void downloadExportedLogs("jsonl"); });
logExportCsvButton.addEventListener("click", () => { void downloadExportedLogs("csv"); });

function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || "");
      const comma = result.indexOf(",");
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(new Error(`读取文件失败：${file.name}`));
    reader.readAsDataURL(file);
  });
}

async function uploadWorkspaceFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const uploaded = [];
  for (const file of files) {
    try {
      const contentBase64 = await fileToBase64(file);
      const resp = await serviceFetch("/workspace/upload", {
        method: "POST",
        body: { filename: file.name, content_base64: contentBase64, overwrite: false },
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || `导入失败：${file.name}`);
      uploaded.push(data.relative_path);
    } catch (err) {
      addNotice(err instanceof Error ? err.message : `导入失败：${file.name}`, true);
    }
  }
  if (uploaded.length) {
    addNotice(`已导入到当前工作区：${uploaded.join("、")}`);
    if (!input.value.trim()) {
      input.value = `请查看工作区文件 ${uploaded.join("、")}：`;
    }
    input.focus();
  }
}

workspaceUploadButton.addEventListener("click", () => {
  workspaceUploadInput.value = "";
  workspaceUploadInput.click();
});
workspaceUploadInput.addEventListener("change", () => {
  void uploadWorkspaceFiles(workspaceUploadInput.files);
});
form.addEventListener("dragover", (event) => {
  event.preventDefault();
});
function renderComposerAttachments() {
  if (!composerAttachments) return;
  composerAttachments.replaceChildren();
  if (!pendingAttachments.length) {
    composerAttachments.hidden = true;
    return;
  }
  composerAttachments.hidden = false;
  pendingAttachments.forEach((item, index) => {
    const wrap = document.createElement("div");
    wrap.className = "attachment-thumb";
    wrap.title = item.path;
    const img = document.createElement("img");
    img.src = item.previewUrl;
    img.alt = item.name;
    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "attachment-remove";
    removeBtn.textContent = "×";
    removeBtn.ariaLabel = `移除图片 ${item.name}`;
    removeBtn.addEventListener("click", () => {
      pendingAttachments.splice(index, 1);
      renderComposerAttachments();
    });
    wrap.append(img, removeBtn);
    composerAttachments.append(wrap);
  });
}

async function uploadImageAttachments(fileList) {
  const files = Array.from(fileList || []).filter((f) => f && f.type && f.type.startsWith("image/"));
  if (!files.length) return;
  const maxBytes = 5 * 1024 * 1024;
  for (const file of files) {
    if (pendingAttachments.length >= 4) {
      addNotice("单轮最多附带 4 张图片。", "warning");
      break;
    }
    if (file.size > maxBytes) {
      addNotice(`图片超过 5 MB 上限：${file.name || "粘贴图片"}`, true);
      continue;
    }
    try {
      const contentBase64 = await fileToBase64(file);
      const ext = (file.type.split("/")[1] || "png").replace("jpeg", "jpg");
      const rawName = file.name && file.name.includes(".") ? file.name : `paste-${Date.now()}.${ext}`;
      const safeName = rawName.replace(/[^a-zA-Z0-9._-]/g, "_").replace(/^\.+/, "img_");
      const resp = await serviceFetch("/workspace/upload", {
        method: "POST",
        body: {
          filename: safeName,
          content_base64: contentBase64,
          overwrite: true,
          subdirectory: ".axu/uploads",
        },
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || `上传图片失败：${safeName}`);
      pendingAttachments.push({
        path: data.relative_path,
        name: safeName,
        previewUrl: `data:${file.type};base64,${contentBase64}`,
      });
      renderComposerAttachments();
    } catch (err) {
      addNotice(err instanceof Error ? err.message : "上传图片失败", true);
    }
  }
}

input?.addEventListener("paste", (event) => {
  const items = Array.from(event.clipboardData?.items || []);
  const imageFiles = items
    .filter((item) => item.kind === "file" && item.type.startsWith("image/"))
    .map((item) => item.getAsFile())
    .filter(Boolean);
  if (imageFiles.length) {
    event.preventDefault();
    void uploadImageAttachments(imageFiles);
  }
});

sessionSearchInput?.addEventListener("input", () => {
  clearTimeout(sessionSearchTimer);
  sessionSearchTimer = setTimeout(() => { void loadThreadHistory(true); }, 250);
});
sessionSearchClear?.addEventListener("click", () => {
  if (sessionSearchInput) sessionSearchInput.value = "";
  void loadThreadHistory(true);
});

form.addEventListener("drop", (event) => {
  if (event.dataTransfer?.files?.length) {
    event.preventDefault();
    const allFiles = Array.from(event.dataTransfer.files);
    const images = allFiles.filter((f) => f.type && f.type.startsWith("image/"));
    const others = allFiles.filter((f) => !f.type || !f.type.startsWith("image/"));
    if (images.length) void uploadImageAttachments(images);
    if (others.length) void uploadWorkspaceFiles(others);
  }
});
openHistorySettingsButton.addEventListener("click", () => {
  settingsDialog.close();
  historyDialog.showModal();
  void loadThreadHistory(true);
  void loadRunHistory(true);
});

const openAgentSettingsButton = $("#openAgentSettingsButton");
const agentSettingsDialog = $("#agentSettingsDialog");
const closeAgentSettingsDialog = $("#closeAgentSettingsDialog");
const agentSettingsStatus = $("#agentSettingsStatus");
const agentSettingsForm = $("#agentSettingsForm");
const cfgToolGroups = $("#cfgToolGroups");
const openDataSettingsButton = $("#openDataSettingsButton");
const dataSettingsDialog = $("#dataSettingsDialog");
const closeDataSettingsDialog = $("#closeDataSettingsDialog");
const dataSettingsStatus = $("#dataSettingsStatus");
const dataUsageSummary = $("#dataUsageSummary");
const createBackupButton = $("#createBackupButton");
const cleanupDaysInput = $("#cleanupDaysInput");
const cleanupRunsButton = $("#cleanupRunsButton");
const toolGroupLabels = {
  office: "办公读取", ocr: "OCR 识别", chart: "图表生成", web: "联网检索",
  notify: "通知推送", file_mgmt: "文件管理", mcp: "MCP 与技能",
};

async function loadAgentSettings() {
  if (!agentSettingsStatus || !cfgToolGroups) return;
  agentSettingsStatus.textContent = "正在读取当前配置…";
  try {
    const resp = await serviceFetch("/settings/runtime");
    if (!resp.ok) throw await apiError(resp, "读取配置失败");
    const data = await resp.json();
    $("#cfgMaxModelCalls").value = data.max_model_calls ?? 60;
    $("#cfgMaxRunTokens").value = data.max_run_tokens ?? 0;
    $("#cfgMaxRunCostUsd").value = data.max_run_cost_usd ?? 0;
    $("#cfgMaxRunDuration").value = data.max_run_duration_seconds ?? 0;
    $("#cfgContextBudget").value = data.context_input_budget ?? 18000;
    $("#cfgRecentBudget").value = data.recent_history_budget ?? 8000;
    $("#cfgSummaryChars").value = data.summary_max_chars ?? 1800;
    const embedModelEl = $("#cfgToolEmbedModel");
    const embedUrlEl = $("#cfgToolEmbedBaseUrl");
    const embedKeyEl = $("#cfgToolEmbedApiKey");
    if (embedModelEl) embedModelEl.value = data.tool_embedding_model ?? "";
    if (embedUrlEl) embedUrlEl.value = data.tool_embedding_base_url ?? "";
    if (embedKeyEl) {
      embedKeyEl.value = "";
      embedKeyEl.placeholder = data.tool_embedding_api_key_set
        ? "已保存（留空保留原 Key）"
        : "本地 Ollama 可留空";
    }
    const embedStatusEl = $("#cfgToolEmbedStatus");
    if (embedStatusEl) embedStatusEl.textContent = "";
    const pricingEl = $("#cfgModelPricingJson");
    if (pricingEl) pricingEl.value = data.model_pricing_json ?? "";
    const notifyChEl = $("#cfgNotifyChannel");
    const notifyFmtEl = $("#cfgNotifyWebhookFormat");
    const notifyWhEl = $("#cfgNotifyWebhook");
    const notifyStatusEl = $("#cfgNotifyStatus");
    if (notifyChEl) notifyChEl.value = data.notify_channel || "terminal";
    if (notifyFmtEl) notifyFmtEl.value = data.notify_webhook_format || "feishu";
    if (notifyWhEl) {
      notifyWhEl.value = "";
      notifyWhEl.placeholder = data.notify_webhook_set
        ? "已保存（留空保留原地址）"
        : "https://open.feishu.cn/open-apis/bot/v2/hook/...";
    }
    if (notifyStatusEl) notifyStatusEl.textContent = "";
    const disabled = new Set(data.disabled_tool_groups || []);
    cfgToolGroups.replaceChildren(...(data.available_tool_groups || []).map((group) => {
      const label = document.createElement("label");
      label.style.display = "inline-flex";
      label.style.alignItems = "center";
      label.style.gap = "4px";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = group;
      cb.checked = !disabled.has(group);
      label.append(cb, document.createTextNode(toolGroupLabels[group] || group));
      return label;
    }));
    agentSettingsStatus.textContent = "已加载当前运行时配置。";
  } catch (error) {
    agentSettingsStatus.textContent = error.message;
  }
}

openAgentSettingsButton?.addEventListener("click", () => {
  settingsDialog.close();
  agentSettingsDialog?.showModal();
  void loadAgentSettings();
});
closeAgentSettingsDialog?.addEventListener("click", () => agentSettingsDialog?.close());
agentSettingsForm?.addEventListener("submit", async (event) => {
  event.preventDefault();
  agentSettingsStatus.textContent = "正在保存并热重载…";
  const disabledGroups = Array.from(cfgToolGroups?.querySelectorAll("input[type='checkbox']") || [])
    .filter((cb) => !cb.checked)
    .map((cb) => cb.value);
  try {
    const resp = await serviceFetch("/settings/runtime", {
      method: "PUT",
      body: {
        max_model_calls: Number($("#cfgMaxModelCalls").value),
        max_run_tokens: Number($("#cfgMaxRunTokens").value),
        max_run_cost_usd: Number($("#cfgMaxRunCostUsd").value),
        max_run_duration_seconds: Number($("#cfgMaxRunDuration").value),
        context_input_budget: Number($("#cfgContextBudget").value),
        recent_history_budget: Number($("#cfgRecentBudget").value),
        summary_max_chars: Number($("#cfgSummaryChars").value),
        disabled_tool_groups: disabledGroups,
        tool_embedding_model: $("#cfgToolEmbedModel")?.value ?? "",
        tool_embedding_base_url: $("#cfgToolEmbedBaseUrl")?.value ?? "",
        tool_embedding_api_key: $("#cfgToolEmbedApiKey")?.value ?? "",
        model_pricing_json: $("#cfgModelPricingJson")?.value ?? "",
        notify_channel: $("#cfgNotifyChannel")?.value ?? "terminal",
        notify_webhook_format: $("#cfgNotifyWebhookFormat")?.value ?? "feishu",
        notify_webhook: $("#cfgNotifyWebhook")?.value ?? "",
      },
    });
    if (!resp.ok) throw await apiError(resp, "保存配置失败");
    agentSettingsStatus.textContent = "已保存并立即热生效。";
  } catch (error) {
    agentSettingsStatus.textContent = error.message;
  }
});

$("#btnTestNotify")?.addEventListener("click", async () => {
  const statusEl = $("#cfgNotifyStatus");
  if (!statusEl) return;
  statusEl.textContent = "正在发送测试通知…";
  try {
    const resp = await serviceFetch("/settings/notify/test", {
      method: "POST",
      body: {
        notify_channel: $("#cfgNotifyChannel")?.value ?? "terminal",
        notify_webhook_format: $("#cfgNotifyWebhookFormat")?.value ?? "feishu",
        notify_webhook: $("#cfgNotifyWebhook")?.value ?? "",
      },
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) throw new Error(data.error || data.detail || "测试通知发送失败");
    statusEl.textContent = `发送成功：${data.message || "已投递"}`;
  } catch (error) {
    statusEl.textContent = error.message;
  }
});

$("#btnTestToolEmbed")?.addEventListener("click", async () => {
  const statusEl = $("#cfgToolEmbedStatus");
  if (!statusEl) return;
  statusEl.textContent = "正在探测 Embedding 接口…";
  try {
    const resp = await serviceFetch("/settings/embedding/check", {
      method: "POST",
      body: {
        tool_embedding_model: $("#cfgToolEmbedModel")?.value ?? "",
        tool_embedding_base_url: $("#cfgToolEmbedBaseUrl")?.value ?? "",
        tool_embedding_api_key: $("#cfgToolEmbedApiKey")?.value ?? "",
      },
    });
    const data = await resp.json();
    if (data.ok) {
      statusEl.textContent = `连通成功 · 模型 ${data.model} · 维度 ${data.dim}`;
    } else {
      statusEl.textContent = `失败：${data.error || "未知错误"}`;
    }
  } catch (error) {
    statusEl.textContent = `失败：${error.message}`;
  }
});

async function loadDataUsage() {
  if (!dataUsageSummary || !dataSettingsStatus) return;
  dataSettingsStatus.textContent = "正在统计数据目录占用…";
  try {
    const resp = await serviceFetch("/data/usage");
    if (!resp.ok) throw await apiError(resp, "统计占用失败");
    const data = await resp.json();
    const mb = (Number(data.total_bytes || 0) / (1024 * 1024)).toFixed(2);
    dataUsageSummary.textContent = `目录：${data.data_dir} · 共 ${(data.files || []).length} 个文件 · 总占用 ${mb} MB`;
    dataSettingsStatus.textContent = "";
  } catch (error) {
    dataSettingsStatus.textContent = error.message;
  }
}

openDataSettingsButton?.addEventListener("click", () => {
  settingsDialog.close();
  dataSettingsDialog?.showModal();
  void loadDataUsage();
});
closeDataSettingsDialog?.addEventListener("click", () => dataSettingsDialog?.close());
createBackupButton?.addEventListener("click", async () => {
  createBackupButton.disabled = true;
  dataSettingsStatus.textContent = "正在创建在线备份…";
  try {
    const resp = await serviceFetch("/data/backup", { method: "POST" });
    if (!resp.ok) throw await apiError(resp, "备份失败");
    const data = await resp.json();
    const kb = (Number(data.size_bytes || 0) / 1024).toFixed(1);
    dataSettingsStatus.textContent = `备份成功：${data.archive_path}（${kb} KB）`;
    void loadDataUsage();
  } catch (error) {
    dataSettingsStatus.textContent = error.message;
  } finally {
    createBackupButton.disabled = false;
  }
});
cleanupRunsButton?.addEventListener("click", async () => {
  const days = Number(cleanupDaysInput?.value || 30);
  if (!window.confirm(`确定清理 ${days} 天前已结束的运行记录吗？此操作无法恢复。`)) return;
  cleanupRunsButton.disabled = true;
  try {
    const resp = await serviceFetch("/data/cleanup", { method: "POST", body: { days } });
    if (!resp.ok) throw await apiError(resp, "清理失败");
    const data = await resp.json();
    dataSettingsStatus.textContent = `已清理 ${data.deleted || 0} 条 ${data.days} 天前的运行记录。`;
    void loadDataUsage();
  } catch (error) {
    dataSettingsStatus.textContent = error.message;
  } finally {
    cleanupRunsButton.disabled = false;
  }
});
closeMemoryDialogButton.addEventListener("click", () => memoryDialog.close());
memoryDialog.addEventListener("close", resetMemoryForm);
memoryScope.addEventListener("change", () => {
  resetMemoryForm();
  void loadMemories();
});
memorySearchInput.addEventListener("input", () => {
  void loadMemories();
});
clearMemoriesButton.addEventListener("click", () => {
  void clearMemoriesInScope();
});
newMemoryButton.addEventListener("click", () => {
  resetMemoryForm();
  memoryForm.hidden = false;
  memoryContent.focus();
});
cancelMemoryEditButton.addEventListener("click", resetMemoryForm);
memoryForm.addEventListener("submit", saveMemoryFromForm);

function openShellSettings(type, standaloneMessage) {
  settingsDialog.close();
  if (window.parent !== window) {
    window.parent.postMessage({ type }, window.location.origin);
  } else {
    addNotice(standaloneMessage, true);
  }
}
openModelSettingsButton.addEventListener("click", () => openShellSettings(
  "automation-agent.open-model-settings",
  "模型 Key 配置仅在桌面应用中提供。",
));
openServiceSettingsButton.addEventListener("click", () => openShellSettings(
  "automation-agent.open-settings",
  "本机服务管理仅在桌面应用中提供。",
));
sidebarRetryButton.addEventListener("click", () => retryConnectionButton.click());

function requestDirectory(path) {
  if (sendButton.disabled) return;
  if (window.parent !== window) {
    window.parent.postMessage({ type: "automation-agent.choose-working-directory", path }, window.location.origin);
  } else {
    addNotice("工作目录只能在桌面应用中选择。", true);
  }
}

workingDirectoryButton?.addEventListener("click", () => {
  if (savedDirectories.length > 1) directoryDialog.showModal();
  else requestDirectory();
});

let inputComposing = false;
let lastCompositionEndAt = 0;
input.addEventListener("compositionstart", () => {
  inputComposing = true;
});
input.addEventListener("compositionend", () => {
  inputComposing = false;
  lastCompositionEndAt = Date.now();
});
input.addEventListener("keydown", (event) => {
  // WKWebView 中文输入法按回车上屏英文时，compositionend 可能早于 keydown 触发
  if (event.isComposing || event.keyCode === 229 || inputComposing || Date.now() - lastCompositionEndAt < 50) return;
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    if (!sendButton.disabled) form.requestSubmit();
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && document.querySelector("main.chat-app").dataset.railOpen === "true") {
    document.querySelector("main.chat-app").dataset.railOpen = "false";
    return;
  }
  if (event.key === "Escape" && activeRunId) cancelButton.click();
});

connectionHost.textContent = new URL(serviceOrigin).host;
sidebarConnectionUrl.textContent = serviceOrigin;

if (window.parent !== window) {
  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || event.origin !== window.location.origin) return;
    if (event.data?.type === "automation-agent.directory-removal-result") {
      if (event.data.success) addNotice("已从工作目录列表移除；磁盘文件未删除。");
      else addNotice(`移除工作目录失败：${event.data.error || "未知错误"}`, true);
      return;
    }
    if (event.data?.type === "automation-agent.reveal-file-result") {
      if (!event.data.success) addNotice(`无法定位文件：${event.data.error || "未知错误"}`, true);
      return;
    }
    if (event.data?.type === "automation-agent.working-directory") {
      setWorkingDirectory(event.data.path, event.data.directories);
      return;
    }
    if (event.data?.type === "automation-agent.model-presets-updated") {
      void loadModelPresets();
      return;
    }
    if (event.data?.type !== "automation-agent.reconnect") return;
    const requestId = event.data.request_id;
    let nextOrigin;
    try {
      nextOrigin = normalizeServiceOrigin(event.data.service_url || serviceOrigin);
    } catch (error) {
      window.parent.postMessage({ type: "automation-agent.connection", request_id: requestId, connected: false, error: error.message }, window.location.origin);
      return;
    }
    const nextToken = event.data.access_token || null;
    if (nextToken !== null && (typeof nextToken !== "string" || !/^[0-9a-f]{64}$/.test(nextToken))) {
      window.parent.postMessage({ type: "automation-agent.connection", request_id: requestId, connected: false, error: "本机服务凭证无效。" }, window.location.origin);
      return;
    }
    if (nextOrigin !== serviceOrigin || nextToken !== serviceAccessToken) {
      const previousWasService = serviceOrigin && ["http:", "https:"].includes(new URL(serviceOrigin).protocol);
      if (socket && socket.readyState < WebSocket.CLOSING) {
        const previousSocket = socket;
        socket = null;
        connectPromise = null;
        previousSocket.close();
      }
      if (previousWasService) {
        if (activeRunId) {
          closePendingApprovals();
          activeRunId = null;
          setBusy(false);
        }
        newChatButton.click();
        addNotice("服务地址已切换；已开始一个新会话，不会重发旧任务。");
      }
      serviceOrigin = nextOrigin;
      serviceAccessToken = nextToken;
      if (savedDirectories.length) void checkSavedDirectories(savedDirectories);
      connectionHost.textContent = new URL(serviceOrigin).host;
    }
    connect().then(() => {
      window.parent.postMessage({ type: "automation-agent.connection", request_id: requestId, connected: true }, window.location.origin);
    }).catch((error) => {
      window.parent.postMessage({ type: "automation-agent.connection", request_id: requestId, connected: false, error: error.message }, window.location.origin);
    });
  });
  window.parent.postMessage({ type: "automation-agent.workbench.ready" }, window.location.origin);
  } else {
    connectionHost.textContent = window.location.host;
  }

const syncStateLabels = {
  acceptance_passed: "验收通过（待同步）",
  sync_blocked: "同步受阻",
  delivered: "已交付",
  not_synced: "未同步",
  rolled_back: "已回滚",
  conflict: "同步冲突",
};

async function loadTaskReport(taskId) {
  if (!taskId || !taskReportBody || !taskReportStatus) return "";
  taskReportBody.replaceChildren();
  taskReportStatus.textContent = "正在加载归档报告…";
  if (syncTaskReportButton) syncTaskReportButton.disabled = true;
  try {
    const resp = await serviceFetch(historyPath(`/dev-tasks/${encodeURIComponent(taskId)}/report`, "current"));
    if (!resp.ok) throw await apiError(resp, "读取交付报告失败");
    const data = await resp.json();
    const rep = data.report || {};
    const stateText = syncStateLabels[data.sync_state] || data.sync_state || "未知";
    taskReportStatus.textContent = `状态：${stateText} · 计划 v${data.plan_version ?? 0} · 范围 v${data.scope_version ?? 0}` + (data.sync_block_reason ? ` · 阻塞：${data.sync_block_reason}` : "");
    if (syncTaskReportButton) syncTaskReportButton.disabled = data.sync_state === "delivered";
    // 同步刷新任务下拉框对应选项的状态标签，避免交付或刷新后残留旧状态文案。
    if (taskReportSelect) {
      const targetOpt = Array.from(taskReportSelect.options).find((opt) => opt.value === taskId);
      if (targetOpt) {
        targetOpt.textContent = targetOpt.textContent.replace(/\([^)]*\)\s*$/, `(${stateText})`);
      }
    }

    const accItems = Array.isArray(rep.acceptance_items) ? rep.acceptance_items : [];
    const accSec = document.createElement("div");
    accSec.innerHTML = "<strong>验收项</strong>";
    const accList = document.createElement("ul");
    for (const item of accItems) {
      const li = document.createElement("li");
      const blockSuffix = item.block_reason ? ` · 阻塞：${item.block_reason}` : "";
      li.textContent = `${item.id} [${item.status}] · 预期：${item.expected || "-"} · 实际：${item.actual || "-"} · 版本：${(item.version?.code_digest || "").slice(0, 12) || "-"}${blockSuffix}`;
      accList.append(li);
    }
    if (!accItems.length) {
      const li = document.createElement("li");
      li.textContent = "暂无验收项记录";
      accList.append(li);
    }
    accSec.append(accList);
    taskReportBody.append(accSec);

    const shots = Array.isArray(rep.screenshots) ? rep.screenshots : [];
    const shotSec = document.createElement("div");
    shotSec.innerHTML = "<strong>目标窗口截图证据</strong>";
    if (!shots.length) {
      const p = document.createElement("p");
      p.textContent = "暂无截图记录";
      shotSec.append(p);
    } else {
      const grid = document.createElement("div");
      grid.style.cssText = "display:flex;flex-wrap:wrap;gap:10px;margin-top:6px;";
      for (const s of shots) {
        const card = document.createElement("div");
        card.style.cssText = "border:1px solid var(--border);border-radius:6px;padding:6px;max-width:220px;";
        const cap = document.createElement("div");
        cap.style.fontSize = "12px";
        cap.textContent = `${s.label || s.shot_id} [${s.phase}/${s.status}]` + (s.needs_recapture ? "（需补采）" : "");
        card.append(cap);
        if (s.status === "archived") {
          const img = document.createElement("img");
          img.alt = s.label || s.shot_id;
          img.style.cssText = "max-width:200px;max-height:140px;display:block;margin-top:4px;border-radius:4px;";
          void serviceFetch(historyPath(`/dev-tasks/${encodeURIComponent(taskId)}/screenshots/${encodeURIComponent(s.shot_id)}`, "current"))
            .then((r) => (r.ok ? r.blob() : null))
            .then((blob) => { if (blob) img.src = URL.createObjectURL(blob); });
          card.append(img);
        }
        grid.append(card);
      }
      shotSec.append(grid);
    }
    taskReportBody.append(shotSec);

    const diffs = Array.isArray(rep.diffs) ? rep.diffs : [];
    const diffSec = document.createElement("div");
    diffSec.innerHTML = "<strong>脱敏差异</strong>";
    const diffList = document.createElement("ul");
    for (const d of diffs) {
      const li = document.createElement("li");
      li.textContent = `${d.path} (${d.kind}, ${d.classification})`;
      diffList.append(li);
    }
    if (!diffs.length) {
      const li = document.createElement("li");
      li.textContent = "无文件差异";
      diffList.append(li);
    }
    diffSec.append(diffList);
    taskReportBody.append(diffSec);

    // 计划命令、实际执行命令、退出码与精简结果摘要（如 37 passed, 1 warning in 0.08s）。
    const cmds = Array.isArray(rep.commands) ? rep.commands : [];
    const cmdSec = document.createElement("div");
    cmdSec.innerHTML = "<strong>命令执行记录</strong>";
    const cmdList = document.createElement("ul");
    for (const c of cmds) {
      const li = document.createElement("li");
      const actualList = Array.isArray(c.actual_argv) && c.actual_argv.length ? c.actual_argv : c.argv;
      const actualText = Array.isArray(actualList) ? actualList.join(" ") : String(actualList || "");
      const plannedList = Array.isArray(c.planned_argv) ? c.planned_argv : [];
      const plannedText = plannedList.length ? plannedList.join(" ") : "未声明";
      const summaryText = typeof c.result_summary === "string" && c.result_summary.trim()
        ? c.result_summary.trim()
        : "";
      const summarySuffix = summaryText ? ` · 结果: ${summaryText}` : "";
      li.textContent = `计划: ${plannedText} | 实际: ${actualText} (cwd: ${c.cwd || "."}) · 退出码: ${c.exit_code ?? "-"} · 状态: ${c.status || "-"}${summarySuffix}`;
      cmdList.append(li);
    }
    if (!cmds.length) {
      const li = document.createElement("li");
      li.textContent = "暂无命令执行记录";
      cmdList.append(li);
    }
    cmdSec.append(cmdList);
    taskReportBody.append(cmdSec);

    // Phase 12.1：里程碑与结构化任务笔记（读取失败不阻塞主报告展示）
    const [msResp, notesResp] = await Promise.all([
      serviceFetch(historyPath(`/dev-tasks/${encodeURIComponent(taskId)}/milestones`, "current")).catch(() => null),
      serviceFetch(historyPath(`/dev-tasks/${encodeURIComponent(taskId)}/notes`, "current")).catch(() => null),
    ]);
    const msData = msResp && msResp.ok ? await msResp.json() : { items: [] };
    const notesData = notesResp && notesResp.ok ? await notesResp.json() : { notes: {} };
    const msItems = Array.isArray(msData.items) ? msData.items : [];
    const msSec = document.createElement("div");
    msSec.innerHTML = "<strong>里程碑进度</strong>";
    const msList = document.createElement("ul");
    for (const m of msItems) {
      const li = document.createElement("li");
      li.textContent = `${m.id} · ${m.title} [${m.status || "pending"}]` + (m.summary ? ` — ${m.summary}` : "");
      msList.append(li);
    }
    if (!msItems.length) {
      const li = document.createElement("li");
      li.textContent = "暂无里程碑记录";
      msList.append(li);
    }
    msSec.append(msList);
    taskReportBody.append(msSec);

    const notesObj = notesData.notes || {};
    const notesSec = document.createElement("div");
    notesSec.style.cssText = "display:flex;flex-direction:column;gap:6px;border-top:1px solid var(--border);padding-top:8px;";
    const notesTitle = document.createElement("strong");
    notesTitle.textContent = "结构化任务笔记（每行一条，保存后跨轮压缩与续跑优先注入）";
    notesSec.append(notesTitle);
    const makeNoteArea = (label, key) => {
      const wrap = document.createElement("label");
      wrap.style.cssText = "display:flex;flex-direction:column;gap:2px;font-size:12px;";
      const span = document.createElement("span");
      span.textContent = label;
      const ta = document.createElement("textarea");
      ta.rows = 2;
      ta.value = (Array.isArray(notesObj[key]) ? notesObj[key] : []).join("\n");
      wrap.append(span, ta);
      return { wrap, ta };
    };
    const dec = makeNoteArea("已确认设计决策", "decisions");
    const con = makeNoteArea("接口约定", "contracts");
    const pit = makeNoteArea("踩坑记录", "pitfalls");
    const saveNotesBtn = document.createElement("button");
    saveNotesBtn.type = "button";
    saveNotesBtn.className = "history-action";
    saveNotesBtn.style.alignSelf = "flex-start";
    saveNotesBtn.textContent = "保存任务笔记";
    saveNotesBtn.addEventListener("click", async () => {
      saveNotesBtn.disabled = true;
      const splitLines = (v) => v.split("\n").map((s) => s.trim()).filter(Boolean);
      try {
        // serviceFetch 会自动序列化 body 并设置 Content-Type，此处必须传对象，避免二次 JSON.stringify 导致 422。
        const r = await serviceFetch(historyPath(`/dev-tasks/${encodeURIComponent(taskId)}/notes`, "current"), {
          method: "PUT",
          body: {
            decisions: splitLines(dec.ta.value),
            contracts: splitLines(con.ta.value),
            pitfalls: splitLines(pit.ta.value),
            replace: true,
          },
        });
        if (!r.ok) throw await apiError(r, "保存任务笔记失败");
        const saved = await r.json();
        const savedNotes = saved?.notes || {};
        dec.ta.value = (Array.isArray(savedNotes.decisions) ? savedNotes.decisions : []).join("\n");
        con.ta.value = (Array.isArray(savedNotes.contracts) ? savedNotes.contracts : []).join("\n");
        pit.ta.value = (Array.isArray(savedNotes.pitfalls) ? savedNotes.pitfalls : []).join("\n");
        addNotice(`已保存任务 ${taskId} 的结构化笔记。`);
      } catch (err) {
        addNotice(err.message || "保存任务笔记失败。", true);
      } finally {
        saveNotesBtn.disabled = false;
      }
    });
    notesSec.append(dec.wrap, con.wrap, pit.wrap, saveNotesBtn);
    taskReportBody.append(notesSec);
    return String(data.sync_state || "");
  } catch (error) {
    taskReportStatus.textContent = error.message;
    return "";
  }
}

async function openTaskReportDialog() {
  if (!taskReportDialog || !taskReportSelect) return;
  taskReportDialog.showModal();
  taskReportSelect.replaceChildren();
  taskReportBody.replaceChildren();
  taskReportStatus.textContent = "正在读取开发任务列表…";
  try {
    const resp = await serviceFetch(historyPath("/dev-tasks", "current"));
    if (!resp.ok) throw await apiError(resp, "读取开发任务失败");
    const data = await resp.json();
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) {
      taskReportStatus.textContent = "当前工作区暂无开发任务报告。";
      if (syncTaskReportButton) syncTaskReportButton.disabled = true;
      return;
    }
    for (const item of items) {
      const opt = document.createElement("option");
      opt.value = item.task_id;
      opt.textContent = `${item.task_id} · ${item.title} (${syncStateLabels[item.sync_state] || item.sync_state})`;
      taskReportSelect.append(opt);
    }
    await loadTaskReport(items[0].task_id);
  } catch (error) {
    taskReportStatus.textContent = error.message;
  }
}

async function refreshPreviewServices() {
  if (!previewServiceBar || !previewServiceLabel || !previewServiceOpen) return;
  try {
    const query = currentWorkingDirectory ? `?workspace=${encodeURIComponent(currentWorkingDirectory)}` : "";
    const resp = await serviceFetch(`/previews${query}`);
    if (!resp.ok) return;
    const data = await resp.json();
    const items = Array.isArray(data.items) ? data.items : [];
    const active = items[0] || null;
    activePreviewService = active;
    if (!active) {
      previewServiceBar.hidden = true;
      return;
    }
    previewServiceLabel.textContent = `预览中 :${active.port}`;
    previewServiceOpen.href = active.url;
    previewServiceOpen.title = active.url;
    previewServiceBar.hidden = false;
  } catch {
    // 忽略连接尚未就绪时的静默刷新失败
  }
}

async function openExternalUrl(url) {
  if (!url || !/^https?:\/\//i.test(url)) return;
  const tauriInvoke = window.__TAURI__?.core?.invoke || window.parent?.__TAURI__?.core?.invoke;
  if (typeof tauriInvoke === "function") {
    try {
      await tauriInvoke("open_external_url", { url });
      return;
    } catch {
      // 回退到服务端或浏览器打开
    }
  }
  try {
    const resp = await serviceFetch("/previews/open", {
      method: "POST",
      body: { url },
    });
    if (resp.ok) return;
  } catch {
    // 回退到浏览器默认打开方式
  }
  window.open(url, "_blank", "noopener,noreferrer");
}

previewServiceOpen?.addEventListener("click", (event) => {
  const href = previewServiceOpen.getAttribute("href");
  if (!href || href === "#") return;
  event.preventDefault();
  void openExternalUrl(href);
});

messages?.addEventListener("click", (event) => {
  const link = event.target?.closest?.("a.md-link");
  if (!link) return;
  const href = link.getAttribute("href");
  if (!href || !/^https?:\/\//i.test(href)) return;
  event.preventDefault();
  void openExternalUrl(href);
});

previewServiceStop?.addEventListener("click", async () => {
  if (!activePreviewService) return;
  previewServiceStop.disabled = true;
  try {
    const resp = await serviceFetch("/previews/stop", {
      method: "POST",
      body: { service_id: activePreviewService.service_id, workspace: activePreviewService.workspace },
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.stopped === false) {
      addNotice(data.reason || "停止本地预览服务失败。", true);
    } else {
      addNotice(`已停止本地预览服务（127.0.0.1:${activePreviewService.port}）。`);
    }
    await refreshPreviewServices();
  } catch (error) {
    addNotice(error.message || "停止本地预览服务失败。", true);
  } finally {
    previewServiceStop.disabled = false;
  }
});

if (openTaskReportButton) openTaskReportButton.addEventListener("click", () => { void openTaskReportDialog(); });
if (closeTaskReportDialogButton) closeTaskReportDialogButton.addEventListener("click", () => taskReportDialog?.close());
if (refreshTaskReportButton) refreshTaskReportButton.addEventListener("click", () => {
  if (taskReportSelect?.value) void loadTaskReport(taskReportSelect.value);
});
if (taskReportSelect) taskReportSelect.addEventListener("change", () => {
  if (taskReportSelect.value) void loadTaskReport(taskReportSelect.value);
});
if (taskDeliveryModeSelect) {
  taskDeliveryModeSelect.addEventListener("change", () => {
    const isBranch = taskDeliveryModeSelect.value === "branch";
    if (taskBranchOptions) {
      taskBranchOptions.hidden = !isBranch;
      taskBranchOptions.style.display = isBranch ? "flex" : "none";
    }
    if (syncTaskReportButton) {
      syncTaskReportButton.textContent = isBranch ? "创建分支并提交（不推送）" : "安全同步到原目录";
    }
  });
}
if (syncTaskReportButton) syncTaskReportButton.addEventListener("click", async () => {
  const taskId = taskReportSelect?.value;
  if (!taskId) return;
  const deliveryMode = taskDeliveryModeSelect?.value === "branch" ? "branch" : "worktree";
  const branchName = (taskBranchNameInput?.value || "").trim();
  if (deliveryMode === "branch" && !branchName) {
    addNotice("请输入新功能分支名。", true);
    taskBranchNameInput?.focus();
    return;
  }
  let delivered = false;
  let latestSyncState = "";
  syncTaskReportButton.disabled = true;
  try {
    // 传递原始对象给 serviceFetch，避免二次 stringify 引发 FastAPI 422。
    const resp = await serviceFetch(historyPath(`/dev-tasks/${encodeURIComponent(taskId)}/sync`, "current"), {
      method: "POST",
      body: {
        delivery_mode: deliveryMode,
        branch_name: branchName,
        commit_message: (taskCommitMessageInput?.value || "").trim(),
      },
    });
    if (!resp.ok) {
      throw await apiError(resp, deliveryMode === "branch" ? "创建分支并提交失败" : "安全同步失败");
    }
    const data = await resp.json();
    delivered = Boolean(data.ok);
    if (data.ok && deliveryMode === "branch") {
      const msg = `任务 ${taskId} 已在分支 ${data.branch_name || branchName} 提交（${data.commit_sha || ""}，未 push）。`;
      if (taskReportStatus) taskReportStatus.textContent = msg;
      addNotice(msg);
    } else if (data.ok) {
      addNotice(`任务 ${taskId} 已安全同步并交付。`);
    } else {
      const errMsg = `交付受阻：${data.reason || "存在冲突或校验未通过"}`;
      if (taskReportStatus) taskReportStatus.textContent = errMsg;
      addNotice(errMsg, true);
    }
    latestSyncState = await loadTaskReport(taskId);
    if (data.ok && deliveryMode === "branch" && taskReportStatus) {
      taskReportStatus.textContent = `已交付到分支 ${data.branch_name || branchName}（commit ${data.commit_sha || "-"}，未 push）`;
    }
    if (data.changelog && taskReportBody) {
      const pre = document.createElement("pre");
      pre.style.cssText = "white-space:pre-wrap;font-size:12px;padding:8px;border:1px solid var(--border);border-radius:6px;";
      pre.textContent = data.changelog;
      taskReportBody.prepend(pre);
    }
    if (!data.ok && taskReportBody && data.reason) {
      const errBox = document.createElement("div");
      errBox.style.cssText = "font-size:12px;padding:8px 10px;border:1px solid #fecaca;background:#fef2f2;color:#991b1b;border-radius:6px;";
      errBox.textContent = `同步/交付失败：${data.reason}`;
      taskReportBody.prepend(errBox);
    }
  } catch (error) {
    const errMsg = error.message || "请求失败";
    if (taskReportStatus) taskReportStatus.textContent = `交付失败：${errMsg}`;
    addNotice(errMsg, true);
  } finally {
    // 交付成功后保持按钮禁用避免重复提交；仅未交付且失败/异常时恢复可点击。
    syncTaskReportButton.disabled = delivered || latestSyncState === "delivered";
  }
});

// ==================== 模型预设与输入栏热切换 ====================
const modelSwitchButton = $("#modelSwitchButton");
const modelSwitchLabel = $("#modelSwitchLabel");
const modelSwitchMenu = $("#modelSwitchMenu");

let modelPresetsState = { active: { id: "", provider: "", model: "", base_url: "" }, items: [] };

function closeModelSwitchMenu() {
  if (!modelSwitchMenu || !modelSwitchButton) return;
  modelSwitchMenu.classList.add("hidden");
  modelSwitchButton.setAttribute("aria-expanded", "false");
}

function renderModelSwitchUI() {
  if (!modelSwitchLabel || !modelSwitchMenu) return;
  const active = modelPresetsState.active || {};
  const activeItem = (modelPresetsState.items || []).find((it) => it.id && it.id === active.id);
  modelSwitchLabel.textContent = activeItem?.label || active.model || "模型";
  if (modelSwitchButton) {
    modelSwitchButton.title = active.model ? `当前模型：${active.model}（${active.provider || ""}）` : "切换模型";
  }
  modelSwitchMenu.innerHTML = "";
  for (const item of modelPresetsState.items || []) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "model-switch-option";
    btn.setAttribute("role", "menuitemradio");
    const isActive = item.id ? item.id === active.id : item.model === active.model && item.provider === active.provider;
    btn.setAttribute("aria-checked", isActive ? "true" : "false");
    const left = document.createElement("span");
    left.textContent = item.label || item.model;
    const right = document.createElement("span");
    right.className = "model-switch-option-meta";
    right.textContent = isActive ? "✓" : item.provider;
    btn.append(left, right);
    btn.addEventListener("click", async () => {
      closeModelSwitchMenu();
      if (isActive || !item.id) return;
      await switchModelPreset(item.id);
    });
    modelSwitchMenu.append(btn);
  }
  const divider = document.createElement("div");
  divider.className = "model-switch-divider";
  const manageBtn = document.createElement("button");
  manageBtn.type = "button";
  manageBtn.className = "model-switch-option";
  manageBtn.setAttribute("role", "menuitem");
  manageBtn.textContent = "＋ 管理模型预设…";
  manageBtn.addEventListener("click", () => {
    closeModelSwitchMenu();
    if (window.parent !== window) {
      window.parent.postMessage({ type: "automation-agent.open-model-settings" }, window.location.origin);
    }
  });
  modelSwitchMenu.append(divider, manageBtn);
}

async function loadModelPresets() {
  try {
    const resp = await serviceFetch("/model/presets");
    if (!resp.ok) return;
    const data = await resp.json();
    modelPresetsState = {
      active: data.active || { id: "", provider: "", model: "", base_url: "" },
      items: Array.isArray(data.items) ? data.items : [],
    };
    renderModelSwitchUI();
  } catch {
    // 连接尚未就绪或离线时忽略
  }
}

async function switchModelPreset(presetId) {
  if (activeRunId) {
    addNotice("当前有任务正在运行，请先完成或取消后再切换模型。", "warning");
    return;
  }
  try {
    const resp = await serviceFetch("/model/switch", {
      method: "POST",
      body: { preset_id: presetId },
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "切换失败");
    await loadModelPresets();
    addNotice(`已切换模型：${data.model}（${data.provider}）`);
  } catch (err) {
    addNotice(err.message || "切换模型失败", "error");
  }
}

modelSwitchButton?.addEventListener("click", (event) => {
  event.stopPropagation();
  if (!modelSwitchMenu) return;
  const isHidden = modelSwitchMenu.classList.contains("hidden");
  if (isHidden) {
    void loadModelPresets();
    modelSwitchMenu.classList.remove("hidden");
    modelSwitchButton.setAttribute("aria-expanded", "true");
  } else {
    closeModelSwitchMenu();
  }
});

document.addEventListener("click", (event) => {
  if (!modelSwitchMenu || modelSwitchMenu.classList.contains("hidden")) return;
  if (!event.target.closest?.("#modelSwitcher")) closeModelSwitchMenu();
});
