"""Offline contracts; all databases, configuration and identities are synthetic."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "deploy/backup"))
from test_sqlite_check import CHECK, fixture


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


RENDER = module("render", ROOT / "render.py")
GUARD = module("guard", ROOT / "base/startup-guard.py")
PREPARE = module("prepare", ROOT / "base/prepare-secrets.py")


def synthetic():
    return json.loads((ROOT / "tests/synthetic.json").read_text())


def deployment(documents):
    return next(obj for obj in documents if obj["kind"] == "Deployment")


def configmap(documents, name):
    return next(obj for obj in documents if obj["kind"] == "ConfigMap"
                and obj["metadata"]["name"].startswith(name + "-"))


class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.restore = RENDER.render(synthetic(), "restore")

    def documents(self):
        return list(yaml.safe_load_all(self.restore))

    def test_documented_offline_render_recipe_runs_without_cluster_credentials(self):
        markdown = (ROOT / "README.md").read_text()
        recipe = markdown.split("<!-- executable-example: offline-render -->\n```bash\n", 1)[1].split("\n```", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, TMPDIR=directory, KUBECONFIG="/missing/synthetic-kubeconfig")
            result = subprocess.run(["bash", "-c", recipe], cwd=ROOT.parent, env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_restore_render_is_fenced_stable_and_has_both_pvcs(self):
        self.assertEqual(self.restore, RENDER.render(synthetic(), "restore"))
        documents = self.documents()
        self.assertEqual(deployment(documents)["spec"]["replicas"], 0)
        jobs = [obj for obj in documents if obj["kind"] == "CronJob"]
        self.assertEqual(len(jobs), 2)
        self.assertTrue(all(obj["spec"]["suspend"] for obj in jobs))
        self.assertEqual({obj["metadata"]["name"] for obj in documents if obj["kind"] == "PersistentVolumeClaim"},
                         {"ffs-data", "ffs-backups"})
        self.assertFalse(any(obj["kind"] in ("Secret", "Namespace", "Role") for obj in documents))
        for obj in documents:
            if not obj["metadata"]["name"].startswith("ffs-tools-"):
                self.assertNotIn("REQUIRED_", yaml.safe_dump(obj))

    def test_normal_mode_requires_both_operator_attestations(self):
        config = synthetic()
        for fenced, restored in ((False, False), (True, False), (False, True)):
            config.update(source_writers_fenced=fenced, restore_verified=restored)
            with self.assertRaises(ValueError):
                RENDER.validate(config, "normal")
        config.update(source_writers_fenced=True, restore_verified=True)
        documents = list(yaml.safe_load_all(RENDER.render(config, "normal")))
        self.assertEqual(deployment(documents)["spec"]["replicas"], 1)
        self.assertEqual(deployment(documents)["spec"]["strategy"], {"type": "Recreate"})
        self.assertTrue(all(not obj["spec"]["suspend"] for obj in documents if obj["kind"] == "CronJob"))

    def test_failclosed_preflight_pins_paths_cidrs_retention_and_secrets(self):
        changes = [
            ("app_image", "synthetic.invalid/ffs:latest"), ("backup_image", "backup:latest"),
            ("backup_source_sha", "b" * 40), ("app_source_sha", "main"), ("source_sha", "a" * 7),
            ("config_snapshot_path", "/private/../secret"), ("offsite_host", "-oProxyCommand=echo"),
            ("host", "https://synthetic.invalid"), ("node", ""), ("secret_revision", ""),
            ("time_zone", "Missing/Zone"), ("env.DATABASE_PATH", "/data/../budget.db"),
            ("env.DATABASE_PATH", "/data/subdir/budget.db"), ("env.BACKUP_DIR", "/backups/old"),
            ("env.BACKUP_KEEP", "0"), ("env.BACKUP_KEEP", "-1"), ("env.BACKUP_KEEP", "01"),
            ("env.TRUSTED_PROXIES", ""), ("env.TRUSTED_PROXIES", "0.0.0.0/0"),
            ("env.TRUSTED_PROXIES", "192.0.2.1/24"), ("env.TRUSTED_PROXIES", "192.0.2.1"),
            ("env.LLM_YANDEX_API_KEY", "synthetic-NEVER-PRINT"),
            ("schedules.nightly", "99 3 * * *"), ("schedules.weekly", "@weekly"),
            ("storage.data", "0Gi"), ("storage.private", ""),
            ("resources.app.limits.memory", "1Mi"),
        ]
        for key, value in changes:
            with self.subTest(key=key, value=value):
                config = synthetic()
                target = config
                *parents, leaf = key.split(".")
                for part in parents:
                    target = target[part]
                target[leaf] = value
                with self.assertRaises((ValueError, KeyError)):
                    RENDER.validate(config, "restore")
        for key in synthetic():
            config = synthetic()
            del config[key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                RENDER.validate(config, "restore")

    def test_config_only_changes_roll_all_workload_templates(self):
        def hashes(documents):
            result = {}
            for obj in documents:
                if obj["kind"] in ("Deployment", "CronJob"):
                    template = obj["spec"]["template"] if obj["kind"] == "Deployment" else obj["spec"]["jobTemplate"]["spec"]["template"]
                    result[obj["metadata"]["name"]] = template["metadata"]["annotations"]["ffs/config-sha256"]
            return result
        original = hashes(self.documents())
        for field, value in (("LOG_LEVEL", "warn"), ("BACKUP_KEEP", "3")):
            config = synthetic()
            config["env"][field] = value
            changed = hashes(list(yaml.safe_load_all(RENDER.render(config, "restore"))))
            self.assertEqual(len(changed), 3)
            self.assertTrue(all(changed[name] != old for name, old in original.items()))

    def test_queued_job_keeps_release_identity_after_new_release_is_applied(self):
        first = self.documents()
        config = synthetic()
        config.update(source_sha="b" * 40, app_source_sha="b" * 40,
                      backup_source_sha="b" * 40,
                      app_image="example.invalid/ffs@sha256:" + "3" * 64,
                      backup_image="example.invalid/backup@sha256:" + "4" * 64)
        second = list(yaml.safe_load_all(RENDER.render(config, "restore")))
        first_map = configmap(first, "ffs-backup-config")
        second_map = configmap(second, "ffs-backup-config")
        self.assertNotEqual(first_map["metadata"]["name"], second_map["metadata"]["name"])
        # kubectl apply without prune retains the maps referenced by old Jobs.
        applied = {obj["metadata"]["name"]: obj for obj in first + second if obj["kind"] == "ConfigMap"}
        old_job = next(obj for obj in first if obj["kind"] == "CronJob" and obj["metadata"]["name"] == "ffs-nightly")
        container = old_job["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        name = container["envFrom"][0]["configMapRef"]["name"]
        self.assertEqual(applied[name]["data"]["SOURCE_SHA"], synthetic()["source_sha"])
        self.assertEqual(applied[name]["data"]["BACKUP_IMAGE"], container["image"])
        self.assertIs(applied[name]["immutable"], True)
        container["envFrom"][0]["configMapRef"]["name"] = second_map["metadata"]["name"]
        with self.assertRaises(ValueError):
            RENDER.check(first, synthetic(), "restore")
        first = self.documents()
        configmap(first, "ffs-config")["immutable"] = False
        with self.assertRaises(ValueError):
            RENDER.check(first, synthetic(), "restore")

    def test_weekly_has_no_live_data_or_app_access_secrets(self):
        documents = self.documents()
        weekly = next(obj for obj in documents if obj["metadata"]["name"] == "ffs-weekly")
        pod = weekly["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        claims = [v["persistentVolumeClaim"]["claimName"] for v in pod["volumes"] if "persistentVolumeClaim" in v]
        self.assertEqual(claims, ["ffs-backups"])
        secrets = [v["secret"]["secretName"] for v in pod["volumes"] if "secret" in v]
        self.assertEqual(secrets, ["ffs-offsite"])
        config = configmap(documents, "ffs-weekly-config")["data"]
        self.assertNotIn("DATABASE_PATH", config)
        self.assertNotIn("CONFIG_SNAPSHOT_PATH", config)

    def test_final_check_rejects_writer_or_privilege_tampering(self):
        mutations = [
            lambda docs: deployment(docs)["spec"].update(replicas=1),
            lambda docs: deployment(docs)["spec"].update(strategy={"type": "RollingUpdate"}),
            lambda docs: deployment(docs)["spec"]["template"]["spec"]["containers"][0].update(image="ffs:latest"),
            lambda docs: deployment(docs)["spec"]["template"]["spec"].update(hostNetwork=True),
            lambda docs: deployment(docs)["spec"]["template"]["spec"]["containers"][0]["securityContext"].update(allowPrivilegeEscalation=True),
            lambda docs: deployment(docs)["spec"]["template"]["spec"]["containers"].append(copy.deepcopy(deployment(docs)["spec"]["template"]["spec"]["containers"][0])),
            lambda docs: next(obj for obj in docs if obj["kind"] == "CronJob")["spec"].update(suspend=False),
            lambda docs: configmap(docs, "ffs-backup-config")["data"].update(SOURCE_SHA="b" * 40),
            lambda docs: configmap(docs, "ffs-backup-config")["data"].update(BACKUP_KEEP="30"),
        ]
        for mutation in mutations:
            documents = self.documents()
            mutation(documents)
            with self.assertRaises(ValueError):
                RENDER.check(documents, synthetic(), "restore")

    def test_cli_offline_render_and_check_rejects_secret_without_echo(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "nonsecret.json"
            config = synthetic()
            config["env"]["LLM_YANDEX_API_KEY"] = "synthetic-NEVER-PRINT"
            config_path.write_text(json.dumps(config))
            command = [sys.executable, str(ROOT / "render.py"), "--config", str(config_path), "--mode", "restore"]
            result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("synthetic-NEVER-PRINT", result.stderr)
            config_path.write_text(json.dumps(synthetic()))
            manifest = Path(directory) / "restore.yaml"
            manifest.write_text(self.restore)
            subprocess.run(command + ["--check", str(manifest)], check=True, timeout=30, capture_output=True)

    def test_bootstrap_rbac_and_secret_examples_excluded_from_apply(self):
        objects = list(yaml.safe_load_all((ROOT / "bootstrap/namespace-rbac.yaml").read_text()))
        self.assertEqual({obj["kind"] for obj in objects}, {"Namespace", "ServiceAccount", "Role", "RoleBinding"})
        role = next(obj for obj in objects if obj["kind"] == "Role")
        for rule in role["rules"]:
            self.assertNotIn("*", rule["verbs"])
            self.assertFalse(set(rule["resources"]) & {"secrets", "roles", "rolebindings", "namespaces", "serviceaccounts", "pods/exec", "pods/log", "jobs"})
            if "pods" in rule["resources"]:
                self.assertEqual(set(rule["verbs"]), {"get", "list", "watch"})
        examples = list(yaml.safe_load_all((ROOT / "secret.example.yaml").read_text()))
        self.assertTrue(all(not obj.get("data") and not obj.get("stringData") for obj in examples))


class StartupGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ffs-guard-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "restored.db"

    def test_missing_empty_corrupt_and_incomplete_schema_fail_without_creation(self):
        with self.assertRaises(OSError):
            GUARD.check_database(str(self.path), CHECK)
        self.assertFalse(self.path.exists())
        for value in (b"", b"synthetic corrupt database"):
            self.path.write_bytes(value)
            with self.assertRaises((ValueError, sqlite3.Error)):
                GUARD.check_database(str(self.path), CHECK)
        self.path.unlink()
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE placeholder (id INTEGER)")
        with self.assertRaises(ValueError):
            GUARD.check_database(str(self.path), CHECK)

    def test_valid_old_schema_passes_and_dirty_or_empty_family_fails(self):
        fixture(self.path)
        GUARD.check_database(str(self.path), CHECK)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE schema_migrations SET dirty = 1")
        with self.assertRaises(ValueError):
            GUARD.check_database(str(self.path), CHECK)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE schema_migrations SET dirty = 0")
            db.execute("DELETE FROM families")
        with self.assertRaises(ValueError):
            GUARD.check_database(str(self.path), CHECK)

    def test_guard_honors_committed_wal_and_does_not_migrate(self):
        fixture(self.path)
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        # Checkpoint an uninitialized state, then keep the family only in WAL.
        db.execute("DELETE FROM families")
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("INSERT INTO families (id,name,currency,timezone) VALUES ('family','Synthetic','RUB','UTC')")
        db.commit()
        self.assertGreater(Path(str(self.path) + "-wal").stat().st_size, 0)
        GUARD.check_database(str(self.path), CHECK)
        self.assertEqual(db.execute("SELECT version, dirty FROM schema_migrations").fetchall(), [(9, 0)])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM families").fetchone()[0], 1)

    def test_symlink_and_traversal_rejected(self):
        fixture(self.path)
        link = self.path.with_name("link.db")
        link.symlink_to(self.path)
        with self.assertRaises(OSError):
            GUARD.check_database(str(link), CHECK)
        with self.assertRaises(CHECK.SnapshotError):
            GUARD.check_database(str(self.path.parent) + "/../restored.db", CHECK)


class SecretPreparationTests(unittest.TestCase):
    def test_secret_rotation_between_members_fails_without_publishing_mixed_pair(self):
        for mode, folder, names in (("weekly", "ssh", ("key", "known_hosts")),
                                    ("nightly", "config", ("config.env", "secrets.env"))):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, target = root / "mounted", root / "private"
                target.mkdir()
                # Nightly prepares SSH first; it must still refuse mixed config.
                ssh = source / "ssh"
                ssh.mkdir(parents=True)
                for name in ("key", "known_hosts"):
                    (ssh / name).write_bytes(b"synthetic ssh")
                projection = source / folder
                projection.mkdir(exist_ok=True)
                for version in ("v1", "v2"):
                    revision = projection / version
                    revision.mkdir()
                    for name in names:
                        (revision / name).write_text(version + "-" + name)
                (projection / "..data").symlink_to("v1", target_is_directory=True)
                for name in names:
                    (projection / name).unlink(missing_ok=True)
                    (projection / name).symlink_to("..data/" + name)
                original = PREPARE.read_member
                def rotate(descriptor, name):
                    value = original(descriptor, name)
                    if name == names[0]:
                        (projection / "..next").symlink_to("v2", target_is_directory=True)
                        os.replace(projection / "..next", projection / "..data")
                    return value
                with mock.patch.object(PREPARE, "read_member", side_effect=rotate):
                    with self.assertRaises(ValueError):
                        PREPARE.prepare(mode, source, target)
                self.assertFalse((target / folder).exists())
                # A new private target can consume the stable new revision.
                fresh = root / "fresh"
                fresh.mkdir()
                PREPARE.prepare(mode, source, fresh)
                for name in names:
                    self.assertEqual((fresh / folder / name).read_text(), "v2-" + name)

    def test_projected_bytes_become_private_regular_files_and_weekly_only_copies_ssh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "mounted"
            for folder, filenames in {"ssh": ("key", "known_hosts"), "config": ("config.env", "secrets.env")}.items():
                (source / folder / "..data").mkdir(parents=True)
                for filename in filenames:
                    (source / folder / "..data" / filename).write_bytes(b"synthetic\r\nraw=\xff\x00")
                    (source / folder / filename).symlink_to("..data/" + filename)
            old_umask = os.umask(0o022)
            self.addCleanup(os.umask, old_umask)
            for mode in ("weekly", "nightly"):
                target = root / mode
                target.mkdir(mode=0o770)
                original_mode = stat.S_IMODE(target.stat().st_mode)
                PREPARE.prepare(mode, source, target)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), original_mode)
                self.assertEqual((target / "config").exists(), mode == "nightly")
                for child in target.iterdir():
                    self.assertEqual(stat.S_IMODE(child.stat().st_mode), 0o700)
                    for path in child.iterdir():
                        self.assertFalse(path.is_symlink())
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                        self.assertEqual(path.read_bytes(), b"synthetic\r\nraw=\xff\x00")
                with self.assertRaises(FileExistsError):
                    PREPARE.prepare(mode, source, target)


if __name__ == "__main__":
    unittest.main()
