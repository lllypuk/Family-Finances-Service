"""Bounded post-rollout health polling: sanitized classification, virtual time."""

import contextlib
import http.client
import io
import json
import socket
import ssl
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import importlib.util

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("delivery_health", ROOT / "deploy/ci/deploy-stage.py")
DELIVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DELIVERY)


class Response(io.BytesIO):
    """urlopen-подобный ответ с кодом и final URL."""

    def __init__(self, body=b"", status=200, url="https://ffs.synthetic.invalid/health"):
        super().__init__(body)
        self.status = status
        self.url = url

    def geturl(self):
        return self.url


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def ok(body=b'{"setup_complete":true,"version":"v1.2.3"}'):
    return Response(body)


class HealthPollingTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        patcher_time = mock.patch.object(DELIVERY.time, "monotonic", self.clock.monotonic)
        patcher_sleep = mock.patch.object(DELIVERY.time, "sleep", self.clock.sleep)
        patcher_time.start()
        patcher_sleep.start()
        self.addCleanup(patcher_time.stop)
        self.addCleanup(patcher_sleep.stop)

    def poll(self, effects, budget=None):
        if budget is not None:
            entered = mock.patch.object(DELIVERY, "HEALTH_BUDGET_SECONDS", budget)
            entered.start()
            self.addCleanup(entered.stop)
        queue = list(effects)

        def fresh(*args, **kwargs):
            if not queue:
                raise AssertionError("urlopen вызван чаще, чем заготовлено ответов")
            # Последний элемент повторяется до дедлайна, как реальный сервис.
            item = queue[0]
            if len(queue) > 1:
                queue.pop(0)
            if callable(item):
                # Фабрика: свежий объект с сохранением кастомного поведения.
                return item()
            if isinstance(item, BaseException):
                raise item
            # Ответы не переиспользуются: закрытое тело второй раз не читается.
            if isinstance(item, Response):
                return Response(item.getvalue(), item.status, item.geturl())
            if isinstance(item, io.BytesIO):
                return Response(item.getvalue())
            return item

        with mock.patch.object(DELIVERY.urllib.request, "urlopen", side_effect=fresh):
            return DELIVERY.await_public_health("https://ffs.synthetic.invalid/health", "v1.2.3")

    def test_stale_then_fresh_passes_with_attempts(self):
        stale = Response(b'{"setup_complete":true,"version":"v0.9.9"}')
        result = self.poll([stale, ok()])
        self.assertEqual(result.attempts, 2)
        self.assertTrue(result.ok)

    def test_permanent_wrong_version_fails_identity_at_deadline(self):
        stale = Response(b'{"setup_complete":true,"version":"v0.9.9"}')
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([stale] * 200)
        self.assertEqual(raised.exception.last_class, "identity")
        self.assertGreaterEqual(raised.exception.attempts, 2)

    def test_permanent_setup_false_and_string_true_fail_identity(self):
        for body in (b'{"setup_complete":false,"version":"v1.2.3"}',
                     b'{"setup_complete":"true","version":"v1.2.3"}'):
            with self.assertRaises(DELIVERY.HealthCheckError) as raised:
                self.poll([Response(body)] * 200)
            self.assertEqual(raised.exception.last_class, "identity")

    def test_transient_transport_then_success(self):
        refused = urllib.error.URLError(ConnectionRefusedError(111))
        sink = io.StringIO()
        with contextlib.redirect_stderr(sink):
            result = self.poll([refused, ok()])
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)
        lines = sink.getvalue().splitlines()
        self.assertTrue(any("attempt=1 class=transport" in line and "action=retry" in line for line in lines))
        self.assertTrue(any("attempt=2 class=ok" in line and "action=success" in line for line in lines))

    def test_read_phase_disconnect_retried(self):
        class Cut(Response):
            def read(self, *args):
                raise http.client.RemoteDisconnected("peer closed")

        result = self.poll([lambda: Cut(b"partial"), ok()])
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 2)

    def test_http_error_matrix(self):
        retriable = [502, 503, 500, 504, 429, 408]
        effects = [urllib.error.HTTPError("synthetic", code, "status", {}, io.BytesIO(b"")) for code in retriable]
        result = self.poll(effects + [ok()])
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, len(retriable) + 1)

    def test_permanent_http_fails_fast(self):
        for code in (401, 403, 404, 405, 501, 505):
            with self.assertRaises(DELIVERY.HealthCheckError) as raised:
                self.poll([urllib.error.HTTPError("synthetic", code, "status", {}, io.BytesIO(b""))] * 5)
            self.assertEqual(raised.exception.last_class, "http:%d" % code)
            self.assertEqual(raised.exception.attempts, 1)

    def test_tls_cert_error_fails_fast(self):
        cert = ssl.SSLCertVerificationError("certificate verify failed")
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([urllib.error.URLError(cert)] * 5)
        self.assertEqual(raised.exception.last_class, "tls")
        self.assertEqual(raised.exception.attempts, 1)

    def test_ssl_eof_is_transient(self):
        eof = urllib.error.URLError(ssl.SSLEOFError("EOF"))
        result = self.poll([eof, ok()])
        self.assertTrue(result.ok)

    def test_non200_success_codes_fail_closed(self):
        # urlopen не поднимает HTTPError на 201/202: корректный JSON с чужим
        # кодом не должен проходить; только 200 — успех.
        for code in (201, 202, 204):
            with self.assertRaises(DELIVERY.HealthCheckError) as raised:
                self.poll([lambda c=code: Response(b'{"setup_complete":true,"version":"v1.2.3"}', status=c)] * 5)
            self.assertEqual(raised.exception.last_class, "http:%d" % code)
            self.assertEqual(raised.exception.attempts, 1)

    def test_truncated_content_length_is_transport_retry(self):
        class Short(Response):
            def __init__(self):
                super().__init__(b'{"setup_complete":true,"version":"v1.2.3"}')
                self.headers = {"Content-Length": str(self.__class__.FULL)}

        Short.FULL = 2 * len(b'{"setup_complete":true,"version":"v1.2.3"}')
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([lambda: Short()] * 20)
        self.assertEqual(raised.exception.last_class, "transport")

    def test_json_garbage_retried_then_success(self):
        result = self.poll([Response(b"not json"), ok()])
        self.assertTrue(result.ok)

    def test_oversize_read_fails_json(self):
        big = Response(b"x" * (DELIVERY.HEALTH_MAX_READ + 1))
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([big] * 50)
        self.assertEqual(raised.exception.last_class, "json")

    def test_budget_exhaustion_keeps_last_class_and_elapsed(self):
        refused = urllib.error.URLError(ConnectionResetError(104))
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([refused] * 500)
        # Дедлайн вышел: последний содержательный класс сохранён, elapsed — бюджет.
        self.assertEqual(raised.exception.last_class, "transport")
        self.assertGreaterEqual(raised.exception.elapsed, DELIVERY.HEALTH_BUDGET_SECONDS)
        self.assertIn("elapsed_s=", str(raised.exception))

    def test_unknown_oserror_is_transport_unknown_and_red(self):
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([urllib.error.URLError(OSError("weird"))] * 3)
        self.assertEqual(raised.exception.last_class, "transport_unknown")

    def test_redirect_to_other_url_never_passes(self):
        elsewhere = Response(b'{"setup_complete":true,"version":"v1.2.3"}',
                             url="https://evil.synthetic.invalid/health")
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([elsewhere] * 10)
        self.assertIn(raised.exception.last_class, ("identity", "redirect"))

    def test_timeout_shrinks_with_remaining_and_never_zero(self):
        seen = []

        def record(url, **kwargs):
            seen.append(kwargs["timeout"])
            return ok()

        with mock.patch.object(DELIVERY.urllib.request, "urlopen", side_effect=record), \
                mock.patch.object(DELIVERY, "HEALTH_BUDGET_SECONDS", 0.5), \
                mock.patch.object(DELIVERY, "HEALTH_BACKOFF_SECONDS", 0.0):
            DELIVERY.await_public_health("https://ffs.synthetic.invalid/health", "v1.2.3")
        self.assertAlmostEqual(seen[0], 0.5, places=6)
        self.assertTrue(all(0 < t <= DELIVERY.HEALTH_REQUEST_TIMEOUT for t in seen))

    def test_late_valid_after_deadline_is_red(self):
        def slow_success(url, **kwargs):
            self.clock.now = DELIVERY.HEALTH_BUDGET_SECONDS + 5
            return ok()

        with mock.patch.object(DELIVERY, "HEALTH_BUDGET_SECONDS", 1.0):
            with self.assertRaises(DELIVERY.HealthCheckError) as raised:
                with mock.patch.object(DELIVERY.urllib.request, "urlopen", side_effect=slow_success):
                    DELIVERY.await_public_health("https://ffs.synthetic.invalid/health", "v1.2.3")
        self.assertEqual(raised.exception.last_class, "budget")

    def test_diagnostics_sanitized(self):
        stale = Response(b'{"setup_complete":true,"version":"v0.9.9","secret":"top"}')
        with self.assertRaises(DELIVERY.HealthCheckError) as raised:
            self.poll([stale] * 10)
        text = str(raised.exception)
        self.assertNotIn("synthetic.invalid", text)
        self.assertNotIn("top", text)
        self.assertNotIn("https://", text)
        self.assertIn("identity", text)


class HealthInDeliveryTest(unittest.TestCase):
    """Сквозная deliver(): повторы health не запускают второй apply/rollout."""

    def setUp(self):
        ROOT = Path(__file__).resolve().parents[3]
        self.config_path = Path(__file__).parent / "synthetic.json"
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        kubeconfig = Path(self.tmp.name) / "kubeconfig"
        kubeconfig.write_text("{}")
        config = json.loads((ROOT / "k8s/tests/synthetic.json").read_text())
        config["restore_verified"] = True
        config["source_writers_fenced"] = True
        self.config_file = Path(self.tmp.name) / "config.json"
        self.config_file.write_text(json.dumps(config))
        self.env = dict(
            CI_COMMIT_REF_PROTECTED="true", CI_COMMIT_TAG="v1.2.3", CI_PIPELINE_SOURCE="push",
            FFS_STAGE_RESTORE_COMPLETE="true", CI_COMMIT_SHA=config["source_sha"],
            SOURCE_SHA=config["source_sha"], APP_SOURCE_SHA=config["source_sha"],
            BACKUP_SOURCE_SHA=config["source_sha"], RELEASE_VERSION="v1.2.3",
            APP_IMAGE=config["app_image"], BACKUP_IMAGE=config["backup_image"],
            APP_DIGEST="sha256:" + "1" * 64, BACKUP_DIGEST="sha256:" + "2" * 64,
            KUBECONFIG=str(kubeconfig), FFS_STAGE_CONFIG=str(self.config_file))

    def test_retries_do_not_repeat_apply_or_rollout(self):
        rendered = DELIVERY.RENDER.render(json.loads(self.config_file.read_text()), "normal")
        calls = []

        def run(args, **kwargs):
            calls.append(args)

        clock = Clock()
        refused = urllib.error.URLError(ConnectionRefusedError(111))
        with mock.patch.object(DELIVERY.RENDER, "render", return_value=rendered), \
                mock.patch.object(DELIVERY.subprocess, "run", side_effect=run), \
                mock.patch.object(DELIVERY.time, "monotonic", clock.monotonic), \
                mock.patch.object(DELIVERY.time, "sleep", clock.sleep), \
                mock.patch.object(DELIVERY.urllib.request, "urlopen",
                                  side_effect=[refused, Response(b'{"setup_complete":true,"version":"v1.2.3"}')]):
            DELIVERY.deliver(self.env)
        self.assertEqual(len(calls), 2)
        self.assertEqual([c[0] for c in calls], ["kubectl", "kubectl"])


if __name__ == "__main__":
    unittest.main()
