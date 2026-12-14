import { apiFetch, bindAuthGate } from "./api_client.js";

const state = {
    tasks: [],
    editingId: null,
    settings: {
        // 服务端只回掩码；webhook_configured 才是"是否已配置"的权威信号
        webhook_url: "",
        webhook_configured: false,
        deadline_notice_minutes: 30,
        daily_reminder_time: "09:00",
    },
};

const selectors = {
    title: document.getElementById("title"),
    description: document.getElementById("description"),
    startDateTime: document.getElementById("start-datetime"),
    startDate: document.getElementById("start-date"),
    endDateTime: document.getElementById("end-datetime"),
    endDate: document.getElementById("end-date"),
    taskStatus: document.getElementById("task-status"),
    settingsStatus: document.getElementById("settings-status"),
    deadline: document.getElementById("deadline-minutes"),
    webhook: document.getElementById("webhook"),
    clearWebhook: document.getElementById("clear-webhook"),
    dailyReminder: document.getElementById("daily-reminder"),
    dailyReminderTime: document.getElementById("daily-reminder-time"),
    cancelEdit: document.getElementById("cancel-edit"),
    submitTask: document.getElementById("submit-task"),
    testWebhook: document.getElementById("test-webhook"),
    tableBody: document.getElementById("task-table-body"),
    metricTotalTasks: document.getElementById("metric-total-tasks"),
    metricPendingStart: document.getElementById("metric-pending-start"),
    metricPendingEnd: document.getElementById("metric-pending-end"),
    metricWebhookState: document.getElementById("metric-webhook-state"),
    metricDailyTime: document.getElementById("metric-daily-time"),
    taskHeading: document.querySelector("#task-panel h2"),
    saveSettings: document.getElementById("save-settings"),
};

const startModeRadios = document.querySelectorAll('input[name="start-mode"]');
const endModeRadios = document.querySelectorAll('input[name="end-mode"]');

const BEIJING_TZ = "Asia/Shanghai";
const beijingDateFormatter = new Intl.DateTimeFormat("en-CA", {
    timeZone: BEIJING_TZ,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
});
const beijingTimeFormatter = new Intl.DateTimeFormat("en-GB", {
    timeZone: BEIJING_TZ,
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
});

function getBeijingDateParts(value) {
    if (!value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    const parts = beijingDateFormatter.formatToParts(date);
    const year = parts.find((part) => part.type === "year")?.value;
    const month = parts.find((part) => part.type === "month")?.value;
    const day = parts.find((part) => part.type === "day")?.value;
    if (!year || !month || !day) return null;
    return { year, month, day };
}

function getBeijingTimeParts(value) {
    if (!value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    const parts = beijingTimeFormatter.formatToParts(date);
    const hour = parts.find((part) => part.type === "hour")?.value;
    const minute = parts.find((part) => part.type === "minute")?.value;
    if (!hour || !minute) return null;
    return { hour, minute };
}


const uiText = {
    table: {
        empty: "暂无任务，请先创建提醒",
        task: "任务",
        start: "开始",
        end: "截止",
        status: "推送状态",
        reminder: "频率",
        actions: "操作",
        edit: "编辑",
        delete: "删除",
    },
    badges: {
        startDone: "已推送开始提醒",
        startSkipped: "开始提醒已过期未发送",
        startPending: "等待开始提醒",
        endDone: "已推送结束提醒",
        endSkipped: "结束提醒已过期未发送",
        endPending: "等待截止提醒",
        endMissing: "未设置截止提醒",
    },
    reminderModes: {
        daily: "每日提醒",
        single: "单次提醒",
    },
};


init();

function parseSortTime(value) {
    if (!value) return Number.MAX_SAFE_INTEGER;
    const timestamp = new Date(value).getTime();
    return Number.isNaN(timestamp) ? Number.MAX_SAFE_INTEGER : timestamp;
}

function sortTasks(a, b) {
    const startDiff = parseSortTime(a.start_at) - parseSortTime(b.start_at);
    if (startDiff !== 0) return startDiff;
    const endDiff = parseSortTime(a.end_at || a.start_at) - parseSortTime(b.end_at || b.start_at);
    if (endDiff !== 0) return endDiff;
    return Number(a.id || 0) - Number(b.id || 0);
}

function formatApiErrorDetail(detail) {
    if (Array.isArray(detail)) {
        return detail
            .map((item) => {
                if (typeof item === "string") return item;
                if (!item || typeof item !== "object") return String(item ?? "");
                const path = Array.isArray(item.loc) ? item.loc.filter((segment) => segment !== "body").join(" / ") : "";
                const message = item.msg || item.message || "请求参数不合法";
                return path ? `${path}：${message}` : message;
            })
            .filter(Boolean)
            .join("；");
    }
    if (typeof detail === "string") return detail;
    if (detail && typeof detail === "object") {
        return detail.message || detail.error || "请求失败";
    }
    return "";
}

async function readApiErrorMessage(response, fallbackMessage) {
    const payload = await response.json().catch(() => null);
    const detail = payload?.detail ?? payload?.message ?? payload?.error;
    return formatApiErrorDetail(detail) || fallbackMessage;
}

function getErrorMessage(error, fallbackMessage) {
    /* fetch 在网络中断、跨域失败或服务未启动时抛的是 TypeError，
       message 为英文 "Failed to fetch"，直接显示会让中文界面突然冒出英文。
       这里统一翻译；业务错误走 Error 分支，原样保留后端文案。 */
    if (error instanceof TypeError) {
        return "网络连接失败，请确认服务正在运行后重试";
    }
    return error instanceof Error && error.message ? error.message : fallbackMessage;
}

function updateOverviewMetrics() {
    if (!selectors.metricTotalTasks) return;
    const pendingStartCount = state.tasks.filter(
        (task) => !task.start_notified && !task.start_all_day,
    ).length;
    const pendingEndCount = state.tasks.filter((task) => task.end_at && !task.end_notified).length;
    const webhookConfigured = Boolean(
        state.settings.webhook_configured || state.settings.webhook_url?.trim(),
    );

    selectors.metricTotalTasks.textContent = String(state.tasks.length);
    selectors.metricPendingStart.textContent = String(pendingStartCount);
    selectors.metricPendingEnd.textContent = String(pendingEndCount);
    selectors.metricWebhookState.textContent = webhookConfigured ? "已启用" : "未配置";
    selectors.metricWebhookState.classList.toggle("is-muted", !webhookConfigured);
    selectors.metricDailyTime.textContent = webhookConfigured
        ? `每日 ${state.settings.daily_reminder_time || "09:00"} 推送`
        : "未配置 Webhook 时暂停推送";
}

function initDateTimeShells() {
    document.querySelectorAll(".dt-shell").forEach((shell) => {
        const input = shell.querySelector("input");
        if (!input) return;
        const sync = () => shell.classList.toggle("has-value", Boolean(input.value));
        input.addEventListener("input", sync);
        input.addEventListener("change", sync);
        input.addEventListener("blur", sync);
        sync();
        shell._sync = sync;
    });
}

function init() {
    initDateTimeShells();
    document.getElementById("task-form").addEventListener("submit", handleTaskSubmit);
    selectors.dailyReminderTime.addEventListener("blur", () => {
        const raw = selectors.dailyReminderTime.value.trim();
        const m = raw.match(/^(\d{1,2}):?(\d{2})$/);
        if (m) selectors.dailyReminderTime.value = `${m[1].padStart(2, "0")}:${m[2]}`;
    });
    document.getElementById("settings-form").addEventListener("submit", handleSettingsSubmit);
    selectors.testWebhook.addEventListener("click", handleTestWebhook);
    selectors.cancelEdit.addEventListener("click", resetTaskForm);
    startModeRadios.forEach((radio) => radio.addEventListener("change", syncStartModeVisibility));
    endModeRadios.forEach((radio) => radio.addEventListener("change", syncEndModeVisibility));
    syncStartModeVisibility();
    syncEndModeVisibility();
    bindAuthGate(
        {
            gate: document.getElementById("auth-gate"),
            form: document.getElementById("auth-gate-form"),
            input: document.getElementById("auth-gate-token"),
            error: document.getElementById("auth-gate-error"),
            clear: document.getElementById("auth-gate-clear"),
        },
        () => {
            loadSettings();
            loadTasks();
        },
    );
    loadSettings();
    loadTasks();
}

function syncStartModeVisibility() {
    const mode = getSelectedRadioValue("start-mode");
    document.getElementById("start-datetime-field").classList.toggle("hidden", mode !== "minute");
    document.getElementById("start-date-field").classList.toggle("hidden", mode !== "day");
}

function syncEndModeVisibility() {
    const mode = getSelectedRadioValue("end-mode");
    document.getElementById("end-datetime-field").classList.toggle("hidden", mode !== "minute");
    document.getElementById("end-date-field").classList.toggle("hidden", mode !== "day");
}

function getSelectedRadioValue(name) {
    const checked = document.querySelector(`input[name="${name}"]:checked`);
    return checked ? checked.value : null;
}

async function loadTasks(options = {}) {
    const { preserveTaskStatus = false } = options;
    showTaskListLoading();
    try {
        const response = await apiFetch("/api/tasks");
        if (!response.ok) throw new Error(await readApiErrorMessage(response, "无法获取任务"));
        state.tasks = (await response.json()).slice().sort(sortTasks);
        renderTasks();
        updateOverviewMetrics();
        if (!preserveTaskStatus) {
            setTaskStatus("", false);
        }
    } catch (error) {
        const message = getErrorMessage(error, "加载任务失败");
        showTaskListError(message);
        setTaskStatus(message, true);
    }
}

/* 加载态：只在列表还没有任何数据时出现，避免保存后的刷新造成闪烁 */
function showTaskListLoading() {
    /* aria-busy 先挂上：已有数据时虽然不替换内容，但重试/刷新过程仍要告知读屏器 */
    selectors.tableBody.setAttribute("aria-busy", "true");
    if (state.tasks.length) return;
    selectors.tableBody.innerHTML =
        '<tr class="empty-row is-loading"><td colspan="6">'
        + '<span class="spinner" aria-hidden="true"></span>正在加载任务…'
        + '</td></tr>';
}

/* 错误态：把失败画进表格本体，否则「请求失败」与「暂无任务」在视觉上无法区分 */
function showTaskListError(message) {
    selectors.tableBody.removeAttribute("aria-busy");
    selectors.tableBody.innerHTML =
        `<tr class="empty-row is-error"><td colspan="6">${escapeHtml(message)}`
        + '<button type="button" class="btn btn-line retry-btn" data-retry>重试</button>'
        + '</td></tr>';
    const retry = selectors.tableBody.querySelector("button[data-retry]");
    if (retry) retry.addEventListener("click", () => loadTasks());
}


function renderTasks() {
    selectors.tableBody.removeAttribute("aria-busy");
    if (!state.tasks.length) {
        selectors.tableBody.innerHTML = `<tr class="empty-row"><td colspan="6">${uiText.table.empty}</td></tr>`;
        return;
    }
    selectors.tableBody.innerHTML = state.tasks
        .map((task) => {
            const safeTitle = escapeHtml(task.title);
            /* id 也要转义后才进属性：当前是整数，但接口改成字符串时
               `data-edit="${task.id}"` 会成为属性注入点 */
            const safeId = escapeHtml(task.id);
            const description = task.description ? `<div class="description">${escapeHtml(task.description)}</div>` : "";
            return `
            <tr>
                <td data-label="${uiText.table.task}" class="task-cell">
                    <div>${safeTitle}</div>
                    ${description}
                </td>
                <td data-label="${uiText.table.start}">${formatDateDisplay(task.start_at, task.start_all_day)}</td>
                <td data-label="${uiText.table.end}">${formatDateDisplay(task.end_at, task.end_all_day)}</td>
                <td data-label="${uiText.table.status}">${renderBadges(task)}</td>
                <td data-label="${uiText.table.reminder}">${renderReminderMode(task)}</td>
                <td class="actions" data-label="${uiText.table.actions}">
                    <button type="button" class="secondary" data-edit="${safeId}" aria-label="编辑${safeTitle}">${uiText.table.edit}</button>
                    <button type="button" class="danger" data-delete="${safeId}" aria-label="删除${safeTitle}">${uiText.table.delete}</button>
                </td>
            </tr>`;
        })
        .join("");
    selectors.tableBody.querySelectorAll("button[data-edit]").forEach((button) => {
        button.addEventListener("click", () => beginEditTask(Number(button.dataset.edit)));
    });
    selectors.tableBody.querySelectorAll("button[data-delete]").forEach((button) => {
        button.addEventListener("click", () => deleteTask(Number(button.dataset.delete)));
    });
}


function renderBadges(task) {
    const start = task.start_all_day
        ? `<span class="badge muted">全天任务不推送开始提醒</span>`
        : task.start_skipped
          ? `<span class="badge muted">${uiText.badges.startSkipped}</span>`
          : task.start_notified
            ? `<span class="badge success">${uiText.badges.startDone}</span>`
            : `<span class="badge pending">${uiText.badges.startPending}</span>`;
    let end = `<span class="badge muted">${uiText.badges.endMissing}</span>`;
    if (task.end_at) {
        end = task.end_skipped
            ? `<span class="badge muted">${uiText.badges.endSkipped}</span>`
            : task.end_notified
              ? `<span class="badge success">${uiText.badges.endDone}</span>`
              : `<span class="badge pending">${uiText.badges.endPending}</span>`;
    }
    return `${start}${end}`;
}

function renderReminderMode(task) {
    return task.daily_reminder
        ? `<span class="badge info">${uiText.reminderModes.daily}</span>`
        : `<span class="badge subtle">${uiText.reminderModes.single}</span>`;
}



function formatBeijingDate(value) {
    const parts = getBeijingDateParts(value);
    if (!parts) return "";
    return `${parts.year}-${parts.month}-${parts.day}`;
}

function formatBeijingTime(value) {
    const parts = getBeijingTimeParts(value);
    if (!parts) return "";
    return `${parts.hour}:${parts.minute}`;
}

function formatDateDisplay(value, allDay) {
    if (!value) return "未设置";
    const datePart = formatBeijingDate(value);
    if (!datePart) return "未设置";
    if (allDay) {
        return `${datePart} 全天`;
    }
    const timePart = formatBeijingTime(value);
    return timePart ? `${datePart} ${timePart}` : datePart;
}

function escapeHtml(text) {
    return String(text ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function toBeijingComparableTime(value, mode, isEnd) {
    if (!value) return null;
    const suffix = mode === "day"
        ? (isEnd ? "T23:59:00+08:00" : "T00:00:00+08:00")
        : ":00+08:00";
    const isoValue = `${value}${suffix}`;
    const timestamp = new Date(isoValue).getTime();
    return Number.isNaN(timestamp) ? null : timestamp;
}

async function handleTaskSubmit(event) {
    event.preventDefault();
    setTaskStatus("", false);
    const payload = buildTaskPayload();
    if (!payload) return;
    const isEdit = Boolean(state.editingId);
    const url = isEdit ? `/api/tasks/${state.editingId}` : "/api/tasks";
    const method = isEdit ? "PUT" : "POST";
    selectors.submitTask.disabled = true;
    selectors.submitTask.setAttribute("aria-busy", "true");
    selectors.submitTask.textContent = isEdit ? "更新中..." : "保存中...";
    try {
        const response = await apiFetch(url, {
            method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        if (!response.ok) {
            throw new Error(await readApiErrorMessage(response, "保存失败"));
        }
        await response.json();
        resetTaskForm();
        setTaskStatus(isEdit ? "任务已更新" : "任务已创建");
        await loadTasks({ preserveTaskStatus: true });
    } catch (error) {
        setTaskStatus(getErrorMessage(error, "保存任务失败"), true);
    } finally {
        selectors.submitTask.disabled = false;
        selectors.submitTask.removeAttribute("aria-busy");
        selectors.submitTask.textContent = state.editingId ? "更新任务" : "保存任务";
    }
}

function buildTaskPayload() {
    const title = selectors.title.value.trim();
    if (!title) {
        setTaskStatus("请输入任务标题", true);
        return null;
    }
    const description = selectors.description.value.trim();
    const startMode = getSelectedRadioValue("start-mode");
    const startValue = startMode === "day" ? selectors.startDate.value : selectors.startDateTime.value;
    if (!startValue) {
        setTaskStatus("请选择开始时间", true);
        return null;
    }
    const endMode = getSelectedRadioValue("end-mode");
    const endRawValue = endMode === "day" ? selectors.endDate.value : selectors.endDateTime.value;
    const endValue = endRawValue || null;
    const endAllDay = Boolean(endValue) && endMode === "day";
    const startComparable = toBeijingComparableTime(startValue, startMode, false);
    const endComparable = endValue ? toBeijingComparableTime(endValue, endMode, true) : null;
    if (endComparable !== null && startComparable !== null && endComparable < startComparable) {
        setTaskStatus("结束时间不能早于开始时间", true);
        return null;
    }
    return {
        title,
        description: description || null,
        start_at: startValue,
        start_all_day: startMode === "day",
        end_at: endValue,
        end_all_day: endAllDay,
        daily_reminder: selectors.dailyReminder.checked,
    };
}

function resetTaskForm() {
    state.editingId = null;
    document.getElementById("task-form").reset();
    selectors.dailyReminder.checked = false;
    selectors.cancelEdit.classList.add("hidden");
    selectors.submitTask.textContent = "保存任务";
    selectors.taskHeading.textContent = "新建任务";
    setTaskStatus("", false);
    syncStartModeVisibility();
    syncEndModeVisibility();
    syncDateTimeShells();
}

function syncDateTimeShells() {
    document.querySelectorAll(".dt-shell").forEach((shell) => {
        if (shell._sync) shell._sync();
    });
}

function beginEditTask(taskId) {
    const task = state.tasks.find((item) => item.id === taskId);
    if (!task) return;
    setTaskStatus("", false);
    state.editingId = taskId;
    selectors.taskHeading.textContent = "编辑任务";
    selectors.title.value = task.title;
    selectors.description.value = task.description || "";

    setRadioValue("start-mode", task.start_all_day ? "day" : "minute");
    if (task.start_all_day) {
        selectors.startDate.value = formatInputDate(task.start_at);
        selectors.startDateTime.value = "";
    } else {
        selectors.startDateTime.value = formatInputDateTime(task.start_at);
        selectors.startDate.value = "";
    }

    if (task.end_at) {
        setRadioValue("end-mode", task.end_all_day ? "day" : "minute");
        if (task.end_all_day) {
            selectors.endDate.value = formatInputDate(task.end_at);
            selectors.endDateTime.value = "";
        } else {
            selectors.endDateTime.value = formatInputDateTime(task.end_at);
            selectors.endDate.value = "";
        }
    } else {
        setRadioValue("end-mode", "minute");
        selectors.endDate.value = "";
        selectors.endDateTime.value = "";
    }
    selectors.dailyReminder.checked = Boolean(task.daily_reminder);

    selectors.submitTask.textContent = "更新任务";
    selectors.cancelEdit.classList.remove("hidden");
    syncStartModeVisibility();
    syncEndModeVisibility();
    syncDateTimeShells();
    const prefersReducedMotion = window.matchMedia
        && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    selectors.title.scrollIntoView({
        behavior: prefersReducedMotion ? "auto" : "smooth",
        block: "start",
    });
}

function setRadioValue(name, value) {
    const radios = document.querySelectorAll(`input[name="${name}"]`);
    radios.forEach((radio) => {
        radio.checked = radio.value === value;
    });
}

function formatInputDate(value) {
    return formatBeijingDate(value) || "";
}

function formatInputDateTime(value) {
    if (!value) return "";
    const datePart = formatBeijingDate(value);
    const timePart = formatBeijingTime(value);
    if (!datePart || !timePart) return "";
    return `${datePart}T${timePart}`;
}

async function deleteTask(taskId) {
    if (!confirm("确定删除该任务吗？")) return;
    const deleteButton = selectors.tableBody.querySelector(`button[data-delete="${taskId}"]`);
    if (deleteButton) {
        deleteButton.disabled = true;
        deleteButton.setAttribute("aria-busy", "true");
        deleteButton.textContent = "删除中...";
    }
    try {
        const response = await apiFetch(`/api/tasks/${taskId}`, { method: "DELETE" });
        if (!response.ok) throw new Error(await readApiErrorMessage(response, "删除失败"));
        await loadTasks();
        if (state.editingId === taskId) {
            resetTaskForm();
        }
        setTaskStatus("任务已删除");
    } catch (error) {
        setTaskStatus(getErrorMessage(error, "删除任务失败"), true);
    } finally {
        if (deleteButton?.isConnected) {
            deleteButton.disabled = false;
            deleteButton.removeAttribute("aria-busy");
            deleteButton.textContent = uiText.table.delete;
        }
    }
}

function setTaskStatus(message, isError = false) {
    /* 不切 display:none：role="status" 一旦被移出无障碍树，
       重新可见时的文字变化在 NVDA/JAWS/VoiceOver 上不会被播报 */
    selectors.taskStatus.textContent = message;
    selectors.taskStatus.classList.toggle("error", isError);
}

async function loadSettings() {
    try {
        const response = await apiFetch("/api/settings");
        if (!response.ok) throw new Error(await readApiErrorMessage(response, "无法获取设置"));
        const data = await response.json();
        state.settings = {
            webhook_url: data.webhook_url || "",
            webhook_configured: Boolean(data.webhook_configured),
            deadline_notice_minutes: data.deadline_notice_minutes,
            daily_reminder_time: data.daily_reminder_time || "09:00",
        };
        selectors.deadline.value = data.deadline_notice_minutes;
        // 掩码只作为提示放进 placeholder：写进输入框会在"保存"时被当成新地址提交
        selectors.webhook.value = "";
        selectors.webhook.placeholder = data.webhook_url || "https://open.feishu.cn/...";
        selectors.dailyReminderTime.value = data.daily_reminder_time || "09:00";
        updateOverviewMetrics();
        setSettingsStatus("", false);
    } catch (error) {
        setSettingsStatus(getErrorMessage(error, "加载设置失败"), true);
    }
}

async function handleSettingsSubmit(event) {
    event.preventDefault();
    setSettingsStatus("", false);
    const typedWebhook = selectors.webhook.value.trim();
    const clearWebhook = Boolean(selectors.clearWebhook && selectors.clearWebhook.checked);
    const payload = {
        /* 勾选「清除 Webhook」= 显式删除已存地址；否则输入框留空时回传服务端
           下发的掩码，由服务端按严格等值判定为「保持现有地址」。 */
        webhook_url: clearWebhook ? "" : typedWebhook || state.settings.webhook_url || "",
        deadline_notice_minutes: Number(selectors.deadline.value) || 1,
        daily_reminder_time: selectors.dailyReminderTime.value || "09:00",
        clear_webhook: clearWebhook,
    };
    selectors.saveSettings.disabled = true;
    selectors.saveSettings.setAttribute("aria-busy", "true");
    selectors.saveSettings.textContent = "保存中...";
    try {
        const response = await apiFetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        if (!response.ok) {
            throw new Error(await readApiErrorMessage(response, "保存失败"));
        }
        const data = await response.json();
        state.settings = {
            webhook_url: data.webhook_url || "",
            webhook_configured: Boolean(data.webhook_configured),
            deadline_notice_minutes: data.deadline_notice_minutes,
            daily_reminder_time: data.daily_reminder_time || "09:00",
        };
        selectors.deadline.value = data.deadline_notice_minutes;
        selectors.webhook.value = "";
        selectors.webhook.placeholder = data.webhook_url || "https://open.feishu.cn/...";
        selectors.dailyReminderTime.value = data.daily_reminder_time || "09:00";
        // 清除是一次性动作：保存成功后勾选状态必须复位，否则下次保存会再次清空。
        if (selectors.clearWebhook) selectors.clearWebhook.checked = false;
        updateOverviewMetrics();
        setSettingsStatus("设置已保存");
    } catch (error) {
        setSettingsStatus(getErrorMessage(error, "保存设置失败"), true);
    } finally {
        selectors.saveSettings.disabled = false;
        selectors.saveSettings.removeAttribute("aria-busy");
        selectors.saveSettings.textContent = "保存设置";
    }
}

async function handleTestWebhook() {
    setSettingsStatus("", false);
    // 输入框留空且已保存过 = 测试已保存的 webhook（服务端用掩码解引用，明文不出服务端）
    const webhookUrl = selectors.webhook.value.trim() || state.settings.webhook_url || "";
    if (!webhookUrl) {
        setSettingsStatus("请输入 Webhook 地址", true);
        return;
    }
    selectors.testWebhook.disabled = true;
    selectors.testWebhook.setAttribute("aria-busy", "true");
    selectors.testWebhook.textContent = "测试中...";
    setSettingsStatus("测试请求正在进行中……", false);
    try {
        const response = await apiFetch("/api/settings/test", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ webhook_url: webhookUrl }),
        });
        if (!response.ok) {
            throw new Error(await readApiErrorMessage(response, "连接测试失败"));
        }
        const data = await response.json().catch(() => ({}));
        setSettingsStatus(data.message || "连接测试成功");
    } catch (error) {
        setSettingsStatus(getErrorMessage(error, "连接测试失败"), true);
    } finally {
        selectors.testWebhook.disabled = false;
        selectors.testWebhook.removeAttribute("aria-busy");
        selectors.testWebhook.textContent = "测试推送";
    }
}

function setSettingsStatus(message, isError = false) {
    selectors.settingsStatus.textContent = message;
    selectors.settingsStatus.classList.toggle("error", isError);
}
