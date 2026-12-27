import logging
import os
import queue
import shutil
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from unittest import mock

from vodlib import logs, system, tray


class FakeRegKey:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class SystemAutostartTest(unittest.TestCase):
    def test_dpapi_roundtrip_and_edge_cases(self):
        secret = "twitch_auth_token_測試_12345"
        encrypted = system.protect_secret(secret)
        self.assertTrue(encrypted.startswith("dpapi:"))
        self.assertNotIn(secret, encrypted)
        self.assertEqual(system.protect_secret(encrypted), encrypted)
        self.assertEqual(system.unprotect_secret(encrypted), secret)

        # 空值與舊版明文相容
        self.assertEqual(system.protect_secret(""), "")
        self.assertEqual(system.unprotect_secret(""), "")
        self.assertEqual(system.unprotect_secret("legacy_plain_token"), "legacy_plain_token")

        # 毀損資料應回傳空字串，不應崩潰
        self.assertEqual(system.unprotect_secret("dpapi:!!!not_base64!!!"), "")
        self.assertEqual(system.unprotect_secret("dpapi:AAAA"), "")

    def test_commands_match_case_and_spaces(self):
        expected = r'"C:\Users\Demo User\Desktop\LiveKeeper\LiveKeeper.exe" --tray'
        same = r'"c:\users\demo user\Desktop\LiveKeeper\livekeeper.exe" --tray'
        other = r'"D:\Other\LiveKeeper.exe" --tray'
        no_tray = r'"C:\Users\Demo User\Desktop\LiveKeeper\LiveKeeper.exe"'
        self.assertTrue(system._commands_match(same, expected))
        self.assertFalse(system._commands_match(other, expected))
        self.assertFalse(system._commands_match(no_tray, expected))

    def test_autostart_uses_hkcu_run_without_admin_and_cleans_legacy(self):
        store = {system.LEGACY_RUN_NAME: r'"C:\Old\pythonw.exe" "C:\Old\main.py" --tray'}
        expected_cmd = r'"C:\Users\Demo User\Desktop\LiveKeeper\LiveKeeper.exe" --tray'

        def fake_open_key(_hive, _subkey, _reserved=0, _access=0):
            return FakeRegKey(store)

        def fake_query(key, name):
            if name not in key.store:
                raise FileNotFoundError(name)
            return key.store[name], system.winreg.REG_SZ

        def fake_set(key, name, _reserved, _reg_type, value):
            key.store[name] = value

        def fake_delete(key, name):
            if name not in key.store:
                raise FileNotFoundError(name)
            del key.store[name]

        with mock.patch.object(system.winreg, "OpenKey", side_effect=fake_open_key), \
             mock.patch.object(system.winreg, "QueryValueEx", side_effect=fake_query), \
             mock.patch.object(system.winreg, "SetValueEx", side_effect=fake_set), \
             mock.patch.object(system.winreg, "DeleteValue", side_effect=fake_delete), \
             mock.patch.object(system, "_start_command", return_value=expected_cmd), \
             mock.patch.object(system, "_clear_legacy_scheduled_task") as clear_task:
            self.assertFalse(system.autostart_enabled())

            system.set_autostart(True)
            self.assertEqual(store.get(system.RUN_NAME), expected_cmd)
            self.assertNotIn(system.LEGACY_RUN_NAME, store)
            self.assertTrue(system.autostart_enabled())
            clear_task.assert_called_once_with(allow_elevate=True)

            system.set_autostart(False)
            self.assertNotIn(system.RUN_NAME, store)
            self.assertFalse(system.autostart_enabled())
            self.assertEqual(clear_task.call_count, 2)

    def test_clear_legacy_scheduled_task_handles_absent_and_elevated_cleanup(self):
        from types import SimpleNamespace
        # 沒有舊排程時不該呼叫 schtasks /Delete 也不該提權
        with mock.patch.object(system, "_legacy_scheduled_task_exists", return_value=False), \
             mock.patch.object(system.subprocess, "run") as run_mock, \
             mock.patch.object(system.ctypes.windll.shell32, "ShellExecuteW") as shell_mock:
            self.assertTrue(system._clear_legacy_scheduled_task(allow_elevate=True))
            run_mock.assert_not_called()
            shell_mock.assert_not_called()

        # 一般權限刪除失敗 (Access Denied) 且允許提權時，觸發一次 runas 清除舊管理員排程
        with mock.patch.object(system, "_legacy_scheduled_task_exists", side_effect=[True, False]), \
             mock.patch.object(system.subprocess, "run", return_value=SimpleNamespace(returncode=1)), \
             mock.patch.object(system.ctypes.windll.shell32, "ShellExecuteW") as shell_mock:
            self.assertTrue(system._clear_legacy_scheduled_task(allow_elevate=True))
            shell_mock.assert_called_once()
            self.assertEqual(shell_mock.call_args[0][1], "runas")


class LogsTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="vodlogs_")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        logger = logging.getLogger("livekeeper")
        for handler in list(logger.handlers):
            if getattr(handler, "_livekeeper_rotating", False):
                logger.removeHandler(handler)
                handler.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_redact_secrets_masks_all_patterns(self):
        sample = (
            'Authorization: OAuth super_secret_oauth '
            'Cookie: auth-token=cookie_secret_123; other=ok '
            '{"auth_token": "json_secret_456"} '
            'https://usher.ttvnw.net/vod/1.m3u8?token=eyJabc123&sig=deadbeef99&allow_source=true '
            'saved=dpapi:AQAAANCMnd8BFdERjHoAwE/Cl+sBAAAA'
        )
        redacted = logs.redact_secrets(sample)
        for secret in ("super_secret_oauth", "cookie_secret_123", "json_secret_456",
                       "eyJabc123", "deadbeef99", "AQAAANCMnd8BFdERjHoAwE"):
            self.assertNotIn(secret, redacted)
        self.assertIn("OAuth ***", redacted)
        self.assertIn("auth-token=***", redacted)
        self.assertIn('"auth_token": "***"', redacted)
        self.assertIn("token=***", redacted)
        self.assertIn("sig=***", redacted)
        self.assertIn("dpapi:***", redacted)
        self.assertIn("allow_source=true", redacted)

    def test_setup_logging_rotating_file_idempotent_and_redacts(self):
        # setup_logging 尚未呼叫時 get_logger 也應安全可用
        pre_logger = logs.get_logger("livekeeper.pre")
        pre_logger.info("before setup")

        logger1 = logs.setup_logging(self.root)
        logger2 = logs.setup_logging(self.root)
        self.assertIs(logger1, logger2)
        rotating = [h for h in logger1.handlers if isinstance(h, RotatingFileHandler)]
        self.assertEqual(len(rotating), 1)
        self.assertEqual(rotating[0].maxBytes, 1_048_576)
        self.assertEqual(rotating[0].backupCount, 3)

        child = logs.get_logger("livekeeper.jobs")
        child.warning("Request failed: OAuth tok_abc https://u?token=tok_xyz&sig=sig_999")
        try:
            raise RuntimeError("boom auth-token=exc_secret dpapi:ENCBLOB123")
        except RuntimeError:
            child.exception("Crash while fetching")

        for h in rotating:
            h.flush()
        log_path = os.path.join(self.root, "logs", "livekeeper.log")
        self.assertTrue(os.path.isfile(log_path))
        with open(log_path, encoding="utf-8") as f:
            content = f.read()
        for secret in ("tok_abc", "tok_xyz", "sig_999", "exc_secret", "ENCBLOB123"):
            self.assertNotIn(secret, content)
        self.assertIn("OAuth ***", content)
        self.assertIn("token=***", content)
        self.assertIn("sig=***", content)
        self.assertIn("auth-token=***", content)
        self.assertIn("dpapi:***", content)


class TrayBehaviorTest(unittest.TestCase):
    def _make_bare_tray(self, on_endsession=None):
        t = tray.Tray.__new__(tray.Tray)
        t.events = queue.Queue()
        t._messages = queue.Queue()
        t._tip = "LiveKeeper"
        t._window = 1234
        t._icon = 5678
        t._on_endsession = on_endsession
        t._endsession_called = False
        t.visible = False
        t._taskbar_created = 0xC123
        return t

    def test_endsession_and_queryendsession(self):
        calls = []
        t = self._make_bare_tray(on_endsession=lambda: calls.append("called"))

        self.assertEqual(t._handle(1234, tray.WM_QUERYENDSESSION, 0, 0), 1)

        # wparam == 0 (關機取消) 不應觸發關閉
        self.assertEqual(t._handle(1234, tray.WM_ENDSESSION, 0, 0), 0)
        self.assertTrue(t.events.empty())
        self.assertEqual(calls, [])

        # wparam != 0 應送出 endsession 事件並只呼叫一次 callback
        self.assertEqual(t._handle(1234, tray.WM_ENDSESSION, 1, 0), 0)
        self.assertEqual(t._handle(1234, tray.WM_ENDSESSION, 1, 0), 0)
        self.assertEqual(calls, ["called"])
        self.assertEqual(t.events.get_nowait(), "endsession")

    def test_endsession_callback_exception_is_swallowed(self):
        def boom():
            raise RuntimeError("callback failure")

        t = self._make_bare_tray(on_endsession=boom)
        self.assertEqual(t._handle(1234, tray.WM_ENDSESSION, 1, 0), 0)
        self.assertEqual(t.events.get_nowait(), "endsession")

    def test_taskbar_created_recovers_visible(self):
        t = self._make_bare_tray()
        t.visible = False
        with mock.patch.object(tray._shell, "Shell_NotifyIconW", return_value=1) as notify_mock:
            res = t._handle(1234, t._taskbar_created, 0, 0)
        self.assertEqual(res, 0)
        self.assertTrue(t.visible)
        notify_mock.assert_called_once()

    def test_initial_add_retries_until_explorer_ready(self):
        results = iter([0, 0, 1])

        def fake_add(*_args):
            return next(results)

        with mock.patch.object(tray.Tray, "_ADD_RETRY_DELAY", 0.0), \
             mock.patch.object(tray._kernel, "GetModuleHandleW", return_value=1), \
             mock.patch.object(tray._user, "RegisterClassW", return_value=1), \
             mock.patch.object(tray._user, "RegisterWindowMessageW", return_value=0xC123), \
             mock.patch.object(tray, "_load_icon", return_value=1), \
             mock.patch.object(tray._user, "CreateWindowExW", return_value=99), \
             mock.patch.object(tray._shell, "Shell_NotifyIconW", side_effect=fake_add) as notify_mock, \
             mock.patch.object(tray._user, "GetMessageW", return_value=0):
            t = tray.Tray("LiveKeeper")
            t._thread.join(2)
        self.assertTrue(t.visible)
        self.assertEqual(notify_mock.call_count, 3)


if __name__ == "__main__":
    unittest.main()
