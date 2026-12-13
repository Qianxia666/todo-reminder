from __future__ import annotations

import itertools
import unittest
from unittest.mock import Mock, patch

from app.reminder import (
    WEBHOOK_TIMEOUT_SECONDS,
    ReminderService,
    WebhookDispatcher,
    WebhookRetryPolicy,
    retry_policy_for_claim,
)

HOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/test"


class FakeClock:
    """Monotonic stand-in so breaker windows can be exercised without waiting."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSleeper:
    """Records requested delays instead of actually blocking the test suite."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def _dispatcher(
    policy: WebhookRetryPolicy | None = None,
    *,
    results: list[tuple[bool, str]] | None = None,
    always: tuple[bool, str] = (False, "boom"),
    clock: FakeClock | None = None,
) -> tuple[WebhookDispatcher, Mock, FakeSleeper]:
    if results is None:
        sender = Mock(return_value=always)
    else:
        sender = Mock(side_effect=results)
    sleeper = FakeSleeper()
    dispatcher = WebhookDispatcher(
        policy or WebhookRetryPolicy(base_delay=5.0, factor=2.0, max_attempts=3),
        sender=sender,
        sleep=sleeper,
        clock=clock or FakeClock(),
    )
    return dispatcher, sender, sleeper


class BackoffSequenceTests(unittest.TestCase):
    """a) 退避必须是单调递增的指数序列，且被 max_delay 封顶。"""

    def test_delay_grows_geometrically(self) -> None:
        policy = WebhookRetryPolicy(base_delay=5.0, factor=2.0, max_attempts=5, max_delay=60.0)
        delays = [policy.delay_after(attempt) for attempt in range(1, 5)]

        self.assertEqual(delays, [5.0, 10.0, 20.0, 40.0])
        self.assertEqual(delays, sorted(delays))
        for previous, current in itertools.pairwise(delays):
            self.assertGreater(current, previous)

    def test_delay_is_capped_by_max_delay(self) -> None:
        policy = WebhookRetryPolicy(base_delay=5.0, factor=2.0, max_delay=15.0)
        self.assertEqual(policy.delay_after(3), 15.0)
        self.assertEqual(policy.delay_after(60), 15.0)

    def test_zero_base_delay_disables_backoff(self) -> None:
        policy = WebhookRetryPolicy(base_delay=0.0)
        self.assertEqual([policy.delay_after(i) for i in range(1, 5)], [0.0, 0.0, 0.0, 0.0])

    def test_absurd_attempt_index_cannot_raise_overflow_error(self) -> None:
        policy = WebhookRetryPolicy(base_delay=5.0, factor=2.0, max_delay=60.0)
        self.assertEqual(policy.delay_after(100_000), 60.0)

    def test_defaults_are_the_documented_conservative_values(self) -> None:
        policy = WebhookRetryPolicy()

        self.assertEqual(policy.base_delay, 5.0)
        self.assertEqual(policy.factor, 2.0)
        self.assertEqual(policy.max_attempts, 5)
        self.assertEqual(policy.quiet_window_seconds, 900.0)


class AttemptCapTests(unittest.TestCase):
    """c) 达到尝试上限后不再投递，失败只上报一次。"""

    def test_gives_up_after_max_attempts(self) -> None:
        dispatcher, sender, sleeper = _dispatcher(
            WebhookRetryPolicy(base_delay=1.0, max_attempts=3)
        )

        success, detail = dispatcher.deliver(HOOK, "message")

        self.assertFalse(success)
        self.assertEqual(detail, "boom")
        self.assertEqual(sender.call_count, 3)
        self.assertEqual(sleeper.delays, [1.0, 2.0])

    def test_success_stops_retrying_immediately(self) -> None:
        dispatcher, sender, sleeper = _dispatcher(
            results=[(False, "boom"), (True, "ok")],
            policy=WebhookRetryPolicy(base_delay=5.0, factor=2.0, max_attempts=5),
        )

        success, detail = dispatcher.deliver(HOOK, "message")

        self.assertTrue(success)
        self.assertEqual(detail, "ok")
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sleeper.delays, [5.0])

    def test_sleep_budget_stops_retries_before_the_attempt_cap(self) -> None:
        dispatcher, sender, sleeper = _dispatcher(
            WebhookRetryPolicy(base_delay=5.0, factor=2.0, max_attempts=5, budget_seconds=10.0)
        )

        success, _ = dispatcher.deliver(HOOK, "message")

        self.assertFalse(success)
        # 5s fits the 10s budget, the next 10s wait does not -> stop at 2 calls.
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sleeper.delays, [5.0])


class CircuitBreakerTests(unittest.TestCase):
    """d) 连续 N 次失败进入静默窗口，窗口内不投递，窗口过后恢复。"""

    def test_consecutive_failures_open_the_quiet_window(self) -> None:
        clock = FakeClock()
        dispatcher, sender, _ = _dispatcher(
            WebhookRetryPolicy(
                base_delay=0.0, max_attempts=1, failure_threshold=2, quiet_window_seconds=900.0
            ),
            clock=clock,
        )

        self.assertFalse(dispatcher.deliver(HOOK, "m1")[0])
        self.assertFalse(dispatcher.is_silenced())
        self.assertFalse(dispatcher.deliver(HOOK, "m2")[0])
        self.assertTrue(dispatcher.is_silenced())
        self.assertEqual(dispatcher.silenced_until, clock.now + 900.0)

        # Inside the window the transport must not be touched at all.
        success, detail = dispatcher.deliver(HOOK, "m3")
        self.assertFalse(success)
        self.assertIn("静默窗口", detail)
        self.assertEqual(sender.call_count, 2)

    def test_delivery_resumes_after_the_quiet_window(self) -> None:
        clock = FakeClock()
        dispatcher, sender, _ = _dispatcher(
            WebhookRetryPolicy(
                base_delay=0.0, max_attempts=1, failure_threshold=1, quiet_window_seconds=900.0
            ),
            results=[(False, "boom"), (True, "ok")],
            clock=clock,
        )

        self.assertFalse(dispatcher.deliver(HOOK, "m1")[0])
        self.assertTrue(dispatcher.is_silenced())

        clock.advance(899.0)
        self.assertTrue(dispatcher.is_silenced())
        self.assertFalse(dispatcher.deliver(HOOK, "m2")[0])
        self.assertEqual(sender.call_count, 1)

        clock.advance(1.0)
        self.assertFalse(dispatcher.is_silenced())
        success, detail = dispatcher.deliver(HOOK, "m3")
        self.assertTrue(success)
        self.assertEqual(detail, "ok")
        self.assertEqual(sender.call_count, 2)
        self.assertIsNone(dispatcher.silenced_until)

    def test_success_resets_the_consecutive_failure_counter(self) -> None:
        dispatcher, _, _ = _dispatcher(
            WebhookRetryPolicy(base_delay=0.0, max_attempts=1, failure_threshold=2),
            results=[(False, "boom"), (True, "ok"), (False, "boom")],
        )

        dispatcher.deliver(HOOK, "m1")
        dispatcher.deliver(HOOK, "m2")
        dispatcher.deliver(HOOK, "m3")

        self.assertFalse(dispatcher.is_silenced())


class ClaimWindowClampTests(unittest.TestCase):
    """重试总时长必须留在 claim 窗口内，否则会与下一轮重复投递。"""

    def test_default_claim_keeps_five_attempts_and_sixty_second_budget(self) -> None:
        policy = retry_policy_for_claim(90)

        self.assertEqual(policy.max_attempts, 5)
        self.assertEqual(policy.budget_seconds, 60.0)

    def test_tight_claim_shrinks_attempts_and_budget(self) -> None:
        claim_ttl = 10
        policy = retry_policy_for_claim(claim_ttl)

        self.assertEqual(policy.max_attempts, 1)
        # One 5s attempt plus at most one 4s wait still ends before the claim.
        self.assertEqual(policy.budget_seconds, 4.0)
        self.assertLess(
            policy.budget_seconds + policy.max_attempts * WEBHOOK_TIMEOUT_SECONDS, claim_ttl
        )

    def test_worst_case_delivery_fits_inside_the_claim(self) -> None:
        claim_ttl = 90
        policy = retry_policy_for_claim(claim_ttl)
        worst_case = policy.budget_seconds + policy.max_attempts * WEBHOOK_TIMEOUT_SECONDS

        self.assertLess(worst_case, claim_ttl)


class ReminderServiceRetryIntegrationTests(unittest.TestCase):
    def test_service_wires_a_claim_clamped_dispatcher_by_default(self) -> None:
        service = ReminderService()

        self.assertEqual(service.webhook_dispatcher.policy.max_attempts, 5)
        self.assertLessEqual(
            service.webhook_dispatcher.policy.budget_seconds,
            service.claim_ttl_seconds - WEBHOOK_TIMEOUT_SECONDS,
        )

    def test_exhausted_retries_release_the_claim_once(self) -> None:
        dispatcher, sender, _ = _dispatcher(WebhookRetryPolicy(base_delay=0.0, max_attempts=3))
        service = ReminderService(webhook_dispatcher=dispatcher)

        with (
            patch("app.reminder.database.claim_notification_with_token", return_value="token-1"),
            patch("app.reminder.database.release_notification_claim") as release,
            patch("app.reminder.database.complete_notification") as complete,
        ):
            result = service._send_task_notification(
                {"id": 1, "title": "t"}, "start", "2026-07-19T10:00:00+08:00", HOOK, "message"
            )

        self.assertFalse(result)
        self.assertEqual(sender.call_count, 3)
        release.assert_called_once_with(1, "start", "2026-07-19T10:00:00+08:00", "token-1")
        complete.assert_not_called()

    def test_worker_cycle_skips_everything_while_silenced(self) -> None:
        clock = FakeClock()
        dispatcher, sender, _ = _dispatcher(
            WebhookRetryPolicy(
                base_delay=0.0, max_attempts=1, failure_threshold=1, quiet_window_seconds=900.0
            ),
            clock=clock,
        )
        service = ReminderService(webhook_dispatcher=dispatcher)
        dispatcher.deliver(HOOK, "warm-up failure")  # opens the breaker
        sender.reset_mock()

        with (
            patch("app.reminder.database.get_settings", return_value={"webhook_url": HOOK}),
            patch("app.reminder.database.expire_stale_notifications", return_value=0) as expire,
            patch("app.reminder.database.list_tasks_for_reminders") as list_tasks,
        ):
            service.run_once()

        expire.assert_not_called()
        list_tasks.assert_not_called()
        sender.assert_not_called()
        self.assertTrue(dispatcher.is_silenced())

        clock.advance(901.0)
        with (
            patch("app.reminder.database.get_settings", return_value={"webhook_url": HOOK}),
            patch("app.reminder.database.expire_stale_notifications", return_value=0) as expire,
            patch("app.reminder.database.list_tasks_for_reminders", return_value=[]) as list_tasks,
        ):
            service.run_once()

        expire.assert_called_once()
        list_tasks.assert_called_once()


if __name__ == "__main__":
    unittest.main()
