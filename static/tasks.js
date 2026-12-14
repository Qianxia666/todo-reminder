import { apiFetch, bindAuthGate } from "./api_client.js";

const text = {
    loadingInitial: "\u6b63\u5728\u52a0\u8f7d\u4efb\u52a1...",
    loadingManual: "\u6b63\u5728\u5237\u65b0\u4efb\u52a1...",
    fetchError: "\u65e0\u6cd5\u83b7\u53d6\u4efb\u52a1\u5217\u8868",
    loadError: "\u52a0\u8f7d\u4efb\u52a1\u5931\u8d25",
    empty: "\u6682\u65e0\u4efb\u52a1\uff0c\u8bf7\u524d\u5f80\u4e3b\u63a7\u5236\u53f0\u521b\u5efa\u4efb\u52a1\u3002",
    startLabel: "\u5f00\u59cb",
    endLabel: "\u622a\u6b62",
    endUnset: "\u672a\u8bbe\u7f6e",
    startSent: "\u5f00\u59cb\u63d0\u9192\u5df2\u53d1\u9001",
    startSkipped: "\u5f00\u59cb\u63d0\u9192\u5df2\u8fc7\u671f\u672a\u53d1\u9001",
    startPending: "\u7b49\u5f85\u5f00\u59cb\u63d0\u9192",
    endSent: "\u622a\u6b62\u63d0\u9192\u5df2\u53d1\u9001",
    endSkipped: "\u622a\u6b62\u63d0\u9192\u5df2\u8fc7\u671f\u672a\u53d1\u9001",
    endPending: "\u7b49\u5f85\u622a\u6b62\u63d0\u9192",
    endMissing: "\u672a\u8bbe\u7f6e\u622a\u6b62\u63d0\u9192",
    daily: "\u6bcf\u65e5\u63d0\u9192",
    single: "\u5355\u6b21\u63d0\u9192",
    allDay: "\u5168\u5929",
    notSet: "\u672a\u8bbe\u7f6e",
};

const state = {
    tasks: [],
};

const selectors = {
    list: document.getElementById("timeline-list"),
    status: document.getElementById("timeline-status"),
    count: document.getElementById("timeline-count"),
    refresh: document.getElementById("refresh-timeline"),
};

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

init();

function init() {
    if (selectors.refresh) {
        selectors.refresh.addEventListener("click", () => loadTasks(true));
    }
    bindAuthGate(
        {
            gate: document.getElementById("auth-gate"),
            form: document.getElementById("auth-gate-form"),
            input: document.getElementById("auth-gate-token"),
            error: document.getElementById("auth-gate-error"),
            clear: document.getElementById("auth-gate-clear"),
        },
        () => loadTasks(false),
    );
    loadTasks(false);
}

function formatApiErrorDetail(detail) {
    if (Array.isArray(detail)) {
        return detail
            .map((item) => {
                if (typeof item === "string") return item;
                if (!item || typeof item !== "object") return String(item ?? "");
                const path = Array.isArray(item.loc)
                    ? item.loc.filter((segment) => segment !== "body").join(" / ")
                    : "";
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

/* 与 app.js 保持同一套解析：后端 4xx/5xx 的 detail 才是用户该看到的原因，
   直接丢掉它只剩一句泛化的「无法获取任务列表」。 */
async function readApiErrorMessage(response, fallbackMessage) {
    const payload = await response.json().catch(() => null);
    const detail = payload?.detail ?? payload?.message ?? payload?.error;
    return formatApiErrorDetail(detail) || fallbackMessage;
}

async function loadTasks(isManual) {
    if (selectors.refresh) {
        selectors.refresh.disabled = true;
        selectors.refresh.setAttribute("aria-busy", "true");
    }
    setStatus(isManual ? text.loadingManual : text.loadingInitial, false);
    renderTimelineLoading();
    try {
        const response = await apiFetch("/api/tasks");
        if (!response.ok) throw new Error(await readApiErrorMessage(response, text.fetchError));
        const data = await response.json();
        state.tasks = data.slice().sort(sortByStartDate);
        selectors.count.textContent = state.tasks.length;
        renderTimeline();
        hideStatus();
    } catch (error) {
        /* fetch 在网络中断时抛 TypeError（英文 "Failed to fetch"），中文界面里要翻译掉 */
        const message = error instanceof TypeError
            ? "\u7f51\u7edc\u8fde\u63a5\u5931\u8d25\uff0c\u8bf7\u786e\u8ba4\u670d\u52a1\u6b63\u5728\u8fd0\u884c\u540e\u91cd\u8bd5"
            : (error instanceof Error && error.message ? error.message : text.loadError);
        /* 错误也画进列表本体：只清空的话，失败与「暂无任务」看起来一样 */
        selectors.list.removeAttribute("role");
        selectors.list.innerHTML = `
            <div class="timeline-empty timeline-empty--error" role="note">
                ${escapeHtml(message)}
                <div><button type="button" class="btn btn-line retry-btn" data-retry>\u91cd\u8bd5</button></div>
            </div>
        `;
        const retry = selectors.list.querySelector("[data-retry]");
        if (retry) retry.addEventListener("click", () => loadTasks(true));
        /* 数量置成「—」而不是 0：请求失败时条数未知，写 0 是在报错误数据 */
        selectors.count.textContent = "\u2014";
        setStatus(message, true);
    } finally {
        if (selectors.refresh) {
            selectors.refresh.disabled = false;
            selectors.refresh.removeAttribute("aria-busy");
        }
    }
}

/* 加载态：仅在还没有任何数据时出现，避免手动刷新把已有时间线清空 */
function renderTimelineLoading() {
    selectors.list.removeAttribute("role");
    if (state.tasks.length) return;
    selectors.list.innerHTML = `
        <div class="timeline-empty timeline-empty--loading" role="note">
            <span class="spinner" aria-hidden="true"></span>${text.loadingInitial}
        </div>
    `;
}

function sortByStartDate(a, b) {
    const startA = parseDateValue(a.start_at);
    const startB = parseDateValue(b.start_at);
    if (startA !== startB) return startA - startB;
    const endA = parseDateValue(a.end_at || a.start_at);
    const endB = parseDateValue(b.end_at || b.start_at);
    if (endA !== endB) return endA - endB;
    return Number(a.id || 0) - Number(b.id || 0);
}

function parseDateValue(value) {
    if (!value) return Number.MAX_SAFE_INTEGER;
    const timestamp = new Date(value).getTime();
    return Number.isNaN(timestamp) ? Number.MAX_SAFE_INTEGER : timestamp;
}

function renderTimeline() {
    if (!state.tasks.length) {
        selectors.list.removeAttribute("role");
        selectors.list.innerHTML = `
            <div class="timeline-empty" role="note">
                ${text.empty}
            </div>
        `;
        return;
    }
    /* 有条目时才挂 role="list"，保证 list 的直接子元素全是 listitem */
    selectors.list.setAttribute("role", "list");
    selectors.list.innerHTML = state.tasks.map(renderTimelineItem).join("");
}

function renderTimelineItem(task) {
    const startLabel = formatDateDisplay(task.start_at, task.start_all_day);
    const endLabel = task.end_at ? formatDateDisplay(task.end_at, task.end_all_day) : text.endUnset;
    const description = task.description
        ? `<p class="timeline-description">${escapeHtml(task.description)}</p>`
        : "";
    const startBadge = task.start_all_day
        ? `<span class="badge muted">\u5168\u5929\u4efb\u52a1\u4e0d\u63a8\u9001\u5f00\u59cb\u63d0\u9192</span>`
        : task.start_skipped
          ? `<span class="badge muted">${text.startSkipped}</span>`
          : task.start_notified
            ? `<span class="badge success">${text.startSent}</span>`
            : `<span class="badge pending">${text.startPending}</span>`;
    const endBadge = task.end_at
        ? task.end_skipped
            ? `<span class="badge muted">${text.endSkipped}</span>`
            : task.end_notified
              ? `<span class="badge success">${text.endSent}</span>`
              : `<span class="badge pending">${text.endPending}</span>`
        : `<span class="badge muted">${text.endMissing}</span>`;
    const reminderLabel = task.daily_reminder ? text.daily : text.single;

    return `
        <article class="timeline-item" role="listitem">
            <header class="timeline-item-head">
                <div>
                    <p class="timeline-date">${startLabel}</p>
                    <h3 class="timeline-title">${escapeHtml(task.title)}</h3>
                </div>
                <span class="timeline-pill">${reminderLabel}</span>
            </header>
            ${description}
            <dl class="timeline-meta">
                <div>
                    <dt>${text.startLabel}</dt>
                    <dd>${startLabel}</dd>
                </div>
                <div>
                    <dt>${text.endLabel}</dt>
                    <dd>${endLabel}</dd>
                </div>
            </dl>
            <div class="timeline-badges">
                ${startBadge}${endBadge}
            </div>
        </article>
    `;
}

function formatDateDisplay(value, allDay) {
    if (!value) return text.notSet;
    const dateParts = getBeijingDateParts(value);
    if (!dateParts) return text.notSet;
    const base = `${dateParts.year}-${dateParts.month}-${dateParts.day}`;
    if (allDay) return `${base} ${text.allDay}`;
    const timeParts = getBeijingTimeParts(value);
    return timeParts ? `${base} ${timeParts.hour}:${timeParts.minute}` : base;
}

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

function escapeHtml(content) {
    return String(content)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function setStatus(message, isError) {
    if (!selectors.status) return;
    /* 不切 display:none：role="status" 被移出无障碍树后，恢复可见时的文字不会被播报 */
    selectors.status.textContent = message;
    selectors.status.classList.toggle("error", Boolean(isError));
}

function hideStatus() {
    if (!selectors.status) return;
    selectors.status.textContent = "";
    selectors.status.classList.remove("error");
}
