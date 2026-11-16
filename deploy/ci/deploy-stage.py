#!/usr/bin/env python3
"""Protected release delivery only, after DevOps has accepted the first restore."""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("render", ROOT / "k8s/render.py")
RENDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RENDER)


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
    with urllib.request.urlopen("https://" + config["host"] + "/health", timeout=20) as response:
        health = json.load(response)
    RENDER.require(health["setup_complete"] is True and health["version"] == env["RELEASE_VERSION"],
                   "public health identity mismatch")


def main():
    try:
        deliver(os.environ)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("FFS stage delivery refused or failed; inspect CI rollout status", file=sys.stderr)
        return 1
    print("FFS stage rollout and public health verified")
    return 0


if __name__ == "__main__":
    sys.exit(main())
