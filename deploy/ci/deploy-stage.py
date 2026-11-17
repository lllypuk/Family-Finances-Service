#!/usr/bin/env python3
"""Protected release delivery only, after DevOps has accepted the first restore."""

import errno
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http.client import IncompleteRead, RemoteDisconnected


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("render", ROOT / "k8s/render.py")
RENDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RENDER)


# Bounded post-rollout health polling (Root scope, T0060): классифицированные
# повторы без raw-данных в логе; успех — только точная версия и setup_complete true.
HEALTH_BUDGET_SECONDS = 90.0
HEALTH_REQUEST_TIMEOUT = 20.0
HEALTH_BACKOFF_SECONDS = 2.0
HEALTH_MAX_READ = 64 * 1024
HEALTH_RETRY_HTTP = frozenset((408, 429, 500, 502, 503, 504))
HEALTH_RETRY_ERRNO = frozenset((errno.ECONNREFUSED, errno.ECONNRESET, errno.ECONNABORTED,
                                errno.ENETUNREACH, errno.EHOSTUNREACH))


class HealthCheckError(ValueError):
    """Sanitized итог опроса: классы и счётчики, без URL/тела/секретов."""

    def __init__(self, last_class, attempts, elapsed):
        self.last_class = last_class
        self.attempts = attempts
        self.elapsed = elapsed
        super().__init__("ffs public health failed: class=%s attempts=%d elapsed_s=%.1f"
                         % (last_class, attempts, elapsed))


class HealthResult:
    def __init__(self, attempts):
        self.attempts = attempts
        self.ok = True


def _classify(exc):
    if isinstance(exc, urllib.error.HTTPError):
        exc.close()
        return "http:%d" % exc.code, exc.code in HEALTH_RETRY_HTTP
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            return "tls", False
        if isinstance(reason, ssl.SSLEOFError):
            return "tls_transient", True
        if isinstance(reason, ssl.SSLError):
            return "tls", False
        if isinstance(reason, socket.gaierror):
            return "transport", reason.errno == socket.EAI_AGAIN
        if isinstance(reason, TimeoutError):
            return "timeout", True
        if isinstance(reason, (RemoteDisconnected, IncompleteRead)):
            return "transport", True
        if isinstance(reason, ConnectionError):
            return "transport", True
        if isinstance(reason, OSError):
            return ("transport", reason.errno in HEALTH_RETRY_ERRNO) if reason.errno else ("transport_unknown", False)
        return "transport_unknown", False
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "tls", False
    if isinstance(exc, ssl.SSLEOFError):
        return "tls_transient", True
    if isinstance(exc, ssl.SSLError):
        return "tls", False
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout", True
    if isinstance(exc, (RemoteDisconnected, IncompleteRead)):
        return "transport", True
    if isinstance(exc, ConnectionError):
        return "transport", True
    if isinstance(exc, OSError):
        return ("transport", exc.errno in HEALTH_RETRY_ERRNO) if exc.errno else ("transport_unknown", False)
    if isinstance(exc, ValueError):
        # read/parse закрытого или битого тела ответа после успешного urlopen.
        return "json", True
    return "unknown", False


def _read_health(response, expected_url, expected_version):
    final_url = getattr(response, "geturl", lambda: expected_url)()
    status = getattr(response, "getcode", lambda: getattr(response, "status", None))()
    try:
        if final_url != expected_url:
            return "redirect", False
        if status != 200:
            # urlopen поднимает HTTPError только для 4xx/5xx; прочие 2xx/3xx —
            # не договорённый успех зонда: fail closed с sanitized кодом.
            return "http:%s" % status, False
        raw = response.read(HEALTH_MAX_READ + 1)
        length = getattr(response, "headers", {}).get("Content-Length") if getattr(response, "headers", None) else None
        if length is not None and len(raw) < int(length):
            # Обрыв соединения до конца заявленного тела — не успех.
            return "transport", True
        if len(raw) > HEALTH_MAX_READ:
            return "json", True
        health = json.loads(raw)
        ok_identity = health["version"] == expected_version and health["setup_complete"] is True
        if ok_identity:
            return None, True
        return "identity", True
    except (ValueError, KeyError, TypeError):
        return "json", True
    finally:
        response.close()


def await_public_health(url, expected_version):
    """Опрос public /health до точного совпадения версии и setup_complete."""
    deadline = time.monotonic() + HEALTH_BUDGET_SECONDS
    started = time.monotonic()
    attempts = 0
    last_class = "budget"
    retriable = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempts += 1
        last_class = "budget"
        try:
            response = urllib.request.urlopen(url, timeout=min(HEALTH_REQUEST_TIMEOUT, remaining))
            klass, retriable = _read_health(response, url, expected_version)
        except Exception as exc:  # классифицируем всё; текст исключения не печатаем
            klass, retriable = _classify(exc)
        if klass is None:
            if time.monotonic() <= deadline:
                print("ffs health attempt=%d class=ok elapsed_s=%.1f action=success"
                      % (attempts, time.monotonic() - started), file=sys.stderr)
                return HealthResult(attempts)
            klass = "budget"
        last_class = klass
        print("ffs health attempt=%d class=%s elapsed_s=%.1f action=%s"
              % (attempts, klass, time.monotonic() - started, "retry" if retriable else "stop"),
              file=sys.stderr)
        if not retriable:
            break
        pause = min(HEALTH_BACKOFF_SECONDS, max(0.0, deadline - time.monotonic()))
        if pause > 0:
            time.sleep(pause)
    raise HealthCheckError(last_class, attempts, time.monotonic() - started)


def prepare(env):
    """Validate all inputs before any call that can access a cluster."""
    RENDER.require(env.get("CI_COMMIT_REF_PROTECTED") == "true"
                   and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", env.get("CI_COMMIT_TAG", ""))
                   and env.get("CI_PIPELINE_SOURCE") == "push"
                   and env.get("FFS_STAGE_RESTORE_COMPLETE") == "true",
                   "protected server tag and accepted first restore required")
    sha = env["CI_COMMIT_SHA"]
    RENDER.require(re.fullmatch(RENDER.SHA, sha)
                   and all(env[key] == sha for key in ("SOURCE_SHA", "APP_SOURCE_SHA", "BACKUP_SOURCE_SHA"))
                   and env["RELEASE_VERSION"] == env["CI_COMMIT_TAG"], "release identity mismatch")
    for role in ("APP", "BACKUP"):
        RENDER.require(re.fullmatch(RENDER.IMAGE, env[role + "_IMAGE"])
                       and env[role + "_IMAGE"].split("@")[1] == env[role + "_DIGEST"],
                       "release digest mismatch")
    RENDER.require(Path(env["KUBECONFIG"]).is_file(), "file-type scoped KUBECONFIG required")
    # This file is the DevOps-supplied nonsecret preflight config. Image identity
    # is replaced only by this pipeline's successful publishing artifact.
    config = json.loads(Path(env["FFS_STAGE_CONFIG"]).read_text())
    config.update(source_sha=sha, app_source_sha=sha, backup_source_sha=sha,
                  app_image=env["APP_IMAGE"], backup_image=env["BACKUP_IMAGE"])
    RENDER.validate(config, "normal")
    return config


def deliver(env):
    config = prepare(env)
    rendered = RENDER.render(config, "normal")
    # Re-check the complete apply set, including absence of Secrets/RBAC, before
    # creating a client. The bootstrap and first restore are separate operations.
    RENDER.check(list(RENDER.yaml.safe_load_all(rendered)), config, "normal")
    kubectl = ["kubectl", "--kubeconfig", env["KUBECONFIG"], "--namespace", "ffs"]
    with tempfile.TemporaryDirectory(prefix="ffs-delivery-") as directory:
        manifests = Path(directory) / "normal.yaml"
        manifests.write_text(rendered)
        subprocess.run(kubectl + ["apply", "-f", str(manifests)], check=True, timeout=120)
        subprocess.run(kubectl + ["rollout", "status", "deployment/ffs", "--timeout=180s"],
                       check=True, timeout=200)
    # Held inside the same CI resource_group as apply/rollout. A 200 with an
    # uninitialised DB or an old binary is not a successful stage delivery.
    await_public_health("https://" + config["host"] + "/health", env["RELEASE_VERSION"])


def main():
    try:
        deliver(os.environ)
    except HealthCheckError as health:
        print(health, file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("FFS stage delivery refused or failed; inspect CI rollout status", file=sys.stderr)
        return 1
    print("FFS stage rollout and public health verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
