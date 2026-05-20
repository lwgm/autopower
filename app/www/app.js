const { createApp, ref, computed, onMounted, onBeforeUnmount } = Vue;

createApp({
  setup() {
    const dayOptions = [
      { value: "1", label: "周一" },
      { value: "2", label: "周二" },
      { value: "3", label: "周三" },
      { value: "4", label: "周四" },
      { value: "5", label: "周五" },
      { value: "6", label: "周六" },
      { value: "7", label: "周日" },
      // { value: "workday", label: "智能工作日 (含调休)" },
      // { value: "holiday", label: "智能节假日 (含放假)" },
    ];
    const actionOptions = [
      { value: "ON", label: "开机" },
      { value: "OFF", label: "关机" },
    ];
    const hourOptions = Array.from({ length: 24 }, (_, i) =>
      String(i).padStart(2, "0"),
    );
    const minuteOptions = Array.from({ length: 60 }, (_, i) =>
      String(i).padStart(2, "0"),
    );

    const rules = ref([]);
    const activeRuleDropdownId = ref(null);
    const appliedSnapshot = ref("");
    const messageText = ref("");
    const themeMode = ref("auto");
    const currentTheme = ref("light");
    const featureEnabled = ref(true);
    const status = ref("pending");
    const loading = ref(false);
    const lastStatusUpdate = ref("--");
    const nextPowerOnTime = ref("");
    const nextPowerOffTime = ref("");
    const idSeed = ref(1);
    const rulePairCache = new Map();

    let messageTimer = null;
    let colorSchemeMedia = null;

    function nextId() {
      const id = idSeed.value;
      idSeed.value += 1;
      return id;
    }

    function normalizeHour(rawHour) {
      const parsed = Number.parseInt(rawHour, 10);
      if (Number.isNaN(parsed) || parsed < 0 || parsed > 23) {
        return "08";
      }
      return String(parsed).padStart(2, "0");
    }

    function normalizeMinute(rawMinute) {
      const parsed = Number.parseInt(rawMinute, 10);
      if (Number.isNaN(parsed) || parsed < 0 || parsed > 59) {
        return "00";
      }
      return String(parsed).padStart(2, "0");
    }

    function normalizeDayType(rawDayType) {
      const value = String(rawDayType ?? "").trim();
      const validValues = dayOptions.map((item) => item.value);
      return validValues.includes(value) ? value : dayOptions[0].value;
    }

    function normalizeDayTypes(rawDayTypes) {
      const list = Array.isArray(rawDayTypes)
        ? rawDayTypes
        : rawDayTypes !== undefined && rawDayTypes !== null
          ? [rawDayTypes]
          : [];
      const normalized = list.map((item) => normalizeDayType(item));
      const unique = Array.from(new Set(normalized));
      return unique.length ? unique : [dayOptions[0].value];
    }

    function normalizePowerAction(rawPowerAction) {
      const value = String(rawPowerAction ?? "")
        .trim()
        .toUpperCase();
      const validValues = actionOptions.map((item) => item.value);
      return validValues.includes(value) ? value : actionOptions[0].value;
    }

    function createRule(source = {}) {
      const dayTypeCandidate =
        source.dayTypes !== undefined ? source.dayTypes : source.dayType;
      const actionCandidate = source.powerAction;
      const hourCandidate = source.hour;
      const minuteCandidate = source.minute;

      const dayTypes = normalizeDayTypes(dayTypeCandidate);
      const powerAction = normalizePowerAction(actionCandidate);
      const hour = normalizeHour(hourCandidate);
      const minute = normalizeMinute(minuteCandidate);

      return {
        id: nextId(),
        dayTypes,
        powerAction,
        hour,
        minute,
      };
    }

    rules.value = [];

    function serializeSchedulerState(ruleList, enabled) {
      return JSON.stringify({
        enabled: Boolean(enabled),
        rules: ruleList.map((rule) => ({
          dayTypes: [...rule.dayTypes].sort(),
          powerAction: rule.powerAction,
          hour: rule.hour,
          minute: rule.minute,
        })),
      });
    }

    const isDirty = computed(
      () =>
        serializeSchedulerState(rules.value, featureEnabled.value) !==
        appliedSnapshot.value,
    );
    const featureStatusText = computed(() => {
      if (status.value === "running") {
        return "运行中";
      }
      if (status.value === "stopped") {
        return "已停止";
      }
      return "待定";
    });

    const featureStatusClass = computed(() => {
      if (status.value === "running") {
        return "running";
      }
      if (status.value === "stopped") {
        return "stopped";
      }
      return "pending";
    });

    function getRulePairs(rule) {
      return rule.dayTypes.map((dayType) => `${dayType}::${rule.powerAction}`);
    }

    function areRulePairsConflict(ruleA, ruleB) {
      const ruleBPairs = new Set(getRulePairs(ruleB));
      return getRulePairs(ruleA).some((pair) => ruleBPairs.has(pair));
    }

    function hasDuplicateRulePair(ruleList) {
      for (let i = 0; i < ruleList.length; i += 1) {
        for (let j = i + 1; j < ruleList.length; j += 1) {
          if (areRulePairsConflict(ruleList[i], ruleList[j])) {
            return true;
          }
        }
      }
      return false;
    }

    function hasConflictWithExisting(dayType, powerAction, excludeIndex = -1) {
      const candidate = { dayTypes: [dayType], powerAction };
      for (let index = 0; index < rules.value.length; index += 1) {
        if (index === excludeIndex) {
          continue;
        }
        if (areRulePairsConflict(candidate, rules.value[index])) {
          return true;
        }
      }
      return false;
    }

    function findFirstAvailablePair(excludeIndex = -1) {
      for (const dayItem of dayOptions) {
        for (const actionItem of actionOptions) {
          if (
            !hasConflictWithExisting(
              dayItem.value,
              actionItem.value,
              excludeIndex,
            )
          ) {
            return {
              dayType: dayItem.value,
              powerAction: actionItem.value,
            };
          }
        }
      }
      return null;
    }

    function findPreferredPairFromCurrent(currentRule, excludeIndex = -1) {
      if (!currentRule) {
        return null;
      }

      const preferredAction = currentRule.powerAction === "ON" ? "OFF" : "ON";
      const preferredDays = normalizeDayTypes(currentRule.dayTypes);

      // 先尝试：沿用当前日期类型，动作取相反
      for (const dayType of preferredDays) {
        if (!hasConflictWithExisting(dayType, preferredAction, excludeIndex)) {
          return {
            dayType,
            powerAction: preferredAction,
          };
        }
      }

      // 再尝试：动作取相反，日期类型从头找可用
      for (const dayItem of dayOptions) {
        if (!hasConflictWithExisting(dayItem.value, preferredAction, excludeIndex)) {
          return {
            dayType: dayItem.value,
            powerAction: preferredAction,
          };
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
      rules.value.forEach((rule) => {
        cacheRulePair(rule);
      });
    }

    function addRule() {
      const current = rules.value[rules.value.length - 1];
      const newRule = createRule(current || {});

      const availablePair =
        findPreferredPairFromCurrent(current) || findFirstAvailablePair();
      if (!availablePair) {
        showMessage("日期类型与动作组合已用完，无法继续添加");
        return;
      }

      newRule.dayTypes = [availablePair.dayType];
      newRule.powerAction = availablePair.powerAction;
      rules.value.push(newRule);
      cacheRulePair(newRule);
    }

    function getRuleDayTypesText(rule) {
      const labels = rule.dayTypes
        .map((value) => dayOptions.find((item) => item.value === value)?.label)
        .filter(Boolean);
      return labels.length ? labels.join("、") : "请选择日期类型";
    }

    function toggleRuleDayDropdown(ruleId) {
      if (!featureEnabled.value || loading.value) {
        activeRuleDropdownId.value = null;
        return;
      }
      activeRuleDropdownId.value =
        activeRuleDropdownId.value === ruleId ? null : ruleId;
    }

    function closeRuleDayDropdown() {
      activeRuleDropdownId.value = null;
    }

    function onRuleDayTypesChanged(index) {
      const rule = rules.value[index];
      if (!rule) {
        return;
      }

      rule.dayTypes = normalizeDayTypes(rule.dayTypes);
      onPairFieldChanged(index);
    }

    function removeRule(index) {
      if (index < 0 || index >= rules.value.length) {
        return;
      }
      const removed = rules.value.splice(index, 1)[0];
      if (removed) {
        rulePairCache.delete(removed.id);
      }
    }

    function onFieldChanged() {
      // 使用 v-model 已同步数据，这里保留钩子以便后续接入校验逻辑。
    }

    function onPairFieldChanged(index) {
      const rule = rules.value[index];
      if (!rule) {
        return;
      }

      rule.dayTypes = normalizeDayTypes(rule.dayTypes);

      const duplicateIndex = rules.value.findIndex((item, idx) => {
        return idx !== index && areRulePairsConflict(item, rule);
      });

      if (duplicateIndex !== -1) {
        const previousPair = rulePairCache.get(rule.id);
        if (previousPair) {
          rule.dayTypes = [...previousPair.dayTypes];
          rule.powerAction = previousPair.powerAction;
        } else {
          const availablePair = findFirstAvailablePair(index);
          if (availablePair) {
            rule.dayTypes = [availablePair.dayType];
            rule.powerAction = availablePair.powerAction;
          }
        }
        showMessage("同一日期类型与动作只能配置一条规则");
        return;
      }

      cacheRulePair(rule);
    }

    function formatDateTime(date) {
      const pad = (num) => String(num).padStart(2, "0");
      const yyyy = date.getFullYear();
      const mm = pad(date.getMonth() + 1);
      const dd = pad(date.getDate());
      const hh = pad(date.getHours());
      const mi = pad(date.getMinutes());
      const ss = pad(date.getSeconds());
      return `${yyyy}-${mm}-${dd} ${hh}:${mi}:${ss}`;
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

    function touchStatusUpdate() {
      lastStatusUpdate.value = formatDateTime(new Date());
    }

    function normalizeRuntimeState(rawState) {
      const value = String(rawState ?? "")
        .trim()
        .toLowerCase();
      if (["running", "run", "started", "enabled", "on"].includes(value)) {
        return "running";
      }
      if (["stopped", "stop", "disabled", "off", "inactive"].includes(value)) {
        return "stopped";
      }
      return "pending";
    }

    function applyStatusPayload(payload) {
      status.value = normalizeRuntimeState(
        payload && (payload.status ?? payload.state),
      );
      const updatedAt =
        payload &&
        (payload.updatedAt ??
          payload.lastUpdate ??
          payload.timestamp ??
          payload.time);
      if (updatedAt) {
        lastStatusUpdate.value = String(updatedAt);
      }
      if (payload && payload.message) {
        console.log("Status message:", payload.message);
      }
    }

    async function refreshFeatureStatus(silent = true) {
      try {
        const statusInfo = await api.getStatus();
        applyStatusPayload(statusInfo || {});
      } catch (err) {
        if (!silent) {
          showMessage(`状态刷新失败: ${err.message}`);
        }
      }
    }

    async function onFeatureEnabledChanged() {
      showMessage(featureEnabled.value ? "功能已开启" : "功能已关闭");

      if (featureEnabled.value) {
        return;
      }

      try {
        const payload = getRulesPayload();
        await api.setScheduler({
          enabled: false,
          rules: payload.rules,
        });
        appliedSnapshot.value = serializeSchedulerState(
          rules.value,
          featureEnabled.value,
        );
        await refreshFeatureStatus(true);
      } catch (err) {
        featureEnabled.value = true;
        console.error("关闭功能失败", err);
        showMessage(`关闭失败: ${err.message}`);
      }
    }
    // 格式化时间
    function formatTime(date) {
      return date.toLocaleTimeString("zh-CN", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    }
    function addButtonTooltip() {
      if (!featureEnabled.value) {
        return "功能关闭时不能添加规则";
      }
      if (loading.value) {
        return "正在应用，请稍候";
      }
      return "添加一条规则";
    }

    function applyButtonTooltip() {
      if (loading.value) {
        return "正在应用，请稍候";
      }
      if (!featureEnabled.value) {
        return "功能关闭时不能应用";
      }
      if (!isDirty.value) {
        return "当前没有待应用的修改";
      }
      return "保存当前规则并写入后端，按优先级执行";
    }

    function showMessage(text) {
      messageText.value = `${formatDateTime(new Date())} ${text}`;
      if (messageTimer) {
        clearTimeout(messageTimer);
      }
      messageTimer = setTimeout(() => {
        messageText.value = "";
      }, 3000);
    }

    async function applyChanges() {
      if (loading.value || !isDirty.value) {
        return;
      }
      if (hasDuplicateRulePair(rules.value)) {
        showMessage("存在重复的日期类型与动作组合，请先调整");
        return;
      }
      loading.value = true;
      try {
        const payload = getRulesPayload();
        const res = await api.setScheduler(payload);
          if (res.status == "ok" && payload.enabled) {
            applyStatusPayload({
              status: "running",
              lastUpdate: formatTime(new Date()),
            });

            const info = await api.getRemInfo()
              if(info.next_on) {
                nextPowerOnTime.value=info.next_on

              }if(info.next_off) {
                nextPowerOffTime.value=info.next_off
              }
          } else if (res.status == "ok" && !payload.enabled) {
            applyStatusPayload({
              status: "stopped",
              lastUpdate: formatTime(new Date()),
            });
          }



        appliedSnapshot.value = serializeSchedulerState(
          rules.value,
          featureEnabled.value,
        );
        // await refreshFeatureStatus(true);
        showMessage(`已应用 ${payload.rules.length} 条规则`);
      } catch (err) {
        console.error("应用规则失败", err);
        showMessage(`应用失败: ${err.message}`);
      } finally {
        loading.value = false;
      }
    }

    function setRulesFromApi(source, markAsApplied = true) {
      const list = Array.isArray(source)
        ? source
        : source && typeof source === "object" && Array.isArray(source.rules)
          ? source.rules
          : [];
      const enabled = Array.isArray(source)
        ? true
        : Boolean(
          source && typeof source === "object" && source.enabled !== undefined
            ? source.enabled
            : true,
        );
      featureEnabled.value = enabled;
      const nextRules = list.map((item) => createRule(item));
      rules.value = nextRules;
      rebuildRulePairCache();
      if (markAsApplied) {
        appliedSnapshot.value = serializeSchedulerState(
          rules.value,
          featureEnabled.value,
        );
      }
    }

    function getRulesPayload() {
      return {
        enabled: featureEnabled.value,
        rules: rules.value.map((rule, index) => ({
          dayType: normalizeDayTypes(rule.dayTypes),
          powerAction: rule.powerAction,
          hour: rule.hour,
          minute: rule.minute,
          priority: index + 1,
        })),
      };
    }
    const API_BASE = (function () {
      try {
        let basePath = "/";
        if (typeof import.meta !== "undefined" && import.meta.url) {
          try {
            basePath = new URL(".", import.meta.url).pathname;
          } catch (e) {
            basePath = window.location.pathname || "/";
          }
        } else {
          basePath = window.location.pathname || "/";
        }
        // 如果路径中包含 index.cgi，确保保留到 index.cgi/ 前缀
        const idx = basePath.indexOf("index.cgi");
        if (idx >= 0) {
          return basePath.slice(0, idx + "index.cgi".length) + "/";
        }
        if (!basePath.endsWith("/")) {
          const last = basePath.lastIndexOf("/");
          basePath = last >= 0 ? basePath.slice(0, last + 1) : "/";
        }
        return basePath;
      } catch (e) {
        return "/";
      }
    })();

    const api = {
      async request(url, options = {}) {
        // Resolve relative urls like "api/tasks" against API_BASE
        const resolved =
          /^(https?:)?\/\//.test(url) || url.startsWith("/")
            ? url
            : API_BASE + url.replace(/^\/+/, "");
        // merge headers, but allow caller to override
        const headers = Object.assign(
          { "Content-Type": "application/json" },
          options.headers || {},
        );
        const response = await fetch(resolved, {
          ...options,
          headers,
        });
        const text = await response.text();
        let payload = null;
        if (text) {
          try {
            payload = JSON.parse(text);
          } catch (err) {
            // keep raw text in payload for better diagnostics
            payload = { _raw: text };
          }
        }
        console.log("API response", {
          url: resolved,
          status: response.status,
          payload,
        });
        if (!response.ok) {
          const rawMessage =
            (payload && (payload.error || payload._raw)) ||
            response.statusText ||
            `HTTP ${response.status}`;
          const friendly = mapApiErrorMessage(rawMessage) || rawMessage;
          console.error("API error", {
            url: resolved,
            status: response.status,
            payload,
          });
          throw new Error(friendly);
        }
        return payload || {};
      },
      getRemInfo() {
        return this.request("api/reminfo");
      },
      getStatus() {
        return this.request("api/status");
      },
      setScheduler(schedulerInfo) {
        return this.request("api/setscheduler", {
          method: "POST",
          body: JSON.stringify(schedulerInfo),
        });
      },
    };
    onMounted(async () => {
      try {
        const remInfo = await api.getRemInfo();
        setRulesFromApi(remInfo, true);
        if(remInfo.next_on) {
          nextPowerOnTime.value=remInfo.next_on
        }
        if(remInfo.next_off) {
          nextPowerOffTime.value=remInfo.next_off
        }

        if (remInfo && remInfo.updatedAt) {
          lastStatusUpdate.value = String(remInfo.updatedAt);
        }
      } catch (err) {
        console.error("加载规则失败", err);
        // 失败时保留前端默认规则
      }
      await refreshFeatureStatus(true);
      if (!appliedSnapshot.value) {
        appliedSnapshot.value = serializeSchedulerState(
          rules.value,
          featureEnabled.value,
        );
        if (lastStatusUpdate.value === "--") {
          touchStatusUpdate();
        }
      }
      setupThemeSync();
      document.addEventListener("click", closeRuleDayDropdown);
    });

    onBeforeUnmount(() => {
      if (messageTimer) {
        clearTimeout(messageTimer);
      }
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
      rules,
      activeRuleDropdownId,
      isDirty,
      messageText,
      themeMode,
      status,
      loading,
      featureEnabled,
      lastStatusUpdate,
      nextPowerOnTime,
      nextPowerOffTime,
      featureStatusText,
      featureStatusClass,
      onFeatureEnabledChanged,
      addButtonTooltip,
      applyButtonTooltip,
      addRule,
      getRuleDayTypesText,
      toggleRuleDayDropdown,
      closeRuleDayDropdown,
      onRuleDayTypesChanged,
      removeRule,
      onFieldChanged,
      onPairFieldChanged,
      cycleThemeMode,
      themeAriaLabel,
      applyChanges,
      setRulesFromApi,
      getRulesPayload,
    };
  },
}).mount("#app");
