"""前端鉴权契约：/api/* 必须经 static/api_client.js，令牌只进 sessionStorage。

这些断言锁的是"接错线"的风险 —— 页面里少一个 gate 节点、漏改一处 fetch，
后端中间件再正确，用户的页面也只会毫无提示地停在空列表上。
"""

from __future__ import annotations

import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

GATE_IDS = (
    'id="auth-gate"',
    'id="auth-gate-title"',
    'id="auth-gate-form"',
    'id="auth-gate-token"',
    'id="auth-gate-error"',
    'id="auth-gate-clear"',
)


class FrontendAuthClientTests(unittest.TestCase):
    def test_pages_ship_the_auth_gate_markup(self) -> None:
        for name in ("index.html", "tasks.html"):
            text = (STATIC_DIR / name).read_text(encoding="utf-8")
            with self.subTest(page=name):
                for marker in GATE_IDS:
                    self.assertIn(marker, text)
                # gate 默认隐藏，只有 apiFetch 收到 401 才展开；不得用 style 属性隐藏
                self.assertRegex(text, r'<section id="auth-gate"[^>]*\bhidden\b')
                self.assertIn('id="auth-gate-error"', text)
                self.assertRegex(text, r'id="auth-gate-error"[^>]*role="alert"')
                self.assertRegex(text, r'id="auth-gate-token"[^>]*type="password"')

    def test_pages_load_the_scripts_as_modules(self) -> None:
        """import 语句要求 type="module"，否则 api_client.js 的导出无法被引用。"""
        for name, script in (("index.html", "app.js"), ("tasks.html", "tasks.js")):
            text = (STATIC_DIR / name).read_text(encoding="utf-8")
            with self.subTest(page=name):
                self.assertRegex(
                    text,
                    rf'<script src="/static/{script}" type="module"></script>',
                )

    def test_api_pages_never_call_fetch_directly(self) -> None:
        """直连 fetch 会绕过 CSRF 头与 401 提示，等于给鉴权开了个后门。"""
        for name in ("app.js", "tasks.js"):
            text = (STATIC_DIR / name).read_text(encoding="utf-8")
            with self.subTest(script=name):
                self.assertNotIn("fetch(", text)
                self.assertIn('from "./api_client.js"', text)
                self.assertIn("apiFetch(", text)
                self.assertIn("bindAuthGate(", text)

    def test_client_uses_the_documented_nonce_and_storage(self) -> None:
        text = (STATIC_DIR / "api_client.js").read_text(encoding="utf-8")
        self.assertIn('const CSRF_COOKIE = "todo_csrf";', text)
        self.assertIn('const CSRF_HEADER = "X-CSRF-Token";', text)
        self.assertIn("headers.set(CSRF_HEADER, nonce)", text)
        self.assertIn("sessionStorage", text)
        # 令牌不落 localStorage：XSS 一次读取就能长期复用的风险必须避免。
        # 用「属性访问」判断而不是裸词，因为注释里可以提到这个名字。
        self.assertNotRegex(text, r"\blocalStorage\s*[.[]")
        # 401（没带凭证）与 403（凭证不对 / CSRF 不匹配 / 跨站）都要把输入框顶出来，
        # 否则用户点了解锁却看到「什么都没发生」。
        self.assertIn("response.status === 401", text)
        self.assertIn("response.status === 403", text)
        # "清除已存令牌"只在真的存过令牌时出现，避免点了没意义的按钮
        self.assertIn("clear.hidden = !getStoredToken();", text)

    def test_gate_hides_with_the_hidden_attribute_only(self) -> None:
        text = (STATIC_DIR / "api_client.js").read_text(encoding="utf-8")
        self.assertNotIn(".style.", text)
        self.assertIn("gate.hidden = false;", text)
        self.assertIn("gate.hidden = true;", text)


if __name__ == "__main__":
    unittest.main()
