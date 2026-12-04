"""Tests for the MiniMax client in fetch_papers.py. The HTTP layer and the
clock are replaced so rate-limit handling runs without waiting."""
import json
import os
import socket
import sys
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import fetch_papers as fp  # noqa: E402


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, seconds)


class FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code):
    return urllib.error.HTTPError("https://api.minimaxi.com/v1/chat/completions", code, "error", None, None)


def ok_body(content="hello", finish="stop", usage=None, status_code=0):
    body = {"base_resp": {"status_code": status_code, "status_msg": "msg"},
            "choices": [{"finish_reason": finish, "message": {"content": content}}]}
    if usage:
        body["usage"] = usage
    return body


class CallMinimaxTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patches = [
            mock.patch.object(fp.time, "time", self.clock.time),
            mock.patch.object(fp.time, "sleep", self.clock.sleep),
            mock.patch.dict(os.environ, {"MINIMAX_API_KEY": "test-key"}),
            mock.patch.object(fp, "MINIMAX_STATS", {}),
            mock.patch.object(fp, "_MINIMAX_THROTTLE_UNTIL", 0.0),
            mock.patch.object(fp, "_MINIMAX_NEXT_START", 0.0),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, outcomes, **kwargs):
        """Run call_minimax against a list of outcomes, each either an
        exception (raised) or a response body (returned)."""
        self.urlopen = mock.patch.object(fp.urllib.request, "urlopen", side_effect=[
            outcome if isinstance(outcome, BaseException) else FakeResponse(outcome)
            for outcome in outcomes]).start()
        self.addCleanup(mock.patch.stopall)
        with mock.patch.object(fp.urllib.request, "urlopen", self.urlopen):
            return fp.call_minimax("prompt", "system", **kwargs)

    def stat(self, key):
        return fp.MINIMAX_STATS.get(key, 0)

    def test_success_records_usage_finish_reason_and_request(self):
        usage = {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}
        result = self.call([ok_body('{"ok":true}', usage=usage)], max_tokens=4321, timeout=123, temperature=0.2)
        self.assertEqual(result, '{"ok":true}')
        request = self.urlopen.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual((payload["max_tokens"], payload["temperature"]), (4321, 0.2))
        self.assertEqual(self.urlopen.call_args.kwargs["timeout"], 123)
        self.assertEqual((self.stat("calls"), self.stat("ok")), (1, 1))
        self.assertEqual((self.stat("prompt_tokens"), self.stat("completion_tokens")), (120, 30))
        self.assertEqual(self.stat("finish:stop"), 1)

    def test_default_request_keeps_previous_behavior(self):
        self.call([ok_body()])
        payload = json.loads(self.urlopen.call_args.args[0].data)
        self.assertEqual((payload["temperature"], payload["max_tokens"]), (0.7, 500))
        self.assertEqual(self.urlopen.call_args.kwargs["timeout"], 90)

    def test_throttle_wait_does_not_consume_attempts(self):
        fp._MINIMAX_THROTTLE_UNTIL = self.clock.now + 100
        self.assertIsNone(self.call([http_error(429), http_error(429)]))
        self.assertEqual(self.urlopen.call_count, 2)
        self.assertEqual(self.stat("error:http-429"), 2)
        self.assertGreaterEqual(self.stat("throttle_waits"), 2)

    def test_rate_limit_then_success(self):
        result = self.call([http_error(429), ok_body("recovered")])
        self.assertEqual(result, "recovered")
        self.assertEqual((self.stat("error:http-429"), self.stat("ok")), (1, 1))
        self.assertGreater(fp._MINIMAX_THROTTLE_UNTIL, self.clock.now - 1)

    def test_client_error_is_not_retried(self):
        self.assertIsNone(self.call([http_error(400)]))
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertEqual(self.stat("error:http-4xx"), 1)

    def test_server_error_is_retried(self):
        self.assertEqual(self.call([http_error(503), ok_body("back")]), "back")
        self.assertEqual(self.stat("error:http-5xx"), 1)

    def test_api_error_status(self):
        self.assertIsNone(self.call([ok_body(status_code=1002)]))
        self.assertEqual(self.stat("error:api-1002"), 1)

    def test_empty_content_is_a_failure(self):
        for content in ("", "   ", None, [{"type": "image"}]):
            with self.subTest(content=content):
                fp.MINIMAX_STATS.clear()
                self.assertIsNone(self.call([ok_body(content)]))
                self.assertEqual(self.stat("error:empty-content"), 1)

    def test_truncated_output_is_still_returned_and_counted(self):
        self.assertEqual(self.call([ok_body('{"a": 1', finish="length")]), '{"a": 1')
        self.assertEqual(self.stat("finish:length"), 1)

    def test_timeout_and_network_errors_are_retried_and_categorized(self):
        wrapped_timeout = urllib.error.URLError(socket.timeout("timed out"))
        refused = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        for outcome, category in ((TimeoutError("timed out"), "timeout"),
                                  (wrapped_timeout, "timeout"), (refused, "network")):
            with self.subTest(outcome=outcome):
                fp.MINIMAX_STATS.clear()
                self.assertEqual(self.call([outcome, ok_body("second")]), "second")
                self.assertEqual(self.stat(f"error:{category}"), 1)

    def test_malformed_json_body_is_retried_then_reported(self):
        broken = FakeResponse({})
        broken._body = b"<html>bad gateway</html>"
        with mock.patch.object(fp.urllib.request, "urlopen", side_effect=[broken, broken]) as urlopen:
            self.assertIsNone(fp.call_minimax("prompt", "system"))
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(self.stat("error:bad-json"), 2)

    def test_missing_api_key(self):
        with mock.patch.dict(os.environ, {"MINIMAX_API_KEY": ""}):
            with mock.patch.object(fp.urllib.request, "urlopen") as urlopen:
                self.assertIsNone(fp.call_minimax("prompt", "system"))
        urlopen.assert_not_called()
        self.assertEqual(self.stat("error:no-key"), 1)

    def test_requests_are_paced(self):
        self.call([ok_body()], max_retries=1)
        after_first = self.clock.now
        self.call([ok_body()], max_retries=1)
        self.assertEqual(self.urlopen.call_count, 1)
        self.assertGreaterEqual(self.clock.now - after_first, fp.MINIMAX_MIN_INTERVAL)

    def test_stats_snapshot_is_a_copy(self):
        self.call([ok_body()])
        snapshot = fp.minimax_stats_snapshot()
        snapshot["ok"] = 99
        self.assertEqual(fp.MINIMAX_STATS["ok"], 1)


if __name__ == "__main__":
    unittest.main()
