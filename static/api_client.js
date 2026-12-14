/* /api/* 的统一访问层（ES module，被 app.js 与 tasks.js 共用）。
 *
 * 服务端有两条鉴权路径，见 app/api_auth.py：
 *   1. 本地模式（未设置 TODO_API_TOKEN）：任意 HTML 文档响应都会下发 todo_csrf
 *      cookie，前端把同一个 nonce 放进 X-CSRF-Token 头做双提交校验。
 *      攻击者站点既读不到 cookie、也无法预置该头，因此跨站表单提交拿不到 2xx。
 *   2. 令牌模式（已设置 TODO_API_TOKEN）：额外附带 Authorization: Bearer。
 *      令牌只放 sessionStorage —— 关掉标签页即失效，且不落 localStorage，
 *      避免 XSS 一次读取就长期有效。
 *
 * CSP 为 script-src 'self' 且禁内联样式，所以这里只做 fetch 包装与
 * hidden 属性切换，不写 style，也不 eval。
 */

const CSRF_COOKIE = "todo_csrf";
const CSRF_HEADER = "X-CSRF-Token";
const AUTH_KEY = "todo-api-token";

/* 由 bindAuthGate 注册；未绑定时是空操作 */
let openGate = () => {};

function sessionStore() {
    try {
        const store = window.sessionStorage;
        store.getItem(AUTH_KEY);
        return store;
    } catch (error) {
        /* 隐私模式 / 存储被策略禁用：降级为"没有令牌"，本地模式仍可正常使用 */
        return null;
    }
}

export function readCookie(name) {
    const source = typeof document === "undefined" ? "" : document.cookie || "";
    const wanted = `${name}=`;
    for (const chunk of source.split(";")) {
        const item = chunk.trim();
        if (item.startsWith(wanted)) {
            return decodeURIComponent(item.slice(wanted.length));
        }
    }
    return "";
}

export function getStoredToken() {
    const store = sessionStore();
    if (!store) return "";
    return store.getItem(AUTH_KEY) || "";
}

export function storeToken(value) {
    const store = sessionStore();
    if (store) store.setItem(AUTH_KEY, value);
}

export function forgetToken() {
    const store = sessionStore();
    if (store) store.removeItem(AUTH_KEY);
}

export async function apiFetch(input, init) {
    const options = Object.assign({}, init);
    const headers = new Headers(options.headers || undefined);
    const nonce = readCookie(CSRF_COOKIE);
    if (nonce) headers.set(CSRF_HEADER, nonce);
    const token = getStoredToken();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    options.headers = headers;

    const response = await fetch(input, options);
    /* 401 = 没带凭证，403 = 凭证不对（含 CSRF 双提交不匹配、跨站 Origin）。
       两种都必须把输入框顶出来，否则用户只看到"什么都没发生"。 */
    if (response.status === 401) {
        const detail = await readErrorDetail(response);
        if (detail.includes("csrf")) {
            /* 本地模式不校验令牌，缺的是 CSRF cookie；再让用户粘贴令牌只会死循环。 */
            openGate("页面凭证已失效，请刷新页面（F5）后重试。");
        } else {
            openGate("此部署已开启接口鉴权，请粘贴访问令牌后重试。");
        }
    } else if (response.status === 403) {
        const detail = await readErrorDetail(response);
        if (detail.includes("csrf")) {
            openGate("页面凭证已失效，请刷新页面（F5）后重试。");
        } else {
            openGate("令牌无效或已撤销，请重新粘贴访问令牌。");
        }
    }
    return response;
}

/* 只窥探错误体、不消费原响应：调用方仍能正常读取 body。 */
async function readErrorDetail(response) {
    try {
        const payload = await response.clone().json();
        return typeof payload?.detail === "string" ? payload.detail : "";
    } catch {
        return "";
    }
}

/* 把「输入访问令牌」的界面接上：节点全部可缺省，页面没放这块 UI 时静默跳过。 */
export function bindAuthGate(nodes, onUnlocked) {
    const { gate, form, input, error, clear } = nodes || {};
    if (!gate || !form || !input) return;

    const setMessage = (text) => {
        if (!error) return;
        error.textContent = text || "";
        error.hidden = !text;
    };

    /* "清除已存令牌"只在真的存过令牌时出现，避免一个点了没意义的按钮。 */
    const syncClear = () => {
        if (clear) clear.hidden = !getStoredToken();
    };

    openGate = (text) => {
        setMessage(text || "");
        syncClear();
        gate.hidden = false;
        input.focus();
    };

    form.addEventListener("submit", (event) => {
        event.preventDefault();
        const value = input.value.trim();
        if (!value) {
            setMessage("请先粘贴访问令牌。");
            input.focus();
            return;
        }
        storeToken(value);
        input.value = "";
        setMessage("");
        syncClear();
        gate.hidden = true;
        if (typeof onUnlocked === "function") onUnlocked();
    });

    if (clear) {
        clear.addEventListener("click", () => {
            forgetToken();
            openGate("令牌已清除，请重新粘贴。");
        });
    }
    syncClear();
}
