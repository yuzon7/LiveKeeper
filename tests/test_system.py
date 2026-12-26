import os
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest import mock

from vodlib import system


def _find_text(root, tag_name):
    for elem in root.iter():
        if elem.tag.rsplit("}", 1)[-1] == tag_name:
            return elem.text or ""
    return None


class SystemAutostartTest(unittest.TestCase):
    def test_decode_output_utf16_utf8_and_chinese(self):
        utf16_bytes = "<?xml version=\"1.0\" encoding=\"UTF-16\"?><Task><Name>測試</Name></Task>".encode("utf-16")
        decoded = system._decode_output(utf16_bytes)
        self.assertIn("<Name>測試</Name>", decoded)
        self.assertFalse(decoded.startswith("\ufeff"))

        utf8_bytes = "已成功建立工作排程".encode("utf-8")
        self.assertEqual(system._decode_output(utf8_bytes), "已成功建立工作排程")

        cp950_bytes = "錯誤：存取被拒".encode("cp950")
        self.assertTrue(system._decode_output(cp950_bytes))

        self.assertEqual(system._decode_output(b""), "")

    def test_build_task_xml_escapes_and_sets_battery_and_runtime_options(self):
        cmd = r"C:\Program Files\Live & Keep\LiveKeeper.exe"
        args = "--tray"
        workdir = r"C:\Program Files\Live & Keep"
        xml_text = system._build_task_xml(user_id="S-1-5-21-1234-5678", exec_parts=(cmd, args, workdir))

        parse_text = xml_text[xml_text.find("?>") + 2:].lstrip()
        root = ET.fromstring(parse_text)

        self.assertEqual(_find_text(root, "Command"), f'"{cmd}"')
        self.assertEqual(_find_text(root, "Arguments"), "--tray")
        self.assertEqual(_find_text(root, "WorkingDirectory"), workdir)
        self.assertEqual(_find_text(root, "DisallowStartIfOnBatteries"), "false")
        self.assertEqual(_find_text(root, "StopIfGoingOnBatteries"), "false")
        self.assertEqual(_find_text(root, "ExecutionTimeLimit"), "PT0S")
        self.assertEqual(_find_text(root, "RunLevel"), "HighestAvailable")
        self.assertEqual(_find_text(root, "LogonType"), "InteractiveToken")
        self.assertEqual(_find_text(root, "Delay"), "PT5S")
        self.assertEqual(_find_text(root, "UserId"), "S-1-5-21-1234-5678")

    def test_set_autostart_creates_utf16_xml_and_cleans_temp_file(self):
        captured = {}
        exe_path = r"C:\Users\Demo User\Desktop\LiveKeeper\LiveKeeper.exe"

        def fake_schtasks(*args):
            if args[:1] == ("/Create",):
                captured["args"] = args
                xml_path = args[args.index("/XML") + 1]
                captured["xml_path"] = xml_path
                with open(xml_path, "rb") as f:
                    raw = f.read()
                captured["raw_bom"] = raw[:2]
                captured["xml_text"] = raw.decode("utf-16")
                return SimpleNamespace(returncode=0, stdout="SUCCESS", stderr="")
            if args[:1] == ("/Query",):
                return SimpleNamespace(returncode=0, stdout=captured["xml_text"], stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(system, "_use_scheduled_task", return_value=True), \
             mock.patch.object(system, "_is_admin", return_value=True), \
             mock.patch.object(system, "_clear_run_key"), \
             mock.patch.object(system, "_task_exec_parts", return_value=(exe_path, "--tray", os.path.dirname(exe_path))), \
             mock.patch.object(system, "_current_user_id", return_value="S-1-5-21-1001"), \
             mock.patch.object(system, "_run_schtasks", side_effect=fake_schtasks), \
             mock.patch.object(system.sys, "frozen", True, create=True):
            system.set_autostart(True)

        self.assertEqual(captured["args"][:3], ("/Create", "/TN", system.TASK_NAME))
        self.assertEqual(captured["args"][3], "/XML")
        self.assertEqual(captured["args"][5], "/F")
        self.assertEqual(captured["raw_bom"], b"\xff\xfe")
        self.assertFalse(os.path.exists(captured["xml_path"]))

    def test_autostart_enabled_matches_case_and_spaces_and_rejects_mismatch(self):
        expected_exe = r"C:\Users\Demo User\Desktop\LiveKeeper\LiveKeeper.exe"
        matching_xml = system._build_task_xml(
            user_id="S-1-5-21-1001",
            exec_parts=(r"c:\Users\Demo User\Desktop\LiveKeeper\livekeeper.exe", "--tray", r"c:\Users\Demo User\Desktop\LiveKeeper"),
        )
        other_xml = system._build_task_xml(
            user_id="S-1-5-21-1001",
            exec_parts=(r"D:\Other\LiveKeeper.exe", "--tray", r"D:\Other"),
        )

        with mock.patch.object(system, "_use_scheduled_task", return_value=True), \
             mock.patch.object(system, "_task_exec_parts", return_value=(expected_exe, "--tray", os.path.dirname(expected_exe))), \
             mock.patch.object(system.sys, "frozen", True, create=True):
            with mock.patch.object(system, "_run_schtasks", return_value=SimpleNamespace(returncode=0, stdout=matching_xml, stderr="")):
                self.assertTrue(system.autostart_enabled())
            with mock.patch.object(system, "_run_schtasks", return_value=SimpleNamespace(returncode=0, stdout=other_xml, stderr="")):
                self.assertFalse(system.autostart_enabled())

    def test_set_autostart_raises_when_post_verify_fails(self):
        def fake_schtasks(*args):
            if args[:1] == ("/Create",):
                return SimpleNamespace(returncode=0, stdout="SUCCESS", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="not found")

        with mock.patch.object(system, "_use_scheduled_task", return_value=True), \
             mock.patch.object(system, "_is_admin", return_value=True), \
             mock.patch.object(system, "_clear_run_key"), \
             mock.patch.object(system, "_run_schtasks", side_effect=fake_schtasks):
            with self.assertRaises(OSError):
                system.set_autostart(True)

    def test_set_autostart_raises_clear_error_without_admin(self):
        with mock.patch.object(system, "_use_scheduled_task", return_value=True), \
             mock.patch.object(system, "_is_admin", return_value=False), \
             mock.patch.object(system, "_clear_run_key"):
            with self.assertRaises(OSError) as ctx:
                system.set_autostart(True)
        self.assertIn("系統管理員權限", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
