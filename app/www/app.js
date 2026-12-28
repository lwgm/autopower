const { createApp, ref, computed, watch, onMounted, onBeforeUnmount } = Vue;

// AutoPower is served through the fnOS gateway under a path prefix
// (for example /app/AutoPower/). Resolve every API/static URL against the
// directory of the current document; the backend owns the prefix handling.
const API_BASE = new URL("./", document.baseURI).pathname;

const SYNC_POLL_INTERVAL = 2500;
const SYNC_POLL_MAX = 24; // ~60s of polling after an unsynced save

const dayOptions = [
  { value: "1", label: "周一" },
  { value: "2", label: "周二" },
  { value: "3", label: "周三" },
  { value: "4", label: "周四" },
  { value: "5", label: "周五" },
  { value: "6", label: "周六" },
  { value: "7", label: "周日" },
];
const actionOptions = [
  { value: "ON", label: "开机" },
  { value: "OFF", label: "关机" },
];
const hourOptions = Array.from({ length: 24 }, (_, i) => String(i).padStart(2, "0"));
const minuteOptions = Array.from({ length: 60 }, (_, i) => String(i).padStart(2, "0"));
const DAY_VALUES = dayOptions.map((item) => item.value);
const HOLIDAY_TOGGLE_TITLE = "仅跳过法定节假日，普通周末由日期类型控制";

const STATUS_FALLBACKS = {
  400: "请求参数有误（HTTP 400），请检查规则后重试。",
  401: "没有访问权限（HTTP 401）。请通过 fnOS 统一网关并以管理员身份访问。",
  403: "没有访问权限（HTTP 403）。请确认当前账号为管理员，并通过 fnOS 统一网关访问。",
  404: "接口不存在（HTTP 404）。请确认 AutoPower 应用服务已启动且版本匹配。",
  405: "请求方法不被支持（HTTP 405）。请刷新页面后重试。",
  409: "执行器未就绪，无法启用功能（HTTP 409）。请先部署或更新执行器。",
  413: "请求内容过大（HTTP 413）。请减少规则数量后重试。",
  415: "请求格式不被接受（HTTP 415）。请刷新页面后重试。",
};

class ApiError extends Error {
  constructor(message, { status = 0, code = "", state = null, fromBackend = false } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.state = state;
    this.fromBackend = fromBackend;
  }
}

function fallbackStatusMessage(status, { nonJson = false } = {}) {
  if (STATUS_FALLBACKS[status]) {
    return STATUS_FALLBACKS[status];
  }
  if (status >= 500) {
    if (nonJson) {
      return `服务暂时不可用（HTTP ${status}），可能为网关错误页；请稍后重试或检查应用服务与网关日志。`;
    }
    return `服务暂时不可用（HTTP ${status}），请稍后重试或检查应用日志。`;
  }
  return `请求失败（HTTP ${status}）。`;
}

// Text coming from the server is only ever rendered with Vue interpolation.
// Still, never surface HTML documents or control characters as a "message".
function cleanText(raw, maxLength = 500) {
  if (typeof raw !== "string") {
    return "";
  }
  const text = raw
    .replace(/[\u0000-\u001f\u007f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!text) {
    return "";
  }
  if (/<\s*(!doctype|html|head|body|script|style)\b/i.test(text)) {
    return "";
  }
  return text.length > maxLength ? `${text.slice(0, maxLength)}…` : text;
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function optionalText(raw) {
  return typeof raw === "string" && raw.trim() ? raw.trim() : null;
}

let idSeed = 1;
function nextId() {
  const id = idSeed;
  idSeed += 1;
  return id;
}

function normalizeDayValues(raw) {
  const list = Array.isArray(raw) ? raw : raw === undefined || raw === null ? [] : [raw];
  const picked = new Set();
  for (const item of list) {
    const value = String(item ?? "").trim();
    if (value === "workday") {
      ["1", "2", "3", "4", "5"].forEach((v) => picked.add(v));
      continue;
    }
    if (value === "holiday") {
      ["6", "7"].forEach((v) => picked.add(v));
      continue;
    }
    if (DAY_VALUES.includes(value)) {
      picked.add(value);
    }
  }
  return DAY_VALUES.filter((value) => picked.has(value));
}

function normalizeTwoDigit(raw, max, fallback) {
  const text = String(raw ?? "").trim();
  if (!/^\d{1,2}$/.test(text)) {
    return fallback;
  }
  const value = Number(text);
  if (value < 0 || value > max) {
    return fallback;
  }
  return String(value).padStart(2, "0");
}

function normalizeRule(source = {}) {
  const raw = isPlainObject(source) ? source : {};
  const daySource = raw.dayType !== undefined ? raw.dayType : raw.dayTypes;
  const action = String(raw.powerAction ?? "").trim().toUpperCase();
  return {
    id: nextId(),
    dayTypes: normalizeDayValues(daySource),
    powerAction: action === "ON" || action === "OFF" ? action : "OFF",
    hour: normalizeTwoDigit(raw.hour, 23, "08"),
    minute: normalizeTwoDigit(raw.minute, 59, "00"),
    skipHolidays: raw.skipHolidays === true,
  };
}

function serializeState(ruleList, enabled) {
  return JSON.stringify({
    enabled: Boolean(enabled),
    rules: ruleList.map((rule) => ({
      dayType: normalizeDayValues(rule.dayTypes),
      powerAction: rule.powerAction,
      hour: rule.hour,
      minute: rule.minute,
      skipHolidays: rule.skipHolidays === true,
    })),
  });
}

function normalizeWarnings(raw) {
  if (!Array.isArray(raw)) {
    return [];
  }
  const warnings = [];
  for (const item of raw) {
    if (typeof item !== "string") {
      continue;
    }
    const text = cleanText(item, 300);
    if (text) {
      warnings.push(text);
    }
  }
  return warnings.slice(0, 20);
}

function normalizeExecutor(raw) {
  const source = isPlainObject(raw) ? raw : {};
  return {
    installed: source.installed === true,
    healthy: source.healthy === true,
    version: typeof source.version === "string" ? source.version.trim() : "",
    expected_version: typeof source.expected_version === "string" ? source.expected_version.trim() : "",
    update_required: source.update_required === true,
    legacy_units: source.legacy_units === true,
    last_tick: optionalText(source.last_tick),
    last_result: typeof source.last_result === "string" ? source.last_result.trim() : "",
    message: cleanText(source.message, 1200),
    warnings: normalizeWarnings(source.warnings),
    deploy_command: typeof source.deploy_command === "string" ? source.deploy_command.trim() : "",
    uninstall_command: typeof source.uninstall_command === "string" ? source.uninstall_command.trim() : "",
  };
}

function normalizeHoliday(raw) {
  const source = isPlainObject(raw) ? raw : {};
  const years = Array.isArray(source.years)
    ? Array.from(
        new Set(
          source.years
            .filter((year) => Number.isInteger(year) || typeof year === "string")
            .map((year) => String(year)),
        ),
      )
    : [];
  return {
    years,
    updated_at: typeof source.updated_at === "string" ? source.updated_at.trim() : "",
    warning: cleanText(source.warning, 400) || null,
  };
}

function normalizeStatePayload(payload) {
  if (!isPlainObject(payload)) {
    throw new ApiError("服务返回的状态数据格式异常，无法加载配置。", { status: 200 });
  }
  if (typeof payload.enabled !== "boolean" || !Array.isArray(payload.rules) || !isPlainObject(payload.executor)) {
    throw new ApiError("服务返回的状态数据不完整（缺少 enabled、rules 或 executor），无法加载配置。", {
      status: 200,
    });
  }
  const rules = payload.rules.map((item, index) => {
    if (!isPlainObject(item)) {
      throw new ApiError(`服务返回的第 ${index + 1} 条规则格式异常，无法加载配置。`, { status: 200 });
    }
    return normalizeRule(item);
  });
  return {
    enabled: payload.enabled,
    rules,
    nextOn: optionalText(payload.next_on),
    nextOff: optionalText(payload.next_off),
    lastOn: optionalText(payload.last_on),
    holiday: normalizeHoliday(payload.holiday),
    executor: normalizeExecutor(payload.executor),
    serverTime: optionalText(payload.server_time) || "",
  };
}

function validateEditorRules(ruleList) {
  for (let index = 0; index < ruleList.length; index += 1) {
    const rule = ruleList[index];
    if (!Array.isArray(rule.dayTypes) || rule.dayTypes.length === 0) {
      return `第 ${index + 1} 条规则还没有选择日期类型`;
    }
    if (rule.powerAction !== "ON" && rule.powerAction !== "OFF") {
      return `第 ${index + 1} 条规则的动作无效`;
    }
    if (!/^([01]\d|2[0-3])$/.test(rule.hour) || !/^[0-5]\d$/.test(rule.minute)) {
      return `第 ${index + 1} 条规则的时间无效`;
    }
    if (typeof rule.skipHolidays !== "boolean") {
      return `第 ${index + 1} 条规则的法定节假日跳过设置无效`;
    }
  }
  return "";
}

function requestUrl(path) {
  return API_BASE + String(path).replace(/^\/+/, "");
}

async function apiRequest(path, { method = "GET", body } = {}) {
  const url = requestUrl(path);
  const headers = { Accept: "application/json" };
  const options = { method, cache: "no-store", credentials: "same-origin", headers };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(url, options);
  } catch (err) {
    throw new ApiError("无法连接应用服务，请检查网络或应用服务状态后重试。", { status: 0 });
  }

  const status = response.status;
  const contentType = (response.headers.get("content-type") || "").toLowerCase();
  const declaresJson = contentType.includes("json");

  let raw = "";
  try {
    raw = await response.text();
  } catch (err) {
    raw = "";
  }

  let payload = null;
  let parsed = false;
  if (raw) {
    try {
      payload = JSON.parse(raw);
      parsed = true;
    } catch (err) {
      parsed = false;
    }
  }

  if (!response.ok) {
    let message = fallbackStatusMessage(status, { nonJson: !parsed || !declaresJson });
    let code = "";
    let state = null;
    let fromBackend = false;
    if (parsed && declaresJson && isPlainObject(payload)) {
      // Backend error messages may embed the full deploy command (400+ chars);
      // keep them complete so the user sees the whole Chinese guidance.
      const serverMessage = cleanText(payload.message, 1500);
      if (serverMessage) {
        message = serverMessage;
        fromBackend = true;
      }
      if (typeof payload.error === "string") {
        code = payload.error;
      }
      if (isPlainObject(payload.state)) {
        state = payload.state;
      }
    }
    throw new ApiError(message, { status, code, state, fromBackend });
  }

  if (!declaresJson) {
    throw new ApiError(
      `服务返回了非 JSON 响应（HTTP ${status}）。可能是网关错误页，请稍后重试或检查应用服务是否正常。`,
      { status },
    );
  }
  if (!parsed || !isPlainObject(payload)) {
    throw new ApiError(`服务返回的数据无法解析（HTTP ${status}），请稍后重试。`, { status });
  }
  return payload;
}

async function fetchState() {
  const payload = await apiRequest("api/state");
  return normalizeStatePayload(payload);
}

function toApiError(err) {
  if (err instanceof ApiError) {
    return err;
  }
  return new ApiError("请求失败，请稍后重试。", { status: 0 });
}

function formatDateTime(date) {
  const pad = (num) => String(num).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes(),
  )}:${pad(date.getSeconds())}`;
}

createApp({
  setup() {
    const loaded = ref(false);
    const initialLoading = ref(true);
    const loadError = ref("");
    const loading = ref(false);
    const refreshing = ref(false);
    const featureEnabled = ref(false);
    const rules = ref([]);
    const activeRuleDropdownId = ref(null);
    const appliedSnapshot = ref("");
    const appliedEnabled = ref(false);
    const messageText = ref("");
    const errorText = ref("");
    const themeMode = ref("auto");
    const currentTheme = ref("light");
    const syncState = ref("idle");
    const copyState = ref({ deploy: "", uninstall: "" });
    const meta = ref({
      nextOn: null,
      nextOff: null,
      lastOn: null,
      holiday: normalizeHoliday(null),
      executor: normalizeExecutor(null),
      serverTime: "",
    });

    const rulePairCache = new Map();
    let messageTimer = null;
    let copyTimer = null;
    let colorSchemeMedia = null;
    let unmounted = false;
    let latestStateRequest = 0;
    let syncTimer = null;
    let syncGeneration = 0;
    let syncPolls = 0;
    let syncBaselineTick = "";

    const nextOn = computed(() => meta.value.nextOn);
    const nextOff = computed(() => meta.value.nextOff);
    const lastOn = computed(() => meta.value.lastOn);
    const holiday = computed(() => meta.value.holiday);
    const executor = computed(() => meta.value.executor);
    const serverTimeText = computed(() => meta.value.serverTime || "--");
    const holidayWarning = computed(() => (holiday.value && holiday.value.warning) || "");

    const holidayInfoText = computed(() => {
      const h = meta.value.holiday;
      const years = h.years.join("、");
      const parts = [];
      if (years) {
        parts.push(`已缓存 ${years} 年`);
      } else {
        parts.push("尚未缓存年份");
      }
      if (h.updated_at) {
        parts.push(`更新于 ${h.updated_at}`);
      }
      return `节假日数据：${parts.join("，")}。`;
    });

    const lastResultText = computed(() => {
      const result = meta.value.executor.last_result;
      if (!result) {
        return "--";
      }
      if (result === "ok") {
        return "正常";
      }
      if (result === "error") {
        return "失败";
      }
      return result;
    });

    const isDirty = computed(() => serializeState(rules.value, featureEnabled.value) !== appliedSnapshot.value);

    // Runtime state reflects what is actually applied on the server plus the
    // executor health reported by the backend. Local, unsaved edits must never
    // make the UI claim the feature is running.
    const runtimeInfo = computed(() => {
      if (!loaded.value) {
        return { text: "待定", className: "pending" };
      }
      const current = meta.value.executor;
      if (!appliedEnabled.value) {
        return { text: "已停止", className: "stopped" };
      }
      const executorReady = current.installed && !current.update_required && !current.legacy_units;
      if (executorReady && current.healthy) {
        return { text: "运行中", className: "running" };
      }
      if (!executorReady) {
        return { text: "执行器未就绪", className: "warning" };
      }
      return { text: "异常", className: "error" };
    });

    const executorAlert = computed(() => {
      if (!loaded.value) {
        return null;
      }
      const current = meta.value.executor;
      const ready = current.installed && !current.update_required && !current.legacy_units;
      if (ready && current.healthy) {
        return null;
      }
      if (!current.installed) {
        return {
          title: "执行器尚未部署",
          summary:
            "未检测到 root 执行器。正常安装或升级应用时会自动部署；若此处仍提示，请重试安装/升级，或使用下方兜底命令。未就绪时仍可编辑规则，但保存“开启”状态会被服务拒绝。",
        };
      }
      if (current.legacy_units && !current.update_required) {
        return {
          title: "检测到旧版 systemd 单元",
          summary: "旧版 autopoweron.service / autopoweroff.service 仍然存在。升级应用会自动清理；若仍提示，可执行下方兜底部署命令。",
        };
      }
      if (current.update_required) {
        return {
          title: "执行器需要更新",
          summary: "已安装的执行器与当前应用不匹配。升级应用会自动更新执行器；若仍提示，可执行下方兜底部署命令。",
        };
      }
      return {
        title: "执行器运行异常",
        summary: "执行器已安装，但当前健康检查未通过，定时关机与 RTC 唤醒可能不会执行。",
      };
    });

    const syncNotice = computed(() => {
      if (syncState.value === "waiting") {
        return "已保存，正在等待执行器确认（通常几秒内完成）…";
      }
      if (syncState.value === "synced") {
        return "执行器已同步，规则已生效。";
      }
      if (syncState.value === "timeout") {
        return "已保存，但暂未确认执行器同步；请检查执行器状态，稍后点击“立即刷新”。";
      }
      return "";
    });

    function displayTime(value) {
      return typeof value === "string" && value.trim() ? value : "--";
    }

    function getRuleDayTypesText(rule) {
      const labels = normalizeDayValues(rule.dayTypes)
        .map((value) => dayOptions.find((item) => item.value === value)?.label)
        .filter(Boolean);
      return labels.length ? labels.join("、") : "请选择日期类型";
    }

    function getRulePairs(rule) {
      return rule.dayTypes.map((dayType) => `${dayType}::${rule.powerAction}`);
    }

    function rulesConflict(ruleA, ruleB) {
      const pairs = new Set(getRulePairs(ruleB));
      return getRulePairs(ruleA).some((pair) => pairs.has(pair));
    }

    function hasDuplicateRulePair(ruleList) {
      for (let i = 0; i < ruleList.length; i += 1) {
        for (let j = i + 1; j < ruleList.length; j += 1) {
          if (rulesConflict(ruleList[i], ruleList[j])) {
            return true;
          }
        }
      }
      return false;
    }

    function hasConflictWithExisting(dayType, powerAction, excludeIndex = -1) {
      const candidate = { dayTypes: [dayType], powerAction };
      return rules.value.some((rule, index) => index !== excludeIndex && rulesConflict(candidate, rule));
    }

    function findFirstAvailablePair(excludeIndex = -1) {
      for (const dayItem of dayOptions) {
        for (const actionItem of actionOptions) {
          if (!hasConflictWithExisting(dayItem.value, actionItem.value, excludeIndex)) {
            return { dayType: dayItem.value, powerAction: actionItem.value };
          }
        }
      }
      return null;
    }

    function findPreferredPairFromCurrent(current, excludeIndex = -1) {
      if (!current) {
        return null;
      }
      const preferredAction = current.powerAction === "ON" ? "OFF" : "ON";
      for (const dayType of current.dayTypes) {
        if (!hasConflictWithExisting(dayType, preferredAction, excludeIndex)) {
          return { dayType, powerAction: preferredAction };
        }
      }
      for (const dayItem of dayOptions) {
        if (!hasConflictWithExisting(dayItem.value, preferredAction, excludeIndex)) {
          return { dayType: dayItem.value, powerAction: preferredAction };
        }
      }
      return null;
    }

    function cacheRulePair(rule) {
      rulePairCache.set(rule.id, {
        dayTypes: [...rule.dayTypes],
        powerAction: rule.powerAction,
      });
    }

    function rebuildRulePairCache() {
      rulePairCache.clear();
      rules.value.forEach((rule) => cacheRulePair(rule));
    }

    function addRule() {
      if (loading.value) {
        return;
      }
      const current = rules.value[rules.value.length - 1] || null;
      const availablePair = findPreferredPairFromCurrent(current) || findFirstAvailablePair();
      if (!availablePair) {
        showMessage("所有日期类型与动作组合均已配置，无法继续添加");
        return;
      }
      const newRule = normalizeRule({
        dayType: [availablePair.dayType],
        powerAction: availablePair.powerAction,
        hour: current ? current.hour : "08",
        minute: current ? current.minute : "00",
        skipHolidays: false,
      });
      rules.value.push(newRule);
      cacheRulePair(newRule);
      activeRuleDropdownId.value = null;
    }

    function removeRule(index) {
      if (loading.value || index < 0 || index >= rules.value.length) {
        return;
      }
      const removed = rules.value.splice(index, 1)[0];
      if (removed) {
        rulePairCache.delete(removed.id);
        if (activeRuleDropdownId.value === removed.id) {
          activeRuleDropdownId.value = null;
        }
      }
    }

    function toggleRuleDayDropdown(ruleId) {
      if (loading.value) {
        activeRuleDropdownId.value = null;
        return;
      }
      activeRuleDropdownId.value = activeRuleDropdownId.value === ruleId ? null : ruleId;
    }

    function closeRuleDayDropdown() {
      activeRuleDropdownId.value = null;
    }

    function reconcileRulePair(index) {
      const rule = rules.value[index];
      if (!rule) {
        return;
      }
      rule.dayTypes = normalizeDayValues(rule.dayTypes);
      const conflict = rules.value.some((other, otherIndex) => otherIndex !== index && rulesConflict(other, rule));
      if (!conflict) {
        cacheRulePair(rule);
        return;
      }
      const previous = rulePairCache.get(rule.id);
      if (previous) {
        rule.dayTypes = [...previous.dayTypes];
        rule.powerAction = previous.powerAction;
      } else {
        const availablePair = findFirstAvailablePair(index);
        if (availablePair) {
          rule.dayTypes = [availablePair.dayType];
          rule.powerAction = availablePair.powerAction;
        }
      }
      showMessage("同一星期几与同一动作只能配置一条规则");
    }

    function onRuleDayTypesChanged(index) {
      if (loading.value) {
        return;
      }
      reconcileRulePair(index);
    }

    function onActionChanged(index, event) {
      if (loading.value) {
        if (event && event.target) {
          event.target.value = rules.value[index] ? rules.value[index].powerAction : "OFF";
        }
        return;
      }
      const rule = rules.value[index];
      if (!rule) {
        return;
      }
      const nextAction = event && event.target ? String(event.target.value).toUpperCase() : "";
      if (nextAction !== "ON" && nextAction !== "OFF") {
        event.target.value = rule.powerAction;
        return;
      }
      const candidate = { dayTypes: [...rule.dayTypes], powerAction: nextAction };
      const conflict = rules.value.some((other, otherIndex) => otherIndex !== index && rulesConflict(other, candidate));
      if (conflict) {
        // Keep the select in sync with the model: v-model's `_assigning` flag
        // would skip the DOM sync during this update, so the reverted option
        // would otherwise stay visible until the next render.
        event.target.value = rule.powerAction;
        showMessage("同一星期几与同一动作只能配置一条规则");
        return;
      }
      rule.powerAction = nextAction;
      rule.dayTypes = normalizeDayValues(rule.dayTypes);
      cacheRulePair(rule);
    }

    function buildPayload() {
      return {
        enabled: Boolean(featureEnabled.value),
        rules: rules.value.map((rule) => ({
          dayType: normalizeDayValues(rule.dayTypes),
          powerAction: rule.powerAction,
          hour: rule.hour,
          minute: rule.minute,
          skipHolidays: rule.skipHolidays === true,
        })),
      };
    }

    function applyMetaFromState(state) {
      meta.value = {
        nextOn: state.nextOn,
        nextOff: state.nextOff,
        lastOn: state.lastOn,
        holiday: state.holiday,
        executor: state.executor,
        serverTime: state.serverTime,
      };
    }

    function applyState(state, { syncEditor = true } = {}) {
      const snapshot = serializeState(state.rules, state.enabled);
      applyMetaFromState(state);
      appliedSnapshot.value = snapshot;
      appliedEnabled.value = state.enabled;
      if (syncEditor) {
        featureEnabled.value = state.enabled;
        rules.value = state.rules;
        rebuildRulePairCache();
        activeRuleDropdownId.value = null;
      }
      loaded.value = true;
      loadError.value = "";
    }

    function tryNormalizeState(raw) {
      try {
        return normalizeStatePayload(raw);
      } catch (err) {
        return null;
      }
    }

    function stopSyncWait() {
      syncGeneration += 1;
      if (syncTimer !== null) {
        clearTimeout(syncTimer);
        syncTimer = null;
      }
    }

    function resetSyncState() {
      stopSyncWait();
      syncState.value = "idle";
      syncPolls = 0;
      syncBaselineTick = "";
    }

    function isSyncedAfter(state, baselineTick) {
      const current = state.executor;
      if (!current.healthy || !current.last_tick) {
        return false;
      }
      return baselineTick ? current.last_tick > baselineTick : true;
    }

    function beginSyncWait(state) {
      stopSyncWait();
      syncPolls = 0;
      syncBaselineTick = state && state.executor ? state.executor.last_tick || "" : "";
      syncState.value = "waiting";
      const generation = syncGeneration;
      syncTimer = setTimeout(() => {
        pollSync(generation);
      }, SYNC_POLL_INTERVAL);
    }

    function noteSyncFromState(state) {
      if (syncState.value !== "waiting" && syncState.value !== "timeout") {
        return false;
      }
      if (!isSyncedAfter(state, syncBaselineTick)) {
        return false;
      }
      stopSyncWait();
      syncState.value = "synced";
      return true;
    }

    async function pollSync(generation) {
      if (generation !== syncGeneration || unmounted) {
        return;
      }
      syncTimer = null;
      syncPolls += 1;
      try {
        const requestId = ++latestStateRequest;
        const state = await fetchState();
        if (generation !== syncGeneration || unmounted) {
          return;
        }
        if (requestId === latestStateRequest && !loading.value) {
          applyState(state, { syncEditor: !isDirty.value });
          if (noteSyncFromState(state)) {
            return;
          }
        }
      } catch (err) {
        if (generation !== syncGeneration || unmounted) {
          return;
        }
      }
      if (syncPolls >= SYNC_POLL_MAX) {
        syncState.value = "timeout";
        return;
      }
      syncTimer = setTimeout(() => {
        pollSync(generation);
      }, SYNC_POLL_INTERVAL);
    }

    async function loadState() {
      if (loading.value) {
        return;
      }
      initialLoading.value = true;
      loadError.value = "";
      const requestId = ++latestStateRequest;
      try {
        const state = await fetchState();
        if (unmounted || requestId !== latestStateRequest) {
          return;
        }
        resetSyncState();
        applyState(state, { syncEditor: true });
        errorText.value = "";
      } catch (err) {
        if (unmounted || requestId !== latestStateRequest) {
          return;
        }
        const message = toApiError(err).message;
        if (!loaded.value) {
          loadError.value = message;
        } else {
          errorText.value = `刷新失败：${message}`;
        }
      } finally {
        if (!unmounted && requestId === latestStateRequest) {
          initialLoading.value = false;
        }
      }
    }

    async function refreshState() {
      if (!loaded.value || loading.value || refreshing.value) {
        return;
      }
      const requestId = ++latestStateRequest;
      refreshing.value = true;
      try {
        const state = await fetchState();
        if (unmounted || requestId !== latestStateRequest || loading.value) {
          return;
        }
        applyState(state, { syncEditor: !isDirty.value });
        errorText.value = "";
        noteSyncFromState(state);
        showMessage("状态已刷新");
      } catch (err) {
        if (unmounted || requestId !== latestStateRequest || loading.value) {
          return;
        }
        errorText.value = `刷新失败：${toApiError(err).message}`;
      } finally {
        if (!unmounted) {
          refreshing.value = false;
        }
      }
    }

    async function applyChanges() {
      if (loading.value || !isDirty.value) {
        return;
      }
      const validation = validateEditorRules(rules.value);
      if (validation) {
        errorText.value = `无法应用：${validation}`;
        return;
      }
      if (hasDuplicateRulePair(rules.value)) {
        errorText.value = "无法应用：同一星期几与同一动作只能配置一条规则，请先调整重复的规则";
        return;
      }

      resetSyncState();
      latestStateRequest += 1; // invalidate any in-flight state refresh / poll
      loading.value = true;
      errorText.value = "";
      activeRuleDropdownId.value = null;

      try {
        const response = await apiRequest("api/scheduler", { method: "POST", body: buildPayload() });
        if (response.status !== "ok") {
          const serverMessage = cleanText(response.message, 300);
          throw new ApiError(serverMessage || "服务未确认保存成功，请稍后重试或刷新状态。", {
            status: 200,
            fromBackend: Boolean(serverMessage),
          });
        }
        let state;
        try {
          state = normalizeStatePayload(response.state);
        } catch (err) {
          throw new ApiError("服务返回的保存结果异常，无法确认是否生效；请刷新状态后重试。", { status: 200 });
        }
        if (unmounted) {
          return;
        }
        applyState(state, { syncEditor: true });
        errorText.value = "";
        const serverMessage = cleanText(response.message, 200);
        if (response.synced === true) {
          showMessage(serverMessage || `已应用并生效（${state.rules.length} 条规则）`);
        } else {
          showMessage(`已保存 ${state.rules.length} 条规则`);
          beginSyncWait(state);
        }
      } catch (err) {
        if (unmounted) {
          return;
        }
        const apiErr = toApiError(err);
        if (apiErr.status === 409 && apiErr.state) {
          // The backend rejected enabling because the executor is not ready.
          // It still returns the full state so the deploy hints can be shown,
          // but the local edits stay dirty and are NOT marked as applied.
          const errorState = tryNormalizeState(apiErr.state);
          if (errorState) {
            applyMetaFromState(errorState);
          }
        }
        errorText.value = apiErr.status === 409 ? apiErr.message : `应用失败：${apiErr.message}`;
      } finally {
        if (!unmounted) {
          loading.value = false;
        }
      }
    }

    function showMessage(text) {
      messageText.value = `${formatDateTime(new Date())} ${text}`;
      if (messageTimer) {
        clearTimeout(messageTimer);
      }
      messageTimer = setTimeout(() => {
        messageText.value = "";
      }, 5000);
    }

    function addButtonTooltip() {
      if (loading.value) {
        return "正在应用，请稍候";
      }
      return "添加一条规则";
    }

    function applyButtonTooltip() {
      if (loading.value) {
        return "正在应用，请稍候";
      }
      if (!isDirty.value) {
        return "当前没有待应用的修改";
      }
      return "保存当前修改并写入后端";
    }

    async function copyText(text, key) {
      if (!text) {
        return;
      }
      let ok = false;
      try {
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          await navigator.clipboard.writeText(text);
          ok = true;
        }
      } catch (err) {
        ok = false;
      }
      if (!ok) {
        try {
          const helper = document.createElement("textarea");
          helper.value = text;
          helper.setAttribute("readonly", "");
          helper.style.position = "fixed";
          helper.style.top = "-1000px";
          helper.style.opacity = "0";
          document.body.appendChild(helper);
          helper.select();
          helper.setSelectionRange(0, helper.value.length);
          ok = document.execCommand("copy");
          document.body.removeChild(helper);
        } catch (err) {
          ok = false;
        }
      }
      copyState.value = { ...copyState.value, [key]: ok ? "ok" : "fail" };
      if (copyTimer) {
        clearTimeout(copyTimer);
      }
      copyTimer = setTimeout(() => {
        copyState.value = { deploy: "", uninstall: "" };
      }, 2500);
      if (!ok) {
        showMessage("复制失败，请手动选择命令复制");
      }
    }

    function applyTheme(theme) {
      currentTheme.value = theme;
      document.documentElement.setAttribute("data-theme", theme);
    }

    function onSystemThemeChanged(event) {
      if (themeMode.value !== "auto") {
        return;
      }
      applyTheme(event.matches ? "dark" : "light");
    }

    function setupThemeSync() {
      if (!window.matchMedia) {
        applyTheme("light");
        themeMode.value = "light";
        return;
      }
      colorSchemeMedia = window.matchMedia("(prefers-color-scheme: dark)");
      applyTheme(colorSchemeMedia.matches ? "dark" : "light");
      colorSchemeMedia.addEventListener("change", onSystemThemeChanged);
    }

    function cycleThemeMode() {
      if (themeMode.value === "auto") {
        themeMode.value = "light";
        applyTheme("light");
        return;
      }
      if (themeMode.value === "light") {
        themeMode.value = "dark";
        applyTheme("dark");
        return;
      }
      themeMode.value = "auto";
      if (colorSchemeMedia) {
        applyTheme(colorSchemeMedia.matches ? "dark" : "light");
        return;
      }
      applyTheme("light");
    }

    function themeLabel() {
      if (themeMode.value === "auto") {
        return "自动";
      }
      return themeMode.value === "dark" ? "深色" : "浅色";
    }

    function themeAriaLabel() {
      return `切换主题，当前：${themeLabel()}`;
    }

    watch(isDirty, (dirty) => {
      if (dirty && syncState.value === "synced") {
        syncState.value = "idle";
      }
    });

    onMounted(async () => {
      setupThemeSync();
      document.addEventListener("click", closeRuleDayDropdown);
      await loadState();
    });

    onBeforeUnmount(() => {
      unmounted = true;
      if (messageTimer) {
        clearTimeout(messageTimer);
      }
      if (copyTimer) {
        clearTimeout(copyTimer);
      }
      stopSyncWait();
      if (colorSchemeMedia) {
        colorSchemeMedia.removeEventListener("change", onSystemThemeChanged);
      }
      document.removeEventListener("click", closeRuleDayDropdown);
    });

    return {
      dayOptions,
      actionOptions,
      hourOptions,
      minuteOptions,
      holidayToggleTitle: HOLIDAY_TOGGLE_TITLE,
      themeMode,
      cycleThemeMode,
      themeAriaLabel,
      loaded,
      initialLoading,
      loadError,
      loadState,
      loading,
      refreshing,
      refreshState,
      featureEnabled,
      rules,
      isDirty,
      activeRuleDropdownId,
      runtimeInfo,
      serverTimeText,
      holidayInfoText,
      holidayWarning,
      lastResultText,
      nextOn,
      nextOff,
      lastOn,
      displayTime,
      executor,
      executorAlert,
      copyState,
      copyText,
      syncState,
      syncNotice,
      messageText,
      errorText,
      addButtonTooltip,
      applyButtonTooltip,
      addRule,
      removeRule,
      toggleRuleDayDropdown,
      closeRuleDayDropdown,
      onRuleDayTypesChanged,
      onActionChanged,
      getRuleDayTypesText,
      applyChanges,
    };
  },
}).mount("#app");
