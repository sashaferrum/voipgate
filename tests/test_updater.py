import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gsmgw_updater", ROOT / "tools" / "gsmgw-updater.py")
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


class StatusTests(unittest.TestCase):
    def status_state(self, message, *, pending=False, details=None, boot_id=None):
        output = io.StringIO()
        def read(_fd, name):
            if name == updater.STATUS:
                return {"message": message, **(details or {})}
            return {"previous": "old"} if pending else {}

        with patch.object(updater.sys, "argv", ["gsmgw-updater.py", "status"]), \
             patch.object(updater, "directory", return_value=42), \
             patch.object(updater, "read_json", side_effect=read), \
             patch.object(updater, "source", return_value=("https://github.com/example/repo.git", "main")), \
             patch.object(updater, "current_boot_id", return_value=boot_id), \
             patch.object(updater.os, "close"), \
             patch.object(updater.os, "stat", return_value=SimpleNamespace(st_mtime=123456)), \
             patch.object(updater.time, "localtime", return_value=time.struct_time(
                 (2026, 12, 12, 20, 41, 13, 5, 346, -1))), \
             redirect_stdout(output):
            self.assertEqual(updater.main(), 0)
        return json.loads(output.getvalue())

    def status(self, message, *, pending=False):
        return self.status_state(message, pending=pending)["message"]

    def test_status_reports_current_configured_branch(self):
        output = io.StringIO()
        source_data = {"url": "https://github.com/example/repo", "branch": "feature/test"}

        def read(_fd, name, **_kwargs):
            if name == updater.CONFIG:
                return source_data
            return {}

        with patch.object(updater.sys, "argv", ["gsmgw-updater.py", "status"]), \
             patch.object(updater, "directory", return_value=42), \
             patch.object(updater, "read_json", side_effect=read), \
             patch.object(updater, "current_boot_id", return_value=None), \
             patch.object(updater.os, "close"), redirect_stdout(output):
            self.assertEqual(updater.main(), 0)
            self.assertEqual(json.loads(output.getvalue())["branch"], "feature/test")
            source_data["branch"] = "main"
            output.seek(0)
            output.truncate()
            self.assertEqual(updater.main(), 0)
            self.assertEqual(json.loads(output.getvalue())["branch"], "main")

    def test_invalid_source_does_not_report_stale_branch(self):
        output = io.StringIO()

        def read(_fd, name, **_kwargs):
            if name == updater.CONFIG:
                return {"url": "https://github.com/example/repo", "branch": "../invalid"}
            return {"branch": "old"} if name == updater.STATUS else {}

        with patch.object(updater.sys, "argv", ["gsmgw-updater.py", "status"]), \
             patch.object(updater, "directory", return_value=42), \
             patch.object(updater, "read_json", side_effect=read), \
             patch.object(updater, "current_boot_id", return_value=None), \
             patch.object(updater.os, "close"), redirect_stdout(output):
            self.assertEqual(updater.main(), 0)
        status = json.loads(output.getvalue())
        self.assertFalse(status["configured"])
        self.assertNotIn("branch", status)
        self.assertIn("configuration_error", status)

    def test_confirmed_status_contains_date_and_preserves_warning(self):
        self.assertEqual(
            self.status("Обновление подтверждено. Не удалось удалить старые версии."),
            "Успешное обновление 26-12-12  /  20:41:13. Не удалось удалить старые версии.",
        )

    def test_system_update_shows_reboot_until_boot_id_changes(self):
        revision = "a" * 40
        details = {
            "revision": revision,
            "reboot_required": True,
            "boot_id": "boot-before-update",
        }
        updated = self.status_state(
            "Обновление применено.",
            details=details,
            boot_id="boot-before-update",
        )
        self.assertEqual(
            updated["message"],
            "Успешное обновление 26-12-12  /  20:41:13 - Требуется перезагрузка",
        )
        self.assertEqual(
            updated["commit_url"],
            f"https://github.com/example/repo/commit/{revision}",
        )

        after_reboot = self.status_state(
            "Обновление применено.",
            details=details,
            boot_id="boot-after-restart",
        )
        self.assertFalse(after_reboot["reboot_required"])
        self.assertEqual(after_reboot["message"], "Успешное обновление 26-12-12  /  20:41:13")

    def test_pending_or_failed_status_is_not_success(self):
        self.assertEqual(self.status("Обновление подтверждено.", pending=True), "Обновление подтверждено.")
        self.assertEqual(self.status("Ошибка обновления: ошибка."), "Ошибка обновления: ошибка.")


class SourceTests(unittest.TestCase):
    def test_missing_source_uses_default_repository(self):
        with patch.object(updater, "read_json", side_effect=FileNotFoundError):
            self.assertEqual(
                updater.source(0),
                ("https://github.com/sashaferrum/voipgate", "main"),
            )

    def test_empty_source_is_not_silently_replaced_by_defaults(self):
        with patch.object(updater, "read_json", return_value={}):
            with self.assertRaises(updater.UpdateError):
                updater.source(0)

    def test_only_public_github_url_and_valid_branch_are_accepted(self):
        valid = {"url": "https://github.com/example/gateway.git", "branch": "main"}
        with patch.object(updater, "read_json", return_value=valid):
            self.assertEqual(updater.source(0), (valid["url"], "main"))
        for value in ("", "https://github.com.evil.example/a/b", "file:///tmp/repo",
                      "https://user:password@github.com/a/b", "https://github.com/a/b?x=1"):
            with self.subTest(url=value), patch.object(updater, "read_json", return_value={**valid, "url": value}):
                with self.assertRaises(updater.UpdateError):
                    updater.source(0)
        for branch in ("-main", "../main", "main;reboot", "main.lock", "x//y"):
            with self.subTest(branch=branch), patch.object(updater, "read_json", return_value={**valid, "branch": branch}):
                with self.assertRaises(updater.UpdateError):
                    updater.source(0)

    def test_code_comparison_ignores_only_line_ending_differences(self):
        with tempfile.TemporaryDirectory() as directory:
            left = Path(directory) / "left"
            right = Path(directory) / "right"
            left.mkdir()
            right.mkdir()
            (left / "module.py").write_bytes(b"first\r\nsecond\r\n")
            (right / "module.py").write_bytes(b"first\nsecond\n")
            self.assertTrue(updater.same_files(left, right))
            (right / "module.py").write_bytes(b"first\nchanged\n")
            self.assertFalse(updater.same_files(left, right))

    def test_equal_installed_and_remote_revisions_mean_no_update(self):
        revision = "a" * 40
        with patch.object(updater, "installed_revision", return_value=revision), \
             patch.object(updater, "source", return_value=("https://github.com/example/repo", "main")), \
             patch.object(updater, "remote_revision", return_value=revision) as remote:
            self.assertFalse(updater.update_available(0))
        remote.assert_called_once_with("https://github.com/example/repo", "main")

    def test_unknown_installed_revision_allows_initial_update_without_remote_comparison(self):
        with patch.object(updater, "installed_revision", return_value=None), \
             patch.object(updater, "source") as source, \
             patch.object(updater, "remote_revision") as remote:
            self.assertTrue(updater.update_available(0))
        source.assert_not_called()
        remote.assert_not_called()

    def test_remote_revision_reads_only_the_selected_branch(self):
        revision = "b" * 40
        args = ["git", "ls-remote", "--exit-code", "--heads", "--",
                "https://github.com/example/repo", "refs/heads/main"]
        with patch.object(updater, "command", return_value=f"{revision}\trefs/heads/main") as run:
            self.assertEqual(
                updater.remote_revision("https://github.com/example/repo", "main"),
                revision,
            )
        run.assert_called_once_with(args, timeout=30)


@unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "Требуется Linux и root во временном каталоге")
class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="gsmgw-update-test-")
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        self.data_root = self.root / "gateway-data"
        self.data_root.mkdir()
        (self.data_root / "secrets").mkdir()
        for name in ("config.yaml", "hardware.yaml", "secrets/admin.json", "secrets/web-session.key"):
            (self.data_root / name).write_text("original", encoding="utf-8")
        self.releases = self.root / "releases"
        self.install = self.root / "gsmgw"
        self.install.mkdir()
        for name in ("gsmgw", "templates", "systemd", "tools", "venv/bin"):
            (self.install / name).mkdir(parents=True)
        (self.install / "gsmgw" / "web").mkdir()
        for name in ("requirements.txt", "install.sh", "venv/bin/python"):
            (self.install / name).write_text("baseline", encoding="utf-8")
        (self.install / "gsmgw" / "web" / "old.py").write_text("old", encoding="utf-8")
        (self.install / "systemd" / "gsmgw-web.service").write_text("unit", encoding="utf-8")
        self.systemd = self.root / "etc" / "systemd" / "system"
        self.systemd.mkdir(parents=True)
        (self.systemd / "gsmgw-web.service").write_text("unit", encoding="utf-8")
        self.patches = [
            patch.object(updater, "DATA", self.data),
            patch.object(updater, "DATA_ROOT", self.data_root),
            patch.object(updater, "INSTALL", self.install),
            patch.object(updater, "RELEASES", self.releases),
            patch.object(updater, "ETC", self.root / "etc"),
            patch.object(updater, "SYSTEMD", self.systemd),
            patch.object(updater, "SBIN", self.root / "sbin"),
            patch.object(updater, "LIBEXEC", self.root / "libexec" / "gsmgw-updater.py"),
            patch.object(updater, "sync_tree"),
            patch.object(updater, "verify_guard"),
            patch.object(updater.shutil, "disk_usage", return_value=SimpleNamespace(free=10 * 1024**3)),
        ]
        for item in self.patches:
            item.start()
        self.fd = updater.directory()
        updater.write_json(self.fd, updater.CONFIG, {"url": "https://github.com/test/repo", "branch": "main"})
        self.commands = []
        self.bad_unit = False
        self.new_unit = False
        self.fail_dependencies = False
        self.changed_dependencies = False
        self.fail_unit_validation = False
        self.group_patch = patch.dict(
            "sys.modules",
            {"grp": SimpleNamespace(getgrnam=lambda _name: SimpleNamespace(gr_gid=1234))},
        )
        self.group_patch.start()

    def tearDown(self):
        self.group_patch.stop()
        os.close(self.fd)
        for item in reversed(self.patches):
            item.stop()
        self.temporary.cleanup()

    def command(self, args, **_kwargs):
        self.commands.append(args)
        if args[:2] == ["git", "clone"]:
            destination = Path(args[-1])
            shutil.copytree(self.install, destination, symlinks=True)
            (destination / "gsmgw" / "web" / "new.py").write_text("new", encoding="utf-8")
            if self.bad_unit:
                (destination / "systemd" / "gsmgw-web.service").write_text("changed", encoding="utf-8")
            if self.new_unit:
                (destination / "systemd" / "gsmgw-new.service").write_text("[Install]\nWantedBy=multi-user.target\n", encoding="utf-8")
            if self.fail_dependencies or self.changed_dependencies:
                (destination / "requirements.txt").write_text("new-dependency", encoding="utf-8")
        elif "rev-parse" in args:
            return "a" * 40
        elif args[:3] == ["/usr/bin/python3", "-m", "venv"]:
            (Path(args[-1]) / "bin").mkdir(parents=True)
            (Path(args[-1]) / "bin" / "python").write_text("python", encoding="utf-8")
        elif self.fail_dependencies and "pip" in args:
            raise updater.UpdateError("dependency failure")
        elif self.fail_unit_validation and args[0] == "systemd-analyze":
            raise updater.UpdateError("invalid unit")
        return ""

    @unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "Требуется Linux и root во временном каталоге")
    def test_repair_data_permissions_restores_write_access(self):
        os.chown(self.data_root, 0, 0)
        self.data_root.chmod(0o755)
        config_path = self.data_root / "config.yaml"
        os.chown(config_path, 0, 0)
        config_path.chmod(0o640)

        updater.repair_data_permissions(self.data_root)

        directory_info = self.data_root.stat()
        config_info = config_path.stat()
        self.assertEqual(directory_info.st_uid, 0)
        self.assertEqual(directory_info.st_gid, 1234)
        self.assertEqual(directory_info.st_mode & 0o7777, 0o2770)
        self.assertEqual(config_info.st_uid, 0)
        self.assertEqual(config_info.st_gid, 1234)
        self.assertEqual(config_info.st_mode & 0o777, 0o660)

    @unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "Требуется Linux и root во временном каталоге")
    def test_repair_data_permissions_rejects_symlink_config(self):
        config_path = self.data_root / "config.yaml"
        config_path.unlink()
        target = self.root / "outside-config"
        target.write_text("unchanged", encoding="utf-8")
        config_path.symlink_to(target)

        with self.assertRaises(updater.UpdateError):
            updater.repair_data_permissions(self.data_root)

        self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")

    def test_success_and_boot_rollback_restore_original(self):
        with patch.object(updater, "command", side_effect=self.command), \
             patch.object(updater, "restart"), patch.object(updater, "health"):
            updater.apply(self.fd)
            self.assertTrue(self.install.is_symlink())
            self.assertTrue((self.install / "gsmgw" / "web" / "new.py").exists())
            self.assertTrue(updater.read_json(self.fd, updater.PENDING))
            self.assertEqual(sum(args == ["systemctl", "restart", updater.TIMER] for args in self.commands), 2)
            (self.data_root / "config.yaml").write_text("changed", encoding="utf-8")
            (self.data_root / "secrets" / "wifi.psk").write_text("new secret", encoding="utf-8")
            self.assertTrue(updater.restore(self.fd, boot=True))
            self.assertTrue((self.install / "gsmgw" / "web" / "old.py").exists())
            self.assertFalse((self.install / "gsmgw" / "web" / "new.py").exists())
            self.assertFalse(updater.read_json(self.fd, updater.PENDING))
            self.assertEqual((self.data_root / "config.yaml").read_text(encoding="utf-8"), "original")
            self.assertFalse((self.data_root / "secrets" / "wifi.psk").exists())

    def test_system_changes_apply_without_automatic_rollback(self):
        self.bad_unit = True
        with patch.object(updater, "command", side_effect=self.command), \
             patch.object(updater, "restart"), patch.object(updater, "health"):
            updater.apply(self.fd)
            self.assertTrue(self.install.is_symlink())
            self.assertEqual((self.systemd / "gsmgw-web.service").read_text(), "changed")
            self.assertTrue(updater.read_json(self.fd, updater.MANUAL))
            self.assertTrue(updater.restore(self.fd, boot=False, manual=True))
            self.assertEqual((self.systemd / "gsmgw-web.service").read_text(), "unit")
        self.assertFalse(updater.read_json(self.fd, updater.PENDING))

    def test_new_unit_is_installed_and_enabled(self):
        self.new_unit = True
        with patch.object(updater, "command", side_effect=self.command), \
             patch.object(updater, "restart"), patch.object(updater, "health"):
            updater.apply(self.fd)
        self.assertTrue((self.systemd / "gsmgw-new.service").is_file())
        self.assertIn(["systemctl", "enable", "--now", "gsmgw-new.service"], self.commands)

    def test_locally_modified_system_file_is_not_overwritten(self):
        self.bad_unit = True
        (self.systemd / "gsmgw-web.service").write_text("custom", encoding="utf-8")
        with patch.object(updater, "command", side_effect=self.command):
            with self.assertRaisesRegex(updater.UpdateError, "изменён вручную"):
                updater.apply(self.fd)
        self.assertEqual((self.systemd / "gsmgw-web.service").read_text(), "custom")
        self.assertFalse(self.install.is_symlink())

    def test_system_file_line_endings_do_not_trigger_a_change(self):
        candidate = self.root / "candidate"
        shutil.copytree(self.install, candidate)
        (self.install / "systemd" / "gsmgw-web.service").write_bytes(b"unit\r\n")
        (self.systemd / "gsmgw-web.service").write_bytes(b"unit\r\n")
        (candidate / "systemd" / "gsmgw-web.service").write_bytes(b"unit\n")
        backup, early, late = updater.host_changes(self.install, candidate)
        self.assertEqual((backup, early, late), ({}, [], []))

    def test_dependency_failure_does_not_change_live_version(self):
        self.fail_dependencies = True
        with patch.object(updater, "command", side_effect=self.command):
            with self.assertRaisesRegex(updater.UpdateError, "dependency failure"):
                updater.apply(self.fd)
        self.assertFalse(self.install.is_symlink())
        self.assertFalse(updater.read_json(self.fd, updater.PENDING))

    def test_failed_download_restores_restrictive_umask(self):
        previous_umask = os.umask(0o077)
        try:
            with patch.object(updater, "command", side_effect=updater.UpdateError("download failed")):
                with self.assertRaisesRegex(updater.UpdateError, "download failed"):
                    updater.apply(self.fd)
            self.assertEqual(os.umask(0o077), 0o077)
        finally:
            os.umask(previous_umask)

    def test_low_disk_space_fails_before_download(self):
        with patch.object(updater.shutil, "disk_usage", return_value=SimpleNamespace(free=1)), \
             patch.object(updater, "command", side_effect=self.command):
            with self.assertRaisesRegex(updater.UpdateError, "Недостаточно места"):
                updater.apply(self.fd)
        self.assertFalse(any(args[:2] == ["git", "clone"] for args in self.commands))
        self.assertFalse(self.install.is_symlink())

    def test_space_threshold_uses_exact_free_bytes(self):
        with patch.object(updater.shutil, "disk_usage", return_value=SimpleNamespace(free=511)):
            with self.assertRaises(updater.UpdateError):
                updater.require_space(512)
        with patch.object(updater.shutil, "disk_usage", return_value=SimpleNamespace(free=512)):
            updater.require_space(512)

    def test_only_owned_marked_abandoned_download_is_pruned(self):
        self.releases.mkdir()
        marked = self.releases / "download-abcdefgh"
        untouched = self.releases / "download-ijklmnop"
        marked.mkdir()
        untouched.mkdir()
        (marked / ".gsmgw-download").write_bytes(b"gsmgw-download-v1\n")
        updater.prune_releases(set())
        self.assertFalse(marked.exists())
        self.assertTrue(untouched.exists())

    def test_invalid_system_unit_does_not_change_live_files(self):
        self.bad_unit = True
        self.fail_unit_validation = True
        with patch.object(updater, "command", side_effect=self.command):
            with self.assertRaisesRegex(updater.UpdateError, "invalid unit"):
                updater.apply(self.fd)
        self.assertEqual((self.systemd / "gsmgw-web.service").read_text(), "unit")
        self.assertFalse(self.install.is_symlink())

    def test_dependency_changes_use_new_venv_without_automatic_rollback(self):
        self.changed_dependencies = True
        previous_umask = os.umask(0o077)
        try:
            with patch.object(updater, "command", side_effect=self.command), \
                 patch.object(updater, "restart"), patch.object(updater, "health"):
                updater.apply(self.fd)
        finally:
            os.umask(previous_umask)
        self.assertTrue(any("pip" in args and "--no-cache-dir" in args for args in self.commands))
        self.assertEqual((self.install / "venv" / "bin").stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.install / "venv" / "bin" / "python").stat().st_mode & 0o777, 0o644)
        self.assertEqual((self.data / updater.BACKUP).stat().st_mode & 0o777, 0o600)
        self.assertTrue(updater.read_json(self.fd, updater.MANUAL))
        self.assertFalse(updater.read_json(self.fd, updater.PENDING))

    def test_system_failure_after_activation_does_not_automatically_revert(self):
        self.bad_unit = True
        with patch.object(updater, "command", side_effect=self.command), \
             patch.object(updater, "restart", side_effect=updater.UpdateError("restart failure")):
            with self.assertRaisesRegex(updater.UpdateError, "автоматический откат.*отключён"):
                updater.apply(self.fd)
        self.assertTrue(self.install.is_symlink())
        self.assertTrue(updater.read_json(self.fd, updater.MANUAL))
        self.assertFalse(updater.read_json(self.fd, updater.PENDING))
        self.assertEqual((self.systemd / "gsmgw-web.service").read_text(), "changed")

    def test_interrupted_system_change_is_restored_before_activation(self):
        self.bad_unit = True
        with patch.object(updater, "command", side_effect=self.command), \
             patch.object(updater, "switch_to", side_effect=SystemExit("power loss")):
            with self.assertRaises(SystemExit):
                updater.apply(self.fd)
        with patch.object(updater, "command", side_effect=self.command):
            self.assertTrue(updater.restore(self.fd, boot=True))
        self.assertEqual((self.systemd / "gsmgw-web.service").read_text(), "unit")
        self.assertTrue((self.install / "gsmgw" / "web" / "old.py").exists())

    def test_failed_restart_restores_original(self):
        with patch.object(updater, "command", side_effect=self.command), \
             patch.object(updater, "restart", side_effect=[updater.UpdateError("restart failed"), None]):
            with self.assertRaisesRegex(updater.UpdateError, "restart failed"):
                updater.apply(self.fd)
            self.assertTrue((self.install / "gsmgw" / "web" / "old.py").exists())
            self.assertFalse(updater.read_json(self.fd, updater.PENDING))

    def test_interruption_after_move_recovers_at_boot(self):
        with patch.object(updater, "command", side_effect=self.command), \
             patch.object(updater, "switch_to", side_effect=SystemExit("power loss")):
            with self.assertRaises(SystemExit):
                updater.apply(self.fd)
        self.assertFalse(self.install.exists())
        self.assertTrue(updater.read_json(self.fd, updater.PENDING))
        self.assertTrue(updater.restore(self.fd, boot=True))
        self.assertTrue((self.install / "gsmgw" / "web" / "old.py").exists())

    def test_real_git_checkout_copies_repository_files(self):
        import pwd

        try:
            unprivileged = pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("Требуется непривилегированный пользователь nobody")
        self.root.chmod(0o755)
        (self.install / "venv" / "bin" / "python").chmod(0o755)
        self.releases.mkdir(mode=0o700)
        repository = self.root / "repository"
        shutil.copytree(self.install, repository, ignore=shutil.ignore_patterns("venv"))
        (repository / "README.md").write_text("new readme", encoding="utf-8")
        for args in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "add", "."],
            ["git", "-c", "user.name=Update Test", "-c", "user.email=update@example.invalid",
             "commit", "-q", "-m", "test"],
        ):
            subprocess.run(args, cwd=repository, check=True, capture_output=True)
        original_command = updater.command

        def commands(args, **kwargs):
            self.commands.append(args)
            if args[0] == "git":
                return original_command(args, **kwargs)
            if args[0] == "systemd-run":
                candidate = Path(next(arg.removeprefix("WorkingDirectory=") for arg in args
                                      if arg.startswith("WorkingDirectory=")))
                subprocess.run(
                    ["/bin/sh", "-c", 'cd "$1" && test -r README.md && test -x venv/bin/python',
                     "sh", str(candidate)],
                    user=unprivileged.pw_uid, group=unprivileged.pw_gid, extra_groups=(),
                    check=True, capture_output=True,
                )
            return ""

        previous_umask = os.umask(0o077)
        try:
            with patch.object(updater, "source", return_value=(repository.as_uri(), "main")), \
                 patch.object(updater, "command", side_effect=commands), \
                 patch.object(updater, "restart"), patch.object(updater, "health"):
                updater.apply(self.fd)
            self.assertEqual(os.umask(0o077), 0o077)
        finally:
            os.umask(previous_umask)
        self.assertEqual((self.install / "README.md").read_text(encoding="utf-8"), "new readme")
        self.assertTrue(updater.read_json(self.fd, updater.PENDING))
        self.assertEqual((self.data / updater.BACKUP).stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
