from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from app.webhook_security import normalize_webhook_url


def _normalize(url: str, env: dict[str, str] | None = None) -> str:
    """Validate a webhook URL with an isolated environment."""
    with patch.dict(os.environ, env or {}, clear=True):
        return normalize_webhook_url(url, allow_blank=False)


def _assert_rejected(test: unittest.TestCase, url: str, env: dict[str, str] | None = None) -> str:
    with patch.dict(os.environ, env or {}, clear=True), test.assertRaises(ValueError) as ctx:
        normalize_webhook_url(url, allow_blank=False)
    return str(ctx.exception)


class DefaultHostTests(unittest.TestCase):
    def test_allows_feishu_official_host(self) -> None:
        url = "https://open.feishu.cn/open-apis/bot/v2/hook/abcdef"
        self.assertEqual(_normalize(url), url)

    def test_allows_larksuite_official_host(self) -> None:
        url = "https://open.larksuite.com/open-apis/bot/v2/hook/abcdef"
        self.assertEqual(_normalize(url), url)

    def test_rejects_feishu_host_with_wrong_path(self) -> None:
        message = _assert_rejected(self, "https://open.feishu.cn/foo")
        self.assertIn("路径", message)

    def test_rejects_plain_http_by_default(self) -> None:
        message = _assert_rejected(self, "http://open.feishu.cn/open-apis/bot/v2/hook/abc")
        self.assertIn("HTTPS", message)

    def test_rejects_credentials_embedded_in_url(self) -> None:
        message = _assert_rejected(self, "https://u:p@open.feishu.cn/open-apis/bot/v2/hook/abc")
        self.assertIn("用户名", message)


class SsrfGuardTests(unittest.TestCase):
    """The host allow-list must not become an SSRF pivot for internal addresses."""

    def test_rejects_loopback_without_whitelist(self) -> None:
        _assert_rejected(self, "https://127.0.0.1/hook")

    def test_rejects_loopback_even_when_explicitly_whitelisted(self) -> None:
        message = _assert_rejected(
            self,
            "https://127.0.0.1/hook",
            {"TODO_ALLOWED_WEBHOOK_HOSTS": "127.0.0.1"},
        )
        self.assertIn("内网", message)

    def test_rejects_cloud_metadata_link_local_address(self) -> None:
        message = _assert_rejected(
            self,
            "https://169.254.169.254/latest/meta-data",
            {"TODO_ALLOWED_WEBHOOK_HOSTS": "169.254.169.254"},
        )
        self.assertIn("内网", message)

    def test_rejects_private_10_slash_8_address(self) -> None:
        _assert_rejected(
            self,
            "https://10.1.2.3/hook",
            {"TODO_ALLOWED_WEBHOOK_HOSTS": "10.1.2.3"},
        )

    def test_rejects_ipv6_loopback_literal(self) -> None:
        _assert_rejected(
            self,
            "https://[::1]/hook",
            {"TODO_ALLOWED_WEBHOOK_HOSTS": "::1"},
        )

    def test_allows_private_address_when_operator_opts_in(self) -> None:
        url = "https://127.0.0.1/hook"
        normalized = _normalize(
            url,
            {
                "TODO_ALLOWED_WEBHOOK_HOSTS": "127.0.0.1",
                "TODO_ALLOW_PRIVATE_WEBHOOK_HOSTS": "1",
            },
        )
        self.assertEqual(normalized, url)

    def test_allows_public_ip_literal_when_whitelisted(self) -> None:
        url = "https://8.8.8.8/hook"
        self.assertEqual(_normalize(url, {"TODO_ALLOWED_WEBHOOK_HOSTS": "8.8.8.8"}), url)

    def test_rejects_host_outside_allowlist(self) -> None:
        message = _assert_rejected(self, "https://example.com/hook")
        self.assertIn("允许列表", message)


if __name__ == "__main__":
    unittest.main()
