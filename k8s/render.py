#!/usr/bin/env python3
"""Offline, deterministic stage renderer. Never reads cluster state or secrets.

python3 k8s/render.py --config /private/nonsecret.json --mode restore > restore.yaml
python3 k8s/render.py --config /private/nonsecret.json --mode normal > normal.yaml
python3 k8s/render.py --config /private/nonsecret.json --mode restore --check restore.yaml

Both modes require explicit preflight inputs. Normal additionally requires the
operator's source-writer fencing and restore verification attestations. Those
are inputs, not evidence that this offline program has inspected the runtime.
"""

import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


ROOT = Path(__file__).resolve().parent
IMAGE = r"[a-zA-Z0-9][a-zA-Z0-9./:_-]*@sha256:[0-9a-f]{64}"
SHA = r"[0-9a-f]{40}"
ENV_KEYS = {
    "SERVER_HOST", "SERVER_PORT", "SERVER_READ_TIMEOUT", "SERVER_WRITE_TIMEOUT",
    "SERVER_IDLE_TIMEOUT", "DATABASE_PATH", "BACKUP_DIR", "BACKUP_KEEP",
    "LOG_LEVEL", "LOG_FORMAT", "LOG_OUTPUT_PATH", "ENVIRONMENT", "TRUSTED_PROXIES",
    "METRICS_ADDR", "LLM_PROVIDER", "LLM_MODEL", "LLM_TIMEOUT", "LLM_OLLAMA_HOST",
    "LLM_YANDEX_FOLDER",
}
CONFIG_KEYS = {
    "source_sha", "app_source_sha", "backup_source_sha", "app_image", "backup_image",
    "host", "node", "storage", "resources", "schedules", "time_zone", "env",
    "config_snapshot_path", "offsite_host", "secret_revision", "source_writers_fenced",
    "restore_verified",
}


def require(condition, message="deployment contract refused"):
    if not condition:
        raise ValueError(message)


def match(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def positive(value):
    return match(r"[1-9][0-9]{0,8}", value)


def quantity(value):
    # Deliberately accept a narrow, unambiguous subset of Kubernetes quantities.
    return match(r"[1-9][0-9]*(?:m|Ki|Mi|Gi|Ti)?", value)


def schedule(value):
    require(isinstance(value, str), "explicit five-field schedule required")
    fields = value.split()
    require(len(fields) == 5, "explicit five-field schedule required")
    for field, low, high in zip(fields, (0, 0, 1, 1, 0), (59, 23, 31, 12, 6)):
        for piece in field.split(","):
            base, *step = piece.split("/")
            require(len(step) <= 1 and (not step or positive(step[0])), "invalid schedule")
            if base != "*":
                bounds = base.split("-")
                require(len(bounds) <= 2 and all(match(r"[0-9]+", v) for v in bounds),
                        "invalid schedule")
                numbers = [int(v) for v in bounds]
                require(all(low <= v <= high for v in numbers) and numbers == sorted(numbers),
                        "invalid schedule")


def validate(config, mode):
    require(isinstance(config, dict) and set(config) == CONFIG_KEYS,
            "exact nonsecret preflight keys required")
    for key in ("app_image", "backup_image"):
        require(match(IMAGE, config[key]), "immutable app and backup digests required")
    require(match(SHA, config["source_sha"]), "full accepted SOURCE_SHA required")
    require(config["source_sha"] == config["app_source_sha"] == config["backup_source_sha"],
            "app and backup must have the accepted source SHA")
    require(match(r"(?=.{1,253}$)[a-z0-9]+(?:[.-][a-z0-9]+)*", config["host"])
            and "." in config["host"], "actual ingress host required")
    require(match(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", config["node"]),
            "actual single storage node required")
    require(match(r"[a-zA-Z0-9_.-]{1,128}", config["secret_revision"]),
            "explicit secret revision required")
    require(match(r"[a-z_][a-z0-9_-]*@[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?",
                  config["offsite_host"]), "scoped offsite SSH user and host required")
    require(config["config_snapshot_path"] == "/private/config", "snapshot path must be /private/config")
    require(type(config["source_writers_fenced"]) is bool
            and type(config["restore_verified"]) is bool, "explicit restore attestations required")
    if mode == "normal":
        require(config["source_writers_fenced"] and config["restore_verified"],
                "normal mode requires source writers fenced and verified restore")
    env = config["env"]
    require(isinstance(env, dict) and set(env) == ENV_KEYS
            and all(isinstance(v, str) and not any(ord(c) < 32 for c in v) for v in env.values()),
            "exact nonsecret source environment required; secret values are forbidden")
    require(match(r"/data/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.db", env["DATABASE_PATH"]),
            "database must be a direct regular .db child of /data")
    require(env["BACKUP_DIR"] == "/backups" and positive(env["BACKUP_KEEP"]),
            "actual positive BACKUP_KEEP and /backups required")
    require(env["SERVER_HOST"] == "0.0.0.0" and env["SERVER_PORT"] == "8080"
            and env["METRICS_ADDR"] == "0.0.0.0:9091" and env["LOG_OUTPUT_PATH"] == "stdout",
            "fixed private listener and stdout topology required")
    require(env["LOG_LEVEL"] in ("debug", "info", "warn", "error")
            and env["LOG_FORMAT"] in ("json", "text")
            and env["ENVIRONMENT"] == "production", "explicit production logging required")
    for key in ("SERVER_READ_TIMEOUT", "SERVER_WRITE_TIMEOUT", "SERVER_IDLE_TIMEOUT", "LLM_TIMEOUT"):
        require(match(r"[1-9][0-9]*(?:ms|s|m)", env[key]), "positive explicit timeouts required")
    require(env["LLM_PROVIDER"] in ("ollama", "yandex"), "explicit LLM provider required")
    require(env["LLM_MODEL"] and (env["LLM_PROVIDER"] != "yandex" or env["LLM_YANDEX_FOLDER"]),
            "explicit LLM profile required")
    require(env["TRUSTED_PROXIES"], "actual proxy CIDRs required")
    for cidr in env["TRUSTED_PROXIES"].split(","):
        require("/" in cidr, "explicit proxy CIDRs required")
        network = ipaddress.ip_network(cidr, strict=True)
        require(network.prefixlen > 0, "trust-all proxies forbidden")
    storage = config["storage"]
    require(isinstance(storage, dict) and set(storage) == {"data", "backups", "tmp", "private"}
            and all(match(r"[1-9][0-9]*(?:Mi|Gi|Ti)", v) for v in storage.values()),
            "explicit PVC and scratch capacities required")
    resources = config["resources"]
    require(isinstance(resources, dict) and set(resources) == {"app", "guard", "nightly", "weekly"},
            "explicit resources required for all workloads")
    for resource in resources.values():
        require(isinstance(resource, dict) and set(resource) == {"requests", "limits"},
                "resource requests and limits required")
        for values in resource.values():
            require(isinstance(values, dict) and set(values) == {"cpu", "memory"}
                    and all(quantity(v) for v in values.values()), "explicit CPU and memory required")
        def units(value):
            number = int(re.match(r"[0-9]+", value)[0])
            suffix = value[len(str(number)):]
            return number * {"": 1, "m": .001, "Ki": 1024, "Mi": 1024**2,
                             "Gi": 1024**3, "Ti": 1024**4}[suffix]
        require(all(units(resource["requests"][key]) <= units(resource["limits"][key])
                    for key in ("cpu", "memory")), "resource limits must cover requests")
    require(isinstance(config["schedules"], dict) and set(config["schedules"]) == {"nightly", "weekly"},
            "actual nightly and weekly schedules required")
    for value in config["schedules"].values():
        schedule(value)
    require(isinstance(config["time_zone"], str), "explicit schedule timezone required")
    ZoneInfo(config["time_zone"])


def dump(path, value):
    path.write_text(yaml.safe_dump(value, sort_keys=False))


def release_maps(config):
    """Content-addressed immutable maps keep queued Jobs on their own release."""
    env = config["env"]
    backup_env = {key: env[key] for key in ("DATABASE_PATH", "BACKUP_DIR", "BACKUP_KEEP", "LOG_LEVEL", "LOG_FORMAT")}
    backup_env.update({"SOURCE_SHA": config["source_sha"], "APP_IMAGE": config["app_image"],
                       "BACKUP_IMAGE": config["backup_image"], "OFFSITE_HOST": config["offsite_host"],
                       "CONFIG_SNAPSHOT_PATH": config["config_snapshot_path"],
                       "SSH_KEY_PATH": "/private/ssh/key", "SSH_KNOWN_HOSTS_PATH": "/private/ssh/known_hosts",
                       "JOB_TIMEOUT_SECONDS": "1800"})
    weekly_env = {key: backup_env[key] for key in ("BACKUP_DIR", "BACKUP_KEEP", "OFFSITE_HOST", "SSH_KEY_PATH", "SSH_KNOWN_HOSTS_PATH", "JOB_TIMEOUT_SECONDS")}
    result = {}
    for name, values in (("ffs-config", env), ("ffs-backup-config", backup_env), ("ffs-weekly-config", weekly_env)):
        digest = hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        result[name] = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name + "-" + digest[:40]},
                        "immutable": True, "data": values}
    return result


def pin_config_refs(container, configs):
    for source in container.get("envFrom", []):
        reference = source.get("configMapRef")
        if reference and reference["name"] in configs:
            reference["name"] = configs[reference["name"]]["metadata"]["name"]
    for variable in container.get("env", []):
        reference = variable.get("valueFrom", {}).get("configMapKeyRef")
        if reference and reference["name"] in configs:
            reference["name"] = configs[reference["name"]]["metadata"]["name"]


def render(config, mode):
    validate(config, mode)
    digest = hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="ffs-render-") as directory:
        stage = Path(directory) / "k8s"
        shutil.copytree(ROOT / "base", stage / "base", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "overlays", stage / "overlays")
        base = stage / "base"
        configs = release_maps(config)
        for name, obj in configs.items():
            dump(base / (name + ".yaml"), obj)
        kustomization = yaml.safe_load((base / "kustomization.yaml").read_text())
        kustomization["resources"] += [name + ".yaml" for name in ("ffs-config", "ffs-backup-config", "ffs-weekly-config")]
        dump(base / "kustomization.yaml", kustomization)
        for filename in ("deployment", "nightly", "weekly"):
            path = base / (filename + ".yaml")
            obj = yaml.safe_load(path.read_text())
            obj["metadata"].setdefault("annotations", {}).update({"ffs/source-sha": config["source_sha"], "ffs/mode": mode})
            if filename == "deployment":
                obj["spec"]["replicas"] = 0 if mode == "restore" else 1
                template = obj["spec"]["template"]
            else:
                obj["spec"]["suspend"] = mode == "restore"
                obj["spec"]["schedule"] = config["schedules"][filename]
                obj["spec"]["timeZone"] = config["time_zone"]
                template = obj["spec"]["jobTemplate"]["spec"]["template"]
            template["metadata"].setdefault("annotations", {})["ffs/config-sha256"] = digest
            pod = template["spec"]
            pod["nodeSelector"]["kubernetes.io/hostname"] = config["node"]
            for volume in pod["volumes"]:
                if "emptyDir" in volume:
                    volume["emptyDir"]["sizeLimit"] = config["storage"][volume["name"]]
            for container in pod["containers"] + pod["initContainers"]:
                container["image"] = config["app_image"] if container["name"] == "app" else config["backup_image"]
                role = "app" if container["name"] == "app" else "guard" if filename == "deployment" else filename
                container["resources"] = config["resources"][role]
            if filename == "weekly":
                pod["containers"][0]["envFrom"] = [{"configMapRef": {"name": "ffs-weekly-config"}}]
            for container in pod["containers"] + pod["initContainers"]:
                pin_config_refs(container, configs)
            dump(path, obj)
        for name in ("data", "backups"):
            path = base / ("pvc-" + name + ".yaml")
            obj = yaml.safe_load(path.read_text())
            obj["spec"]["resources"]["requests"]["storage"] = config["storage"][name]
            dump(path, obj)
        path = base / "ingress.yaml"
        obj = yaml.safe_load(path.read_text())
        obj["spec"]["rules"][0]["host"] = config["host"]
        dump(path, obj)
        result = subprocess.run(["kubectl", "kustomize", str(stage / "overlays/prod")],
                                check=True, capture_output=True, text=True, timeout=30)
        documents = list(yaml.safe_load_all(result.stdout))
        check(documents, config, mode)
        return result.stdout


def check(documents, config, mode):
    """Check safety properties on final kustomize output, also usable before apply."""
    validate(config, mode)
    require(all(isinstance(obj, dict) for obj in documents), "invalid manifest")
    kinds = [obj["kind"] for obj in documents]
    require(sorted(kinds) == sorted(["ConfigMap"] * 4 + ["PersistentVolumeClaim"] * 2
                                   + ["Deployment", "CronJob", "CronJob", "Service", "Ingress"]),
            "unexpected runtime resource set")
    require(all(obj["metadata"]["namespace"] == "ffs" for obj in documents), "namespace must be ffs")
    require(len({(obj["kind"], obj["metadata"]["name"]) for obj in documents}) == len(documents))
    configs = release_maps(config)
    by_name = {obj["metadata"]["name"]: obj for obj in documents if obj["kind"] == "ConfigMap"}
    maps = {}
    for name, expected in configs.items():
        require(expected["metadata"]["name"] in by_name, "release configuration map missing")
        actual = by_name[expected["metadata"]["name"]]
        require(actual.get("immutable") is True and actual["data"] == expected["data"],
                "immutable release configuration mismatch")
        maps[name] = actual["data"]
    require(maps["ffs-config"] == config["env"], "source config mismatch")
    nightly = maps["ffs-backup-config"]
    for key, value in {"SOURCE_SHA": config["source_sha"], "APP_IMAGE": config["app_image"],
                       "BACKUP_IMAGE": config["backup_image"],
                       "CONFIG_SNAPSHOT_PATH": config["config_snapshot_path"],
                       "OFFSITE_HOST": config["offsite_host"],
                       "SSH_KEY_PATH": "/private/ssh/key", "SSH_KNOWN_HOSTS_PATH": "/private/ssh/known_hosts",
                       "JOB_TIMEOUT_SECONDS": "1800"}.items():
        require(nightly[key] == value, "backup identity/config mismatch")
    for key in ("DATABASE_PATH", "BACKUP_DIR", "BACKUP_KEEP", "LOG_LEVEL", "LOG_FORMAT"):
        require(nightly[key] == config["env"][key], "native backup config mismatch")
    require(all(value == nightly[key] for key, value in maps["ffs-weekly-config"].items()),
            "weekly transport/retention config mismatch")
    require(not any("SECRET" in key or "API_KEY" in key or "PASSWORD" in key
                    for values in maps.values() for key in values), "secret literals forbidden")
    for obj in documents:
        kind, spec = obj["kind"], obj.get("spec", {})
        if kind == "PersistentVolumeClaim":
            name = obj["metadata"]["name"].removeprefix("ffs-")
            require(spec["accessModes"] == ["ReadWriteOnce"] and spec["storageClassName"] == "local-path"
                    and spec["resources"]["requests"]["storage"] == config["storage"][name])
        elif kind == "Service":
            require(spec["type"] == "ClusterIP" and spec["ports"] == [{"name": "http", "port": 8080, "targetPort": "http"}], "private HTTP service required")
        elif kind == "Ingress":
            require("tls" not in spec and len(spec["rules"]) == 1
                    and spec["rules"][0]["host"] == config["host"]
                    and spec["rules"][0]["http"]["paths"] == [{"path": "/", "pathType": "Prefix", "backend": {"service": {"name": "ffs", "port": {"number": 8080}}}}],
                    "only API ingress is allowed")
        elif kind in ("Deployment", "CronJob"):
            require(obj["metadata"]["annotations"] == {"ffs/source-sha": config["source_sha"], "ffs/mode": mode})
            role = "app" if kind == "Deployment" else obj["metadata"]["name"].removeprefix("ffs-")
            if kind == "Deployment":
                require(spec["replicas"] == (0 if mode == "restore" else 1)
                        and spec["strategy"] == {"type": "Recreate"}, "single writer restore fence required")
                template = spec["template"]
            else:
                require(role in ("nightly", "weekly") and spec["suspend"] is (mode == "restore")
                        and spec["concurrencyPolicy"] == "Forbid"
                        and spec["schedule"] == config["schedules"][role]
                        and spec["timeZone"] == config["time_zone"], "cron restore fence required")
                require(spec["jobTemplate"]["spec"]["backoffLimit"] == 0
                        and spec["jobTemplate"]["spec"]["activeDeadlineSeconds"] == 1900)
                template = spec["jobTemplate"]["spec"]["template"]
            expected_hash = hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            require(template["metadata"]["annotations"]["ffs/config-sha256"] == expected_hash)
            pod = template["spec"]
            require(pod["automountServiceAccountToken"] is False
                    and pod["securityContext"] == {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
                                                   "fsGroup": 1000, "fsGroupChangePolicy": "OnRootMismatch",
                                                   "seccompProfile": {"type": "RuntimeDefault"}}
                    and pod["nodeSelector"] == {"kubernetes.io/hostname": config["node"]})
            require(not any(pod.get(key) for key in ("hostNetwork", "hostPID", "hostIPC")))
            volumes = {v["name"]: v for v in pod["volumes"]}
            require(not any("hostPath" in v for v in volumes.values()))
            require({v["secret"]["secretName"] for v in volumes.values() if "secret" in v}
                    == ({"ffs-offsite", "ffs-source-snapshot"} if role == "nightly"
                        else {"ffs-offsite"} if role == "weekly" else set()))
            require({v["persistentVolumeClaim"]["claimName"] for v in volumes.values() if "persistentVolumeClaim" in v}
                    == ({"ffs-backups"} if role == "weekly" else {"ffs-data", "ffs-backups"}),
                    "weekly must not mount live data")
            require([c["name"] for c in pod["containers"]] == ["app" if role == "app" else "backup"]
                    and [c["name"] for c in pod["initContainers"]]
                    == ["sqlite-guard" if role == "app" else "prepare-secrets"], "unexpected writer/container")
            for c in pod["containers"] + pod["initContainers"]:
                require(c["image"] == config["app_image" if c["name"] == "app" else "backup_image"])
                require(c["securityContext"] == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                                  "capabilities": {"drop": ["ALL"]}})
                resource_role = "guard" if c["name"] == "sqlite-guard" else role
                require(c["resources"] == config["resources"][resource_role])
                if c["name"] in ("app", "backup"):
                    map_role = "ffs-config" if role == "app" else "ffs-weekly-config" if role == "weekly" else "ffs-backup-config"
                    require(c["envFrom"] == [{"configMapRef": {"name": configs[map_role]["metadata"]["name"]}}],
                            "workload must pin its release configuration")
                if c["name"] == "sqlite-guard":
                    require(c["env"] == [{"name": "DATABASE_PATH", "valueFrom": {"configMapKeyRef": {
                        "name": configs["ffs-config"]["metadata"]["name"], "key": "DATABASE_PATH"}}}],
                            "guard must pin its release configuration")
                for m in c["volumeMounts"]:
                    if not m.get("readOnly", False):
                        require("persistentVolumeClaim" in volumes[m["name"]] or "emptyDir" in volumes[m["name"]])
            if role == "app":
                require(pod["initContainers"][0]["command"] == ["python3", "/tools/startup-guard.py"])
                app = pod["containers"][0]
                require(app["command"] == ["/app/family-budget-service"])
                for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
                    require(app[probe]["httpGet"] == {"path": "/health", "port": "http"})
                require(template["metadata"]["annotations"]["prometheus.io/port"] == "9091")
            else:
                job = pod["containers"][0]
                require(pod["initContainers"][0]["command"]
                        == ["python3", "/tools/prepare-secrets.py", role])
                require(job["command"] == ["/app/backup/k8s-backup.sh"]
                        and job["args"] == ["restore-check" if role == "weekly" else "nightly"])
                mounts = {m["name"]: m for m in job["volumeMounts"]}
                require(mounts["backups"] == {"name": "backups", "mountPath": "/backups", "readOnly": False})
                if role == "nightly":
                    require(mounts["data"] == {"name": "data", "mountPath": "/data", "readOnly": False})
                if role == "weekly":
                    require({v["secret"]["secretName"] for v in volumes.values() if "secret" in v} == {"ffs-offsite"})
                    require(set(maps["ffs-weekly-config"]) == {"BACKUP_DIR", "BACKUP_KEEP", "OFFSITE_HOST", "SSH_KEY_PATH", "SSH_KNOWN_HOSTS_PATH", "JOB_TIMEOUT_SECONDS"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--mode", required=True, choices=("restore", "normal"))
    parser.add_argument("--check", type=Path)
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text())
        if args.check:
            check(list(yaml.safe_load_all(args.check.read_text())), config, args.mode)
        else:
            sys.stdout.write(render(config, args.mode))
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError, ZoneInfoNotFoundError,
            subprocess.SubprocessError):
        # Never echo input values, subprocess output or secret-bearing diagnostics.
        print("FFS render/check refused inputs or manifests", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
