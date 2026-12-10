import errno
import socket
import unittest
from random import Random
from unittest.mock import Mock, patch

import httpx2

from wippen.core.messages import RetryableModelError
from wippen.core.retries import retry_delay, wait_for_retry
from wippen.providers.retries import transport_retry


class RetryTests(unittest.TestCase):
    def test_default_http_transport_keeps_wrapped_socket_codes(self):
        errors = (
            (ConnectionRefusedError(errno.ECONNREFUSED, "ignored"), errno.errorcode[errno.ECONNREFUSED]),
            (socket.gaierror(socket.EAI_NONAME, "ignored"), "EAI_NONAME"),
        )
        for os_error, expected in errors:
            with self.subTest(code=expected):
                with (
                    patch("socket.create_connection", side_effect=os_error),
                    httpx2.Client(trust_env=False) as client,
                    self.assertRaises(httpx2.ConnectError) as raised,
                ):
                    client.get("http://fixture.test")
                failure = transport_retry(raised.exception, timeout=False)
                self.assertEqual(failure.transport_cause, {"exception": "ConnectError", "os_error": expected})

    def test_seeded_backoff_is_bounded_by_retry_after_and_the_wait_cap(self):
        with patch("wippen.core.retries.uniform", side_effect=Random(275).uniform):
            for attempt, minimum, maximum in ((1, 1, 1.25), (2, 2, 2.5), (3, 4, 5), (4, 8, 9)):
                plain = RetryableModelError("server_error", "fixture")
                delays = {retry_delay(plain, attempt) for _ in range(8)}
                self.assertEqual(len(delays), 8)
                self.assertTrue(all(minimum <= value <= maximum for value in delays))
            near_cap = RetryableModelError("rate_limit", "fixture", 119.8)
            self.assertTrue(119.8 <= retry_delay(near_cap, 1) <= 120.0)
            self.assertIsNone(retry_delay(near_cap, 5))
            self.assertIsNone(retry_delay(RetryableModelError("rate_limit", "fixture", 121), 1))

    def test_interruption_logs_elapsed_wait_and_marks_the_retry_as_interrupted(self):
        log = Mock()
        with (
            patch("wippen.core.retries.monotonic", side_effect=[0.0, 0.0, 0.1]),
            patch("wippen.core.retries.sleep") as sleep,
            self.assertRaises(KeyboardInterrupt),
        ):
            checks = iter((False, True))
            wait_for_retry(3.0, lambda: next(checks), log, operation="token_count",
                           turn=1, attempt=2, error_class="rate_limit")
        sleep.assert_called_once_with(0.1)
        log.append.assert_called_once_with("context.retry", operation="token_count", turn=1, attempt=2,
                                           error_class="rate_limit", delay_seconds=0.1, interrupted=True)

    def test_already_cancelled_does_not_log_or_wait_for_a_retry(self):
        log = Mock()
        with patch("wippen.core.retries.sleep") as sleep, self.assertRaises(KeyboardInterrupt):
            wait_for_retry(3.0, lambda: True, log, turn=1, attempt=2, error_class="rate_limit")
        sleep.assert_not_called()
        log.append.assert_not_called()
