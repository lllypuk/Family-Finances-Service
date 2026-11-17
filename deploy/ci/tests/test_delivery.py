"""Offline delivery contracts; never connect to GitLab, a registry or a cluster."""

import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[3]
CI = yaml.safe_load((ROOT / ".gitlab-ci.yml").read_text())
SPEC = importlib.util.spec_from_file_location("delivery", ROOT / "deploy/ci/deploy-stage.py")
DELIVERY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DELIVERY)


def merge(left, right):
    result = copy.deepcopy(left)
    for key, value in right.items():
        result[key] = merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else value
    return result


def job(name):
    value = CI[name]
    result = {}
    parents = value.get("extends", [])
    for parent in [parents] if isinstance(parents, str) else parents:
        result = merge(result, job(parent))
    return merge(result, value)


def condition(expression, env):
    # Deliberately only the operators used by this pipeline; unknown syntax fails
    # the test rather than being interpreted as an eligible delivery pipeline.
    for term in expression.split(" && "):
        match = re.fullmatch(r'\$(\w+)(?: (==|=~) (.+))?', term)
        if not match:
            raise AssertionError("unsupported CI condition: " + term)
        key, operator, value = match.groups()
        actual = env.get(key, "")
        if not operator:
            passed = bool(actual)
        elif operator == "=~":
            passed = bool(re.search(value[1:-1], actual))
        else:
            expected = env.get(value[1:], "") if value.startswith("$") else value.strip('"')
            passed = actual == expected
        if not passed:
            return False
    return True


def eligible(rules, env):
    for rule in rules:
        if condition(rule["if"], env):
            return rule.get("when") != "never"
    return False


def pipeline(source="push", branch="", tag="", protected="false", restored="true"):
    return dict(CI_PIPELINE_SOURCE=source, CI_COMMIT_BRANCH=branch, CI_DEFAULT_BRANCH="main",
                CI_COMMIT_TAG=tag, CI_COMMIT_REF_PROTECTED=protected,
                FFS_STAGE_RESTORE_COMPLETE=restored)


class PipelineTests(unittest.TestCase):
    def test_workflow_and_delivery_matrix(self):
        cases = [
            (pipeline(branch="feature"), False, False, False),
            (pipeline(source="merge_request_event", branch="feature"), True, False, False),
            (pipeline(branch="main", protected="true"), True, True, False),
            (pipeline(source="schedule", branch="main"), True, False, False),
            (pipeline(tag="v1.2.3", protected="true"), True, True, True),
            (pipeline(tag="v1.2.3", protected="true", restored="false"), True, True, False),
            (pipeline(tag="v1.2.3"), True, False, False),
            (pipeline(tag="app-v1.2.3", protected="true"), True, False, False),
            (pipeline(tag="v1.2.3/unsafe", protected="true"), True, False, False),
            (pipeline(tag="v1.2.3-rc1", protected="true"), True, False, False),
        ]
        for env, workflow, publish, deploy in cases:
            with self.subTest(env=env):
                self.assertEqual(eligible(CI["workflow"]["rules"], env), workflow)
                self.assertEqual(eligible(job("release-image")["rules"], env), publish)
                self.assertEqual(eligible(job("deploy")["rules"], env), deploy)

    def test_ordering_gates_and_no_main_writer(self):
        stages = CI["stages"]
        for name in ("lint", "lint:shell", "test", "vulncheck", "build", "validate:compose",
                     "validate:caddyfile", "image:smoke", "image:backup-smoke", "validate:k8s", "validate:backup"):
            resolved = job(name)
            self.assertLess(stages.index(resolved["stage"]), stages.index("release"))
            self.assertNotIn("needs", resolved)
            self.assertFalse(resolved.get("allow_failure", False))
        self.assertEqual(CI["variables"]["GOLANGCI_LINT_VERSION"], "v2.15.0")
        self.assertEqual(CI["variables"]["GOVULNCHECK_VERSION"], "v1.9.0")
        self.assertIn('"$LINT" fmt --diff', "\n".join(CI["lint"]["script"]))
        self.assertIn("make test-coverage", CI["test"]["script"])
        self.assertIn("make build", CI["build"]["script"])
        self.assertEqual(len(CI["validate:compose"]["script"]), 4)
        self.assertEqual(CI["deploy"]["needs"], [{"job": "release-image", "artifacts": True}])
        self.assertEqual(CI["deploy"]["resource_group"], "ffs-stage")
        self.assertFalse(CI["deploy"]["interruptible"])
        self.assertEqual(CI["release-image"]["resource_group"], "ffs-publish")
        self.assertNotIn(".deploy-ssh", CI["deploy"].get("extends", []))
        self.assertEqual(CI["deploy"]["script"], ["python3 deploy/ci/deploy-stage.py"])
        self.assertEqual(CI["release-image"]["artifacts"]["reports"]["dotenv"], "build/images.env")

    def test_mr_smokes_are_mandatory_and_never_publish(self):
        env = pipeline(source="merge_request_event", branch="feature")
        for name in ("image:smoke", "image:backup-smoke"):
            value = job(name)
            self.assertTrue(eligible(value["rules"], env))
            self.assertFalse(value.get("allow_failure", False))
            commands = "\n".join(value.get("before_script", []) + value["script"])
            self.assertNotRegex(commands, r"docker (push|login)")
            self.assertIn("SOURCE_SHA", commands)
        self.assertIn("k8s-image-smoke.sh", "\n".join(CI["image:backup-smoke"]["script"]))
        self.assertIn("LOCAL_SMOKE=1", "\n".join(CI["image:backup-smoke"]["script"]))

    def test_android_and_mirror_contracts(self):
        android = pipeline(tag="app-v1.2.3", protected="true")
        server = pipeline(tag="v1.2.3", protected="true")
        for name in ("android:check", "android:api-check", "android:apk", "android:publish"):
            value = job(name)
            self.assertTrue(eligible(value["rules"], android))
            self.assertFalse(eligible(value["rules"], server))
        self.assertEqual(CI["android:publish"]["extends"], ".deploy-ssh")
        self.assertEqual(CI["android:publish"]["needs"], ["android:apk"])
        self.assertIn('base64 -d "$FFS_KEYSTORE"', "\n".join(CI["android:apk"]["script"]))
        self.assertIn("make -C android apk", CI["android:apk"]["script"])
        self.assertIn("mv -f", "\n".join(CI["android:publish"]["script"]))
        self.assertEqual(CI[".android-rules"]["rules"][2]["changes"],
                         ["android/**/*", "docs/api/openapi.yaml"])
        self.assertTrue(eligible(CI["mirror:github"]["rules"], android))
        self.assertTrue(eligible(CI["mirror:github"]["rules"], pipeline(branch="main")))
        mirror = "\n".join(CI["mirror:github"]["script"])
        self.assertIn('git push github "HEAD:refs/heads/$CI_DEFAULT_BRANCH"', mirror)
        self.assertNotIn("--force", mirror)


FAKE_TOOL = '''#!/usr/bin/env python3
import json, os, pathlib, sys
tool = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as stream:
    stream.write(json.dumps([tool] + args) + "\\n")
if tool == "git":
    print(os.environ.get("HEAD_SHA", os.environ["CI_COMMIT_SHA"]))
elif tool == "bash":
    sys.exit(1 if os.environ.get("FAIL") == "smoke" else 0)
elif args[:2] == ["image", "inspect"]:
    fmt = args[args.index("--format") + 1]
    if "RepoDigests" in fmt:
        repo = args[-1].rsplit(":", 1)[0]
        print(repo + "@sha256:" + ("invalid" if os.environ.get("FAIL") == "digest" else "1" * 64))
    elif "revision" in fmt:
        print("b" * 40 if os.environ.get("FAIL") == "label" else os.environ["CI_COMMIT_SHA"])
    else:
        print(os.environ["FFS_VERSION_TAG"])
elif args[0] == "push" and "/backup:" in args[-1] and os.environ.get("FAIL") == "backup-push":
    sys.exit(1)
'''


class PublishingTests(unittest.TestCase):
    def publish(self, failure="", head=None):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        tools = self.root / "bin"
        tools.mkdir()
        for name in ("docker", "git", "bash"):
            target = tools / name
            target.write_text(FAKE_TOOL)
            target.chmod(0o700)
        env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"],
                   CALLS=str(self.root / "calls"), CI_COMMIT_SHA="a" * 40,
                   CI_REGISTRY_IMAGE="synthetic.invalid/ffs", FFS_VERSION_TAG="v1.2.3",
                   FFS_MOVING_TAG="latest", FAIL=failure)
        if head:
            env["HEAD_SHA"] = head
        result = subprocess.run(["/bin/bash", str(ROOT / "deploy/ci/publish-images.sh")],
                                cwd=self.root, env=env, capture_output=True, timeout=20)
        self.calls = [json.loads(line) for line in (self.root / "calls").read_text().splitlines()]
        return result

    def test_pair_uses_registry_digest_same_source_and_smoke_before_completion(self):
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        values = dict(line.split("=", 1) for line in (self.root / "build/images.env").read_text().splitlines())
        self.assertEqual(values["SOURCE_SHA"], "a" * 40)
        self.assertEqual(values["APP_SOURCE_SHA"], values["BACKUP_SOURCE_SHA"])
        self.assertEqual(values["APP_IMAGE"], "synthetic.invalid/ffs@sha256:" + "1" * 64)
        self.assertEqual(values["BACKUP_IMAGE"], "synthetic.invalid/ffs/backup@sha256:" + "1" * 64)
        builds = [call for call in self.calls if call[:2] == ["docker", "build"]]
        self.assertEqual(len(builds), 2)
        self.assertIn("APP_IMAGE=" + values["APP_IMAGE"], builds[1])
        self.assertTrue(all("SOURCE_SHA=" + "a" * 40 in call and "VERSION=v1.2.3" in call for call in builds))
        self.assertNotIn("LOCAL_SMOKE=1", builds[1])
        smoke = next(i for i, call in enumerate(self.calls) if call[0] == "bash")
        push = self.calls.index(["docker", "push", "synthetic.invalid/ffs/backup:v1.2.3"])
        moving = self.calls.index(["docker", "push", "synthetic.invalid/ffs:latest"])
        self.assertLess(smoke, push)
        self.assertLess(push, moving)

    def test_failures_never_produce_deploy_artifact_or_moving_tags(self):
        for failure in ("label", "digest", "smoke", "backup-push"):
            with self.subTest(failure=failure):
                result = self.publish(failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "build/images.env").exists())
                self.assertFalse(any(call[:2] == ["docker", "tag"] for call in self.calls))
        result = self.publish(head="b" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(call[0] == "docker" for call in self.calls))


class HealthResponse(io.BytesIO):
    """Мок ответа с фактическим статусом и final URL (как HTTPResponse)."""

    def __init__(self, body, status=200, url="https://ffs.synthetic.invalid/health"):
        super().__init__(body)
        self.status = status
        self.final_url = url

    def getcode(self):
        return self.status

    def geturl(self):
        return self.final_url


class StageDeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.config = json.loads((ROOT / "k8s/tests/synthetic.json").read_text())
        self.config.update(source_writers_fenced=True, restore_verified=True)
        self.config_path = root / "config.json"
        self.config_path.write_text(json.dumps(self.config))
        kubeconfig = root / "kubeconfig"
        kubeconfig.write_text("synthetic file; never contacted")
        self.env = dict(pipeline(tag="v1.2.3", protected="true"), CI_COMMIT_SHA="a" * 40,
                        SOURCE_SHA="a" * 40, APP_SOURCE_SHA="a" * 40, BACKUP_SOURCE_SHA="a" * 40,
                        APP_IMAGE=self.config["app_image"], BACKUP_IMAGE=self.config["backup_image"],
                        APP_DIGEST="sha256:" + "1" * 64, BACKUP_DIGEST="sha256:" + "2" * 64,
                        RELEASE_VERSION="v1.2.3", KUBECONFIG=str(kubeconfig), FFS_STAGE_CONFIG=str(self.config_path))

    def test_rejects_early_or_wrong_identity_before_cluster_access(self):
        for key, value in (("CI_COMMIT_TAG", ""), ("CI_COMMIT_TAG", "app-v1.2.3"),
                           ("CI_COMMIT_REF_PROTECTED", "false"), ("FFS_STAGE_RESTORE_COMPLETE", "false"),
                           ("CI_PIPELINE_SOURCE", "merge_request_event"), ("SOURCE_SHA", "b" * 40),
                           ("BACKUP_SOURCE_SHA", "b" * 40), ("RELEASE_VERSION", "main-abcdef0"),
                           ("APP_IMAGE", "synthetic.invalid/ffs:latest"), ("BACKUP_DIGEST", "sha256:" + "3" * 64),
                           ("KUBECONFIG", "/missing/synthetic")):
            with self.subTest(key=key), patch.object(DELIVERY.subprocess, "run") as run:
                with self.assertRaises((ValueError, KeyError)):
                    DELIVERY.deliver(dict(self.env, **{key: value}))
                run.assert_not_called()
        for key in ("restore_verified", "source_writers_fenced"):
            config = dict(self.config, **{key: False})
            self.config_path.write_text(json.dumps(config))
            with self.assertRaises(ValueError):
                DELIVERY.prepare(self.env)

    def test_scoped_apply_then_rollout_then_public_health(self):
        rendered = DELIVERY.RENDER.render(self.config, "normal")
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            self.assertEqual(args[:5], ["kubectl", "--kubeconfig", self.env["KUBECONFIG"], "--namespace", "ffs"])
            if "apply" in args:
                self.assertEqual(Path(args[-1]).read_text(), rendered)
            self.assertTrue(kwargs["check"])

        def health(url, **kwargs):
            self.assertEqual(len(calls), 2)
            self.assertIn("rollout", calls[1])
            self.assertEqual(url, "https://ffs.synthetic.invalid/health")
            self.assertEqual(kwargs["timeout"], 20)
            return HealthResponse(b'{"setup_complete":true,"version":"v1.2.3"}')

        with patch.object(DELIVERY.RENDER, "render", return_value=rendered), \
                patch.object(DELIVERY.subprocess, "run", side_effect=run), \
                patch.object(DELIVERY.urllib.request, "urlopen", side_effect=health):
            DELIVERY.deliver(self.env)

    def test_rollout_failure_prevents_health_and_uninitialised_health_fails(self):
        rendered = DELIVERY.RENDER.render(self.config, "normal")
        with patch.object(DELIVERY.RENDER, "render", return_value=rendered), \
                patch.object(DELIVERY.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "synthetic")), \
                patch.object(DELIVERY.urllib.request, "urlopen") as health:
            with self.assertRaises(subprocess.CalledProcessError):
                DELIVERY.deliver(self.env)
            health.assert_not_called()
        for body in (b'{"setup_complete":false,"version":"v1.2.3"}',
                     b'{"setup_complete":true,"version":"old"}'):
            # Виртуальное время и свежий ответ на попытку: identity-отказ
            # реально читается и классифицируется, без реальных пауз.
            now = [0.0]
            health_calls = []
            with patch.object(DELIVERY.RENDER, "render", return_value=rendered), \
                    patch.object(DELIVERY.subprocess, "run"), \
                    patch.object(DELIVERY.time, "monotonic", lambda: now[0]), \
                    patch.object(DELIVERY.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)), \
                    patch.object(DELIVERY, "HEALTH_BUDGET_SECONDS", 0.5), \
                    patch.object(DELIVERY.urllib.request, "urlopen",
                                 side_effect=lambda *a, **k: (health_calls.append(1), HealthResponse(body))[1]):
                with self.assertRaises(DELIVERY.HealthCheckError) as raised:
                    DELIVERY.deliver(self.env)
                self.assertEqual(raised.exception.last_class, "identity")
                self.assertGreaterEqual(len(health_calls), 1)


if __name__ == "__main__":
    unittest.main()
