"""Exercise the real local IPC and the startup guard's profile scope."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

if sys.platform == "win32":
    from PyQt6.QtTest import QSignalSpy, QTest
    from PyQt6.QtWidgets import QApplication
    from moonlyrics.windows import app, single_instance


@unittest.skipUnless(sys.platform == "win32", "Windows startup integration")
class SingleInstanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.profile = Path(folder.name)
        self.primary = self.instance(self.profile)

    def instance(self, directory):
        guard = single_instance.SingleInstance(directory)
        self.addCleanup(guard.close)
        return guard

    def test_secondary_process_sends_show_settings_and_exits_zero(self):
        self.assertTrue(self.primary.start())
        wake = QSignalSpy(self.primary.show_settings)
        script = (
            "import sys; from pathlib import Path; "
            "from PyQt6.QtCore import QCoreApplication; "
            "from moonlyrics.windows.single_instance import SingleInstance; "
            "app = QCoreApplication([]); guard = SingleInstance(Path(sys.argv[1])); "
            "sys.exit(int(guard.start()))"
        )
        command = [sys.executable, "-B", "-c", script, str(self.profile)]
        with subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1], stderr=subprocess.PIPE) as process:
            try:
                received = wake.wait(5000)
                _, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, stderr.decode(errors="replace"))
                self.assertTrue(received)
            finally:
                if process.poll() is None:
                    process.kill()
        QTest.qWait(25)
        self.assertEqual(len(wake), 1)

    def test_profile_paths_are_casefolded_and_other_profiles_can_listen(self):
        case_variant = self.instance(self.profile.with_name(self.profile.name.upper()))
        self.assertEqual(self.primary.name, case_variant.name)
        self.assertTrue(self.primary.start())
        other = self.instance(self.profile / "other-profile")
        self.assertNotEqual(self.primary.name, other.name)
        self.assertTrue(other.start())

    def test_closing_the_primary_releases_socket_and_mutex(self):
        self.assertTrue(self.primary.start())
        self.primary.close()
        self.assertFalse(self.primary.server.isListening())
        self.assertTrue(self.instance(self.profile).start())

    def test_stale_server_is_removed_only_after_confirming_no_listener(self):
        server = Mock()
        server.listen.side_effect = [False, True]
        server.serverError.return_value = single_instance.QAbstractSocket.SocketError.AddressInUseError
        with patch.object(self.primary, "server", server), \
                patch.object(self.primary, "notify_primary", return_value=False) as probe, \
                patch.object(single_instance.QLocalServer, "removeServer") as remove:
            def confirm(name):
                probe.assert_called_once()
                self.assertEqual(name, self.primary.name)
            remove.side_effect = confirm
            self.assertTrue(self.primary.start())
            remove.assert_called_once()
        self.primary.close()
        with patch.object(self.primary, "notify_primary", side_effect=OSError("connect timed out")), \
                patch.object(single_instance.QLocalServer, "removeServer") as remove:
            with self.assertRaisesRegex(OSError, "timed out"):
                self.primary.start()
            remove.assert_not_called()

    def launch(self, *args, instance, run):
        with patch.object(sys, "argv", ["MoonLyrics", *args]), \
                patch.object(app.windows, "APP_DIR"), patch.object(app.system, "APP_DIR"), \
                patch.object(app.windows, "data_directory", return_value=self.profile), \
                patch.object(app, "QApplication", return_value=self.app), \
                patch.object(app, "SingleInstance", instance), patch.object(app, "run", run), \
                patch.object(app, "configure_logging"):
            return app.main()

    def test_cli_modes_bypass_the_guard(self):
        instance, run = Mock(), Mock(return_value=0)
        probes = (("--self-test",), ("--media-probe",), ("--lyrics-probe", "Song", "Artist", "120"),
                  ("--startup-probe", str(self.profile / "startup.json")))
        for args in probes:
            with self.subTest(args=args):
                self.assertEqual(self.launch(*args, instance=instance, run=run), 0)
        instance.assert_not_called()
        self.assertEqual(run.call_count, 3)
        self.assertTrue((self.profile / "startup.json").is_file())

    def test_secondary_launch_never_enters_gui_startup(self):
        instance, run = Mock(), Mock()
        instance.return_value.start.return_value = False
        self.assertEqual(self.launch(instance=instance, run=run), 0)
        instance.assert_called_once_with(self.profile)
        instance.return_value.close.assert_called_once()
        run.assert_not_called()

    def test_single_instance_startup_failure_uses_saved_language(self):
        (self.profile / "settings.json").write_text(json.dumps({"language": "ja"}), encoding="utf-8")
        instance, run = Mock(), Mock()
        instance.return_value.start.side_effect = OSError("Internal Qt socket diagnostic")
        with patch.object(app.QMessageBox, "critical") as message, patch.object(app.windows.LOG, "exception"):
            self.assertEqual(self.launch(instance=instance, run=run), 1)
        self.assertEqual(message.call_args.args[1:], (
            "MoonLyrics を起動できません", "MoonLyrics とのローカル通信を確立できませんでした。もう一度お試しください。"))
        instance.return_value.close.assert_called_once()
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
