from pathlib import Path
import hashlib
import json
import logging
import os
import subprocess
import sys
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from moonlyrics import storage


def launcher_test_root():
    root = Path(os.environ["LOCALAPPDATA"]) / "Temp" / "moonlyrics-v02-build"
    root.mkdir(parents=True, exist_ok=True)
    return root


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.preferred = self.root / "AppData" / "MoonLyrics"
        self.application = self.root / "portable-app"
        self.portable = self.application / "MoonLyrics-data"

    def test_uses_normal_profile_without_leaving_probe_files(self):
        self.assertEqual(storage.data_directory(self.preferred, self.application), self.preferred)
        self.assertEqual(list(self.preferred.iterdir()), [])
        self.assertFalse(self.portable.exists())

    def test_single_file_payload_keeps_its_profile_beside_the_outer_executable(self):
        self.application.mkdir()
        payload = self.root / 'disposable' / 'MoonLyrics.exe'
        actual = storage.application_directory(payload, self.root, frozen=True,
                                               launcher_directory=str(self.application))
        self.assertEqual(actual, self.application)
        self.assertEqual(storage.application_directory(payload, self.root, frozen=False,
                         launcher_directory=str(self.application)), self.root)
        for invalid in ('relative-folder', str(self.root / 'missing'), None):
            self.assertEqual(storage.application_directory(payload, self.root, frozen=True,
                             launcher_directory=invalid), payload.parent)

    def test_access_denied_falls_back_to_a_real_writable_portable_folder(self):
        original = storage._check_writable
        def check(directory):
            if directory == self.preferred:
                raise PermissionError("access denied")
            return original(directory)
        with patch.object(storage, "_check_writable", side_effect=check):
            self.assertEqual(storage.data_directory(self.preferred, self.application), self.portable)
        (self.portable / "settings.json").write_text('{"appearance_mode":"night"}', encoding="utf-8")
        # A later launch keeps the same profile even if AppData becomes writable.
        self.assertEqual(storage.data_directory(self.preferred, self.application), self.portable)
        self.assertIn("night", (self.portable / "settings.json").read_text(encoding="utf-8"))

    def test_unwritable_portable_profile_can_fall_back_to_normal_profile(self):
        self.portable.mkdir(parents=True)
        original = storage._check_writable
        def check(directory):
            if directory == self.portable:
                raise PermissionError("access denied")
            return original(directory)
        with patch.object(storage, "_check_writable", side_effect=check):
            self.assertEqual(storage.data_directory(self.preferred, self.application), self.preferred)

    def test_reports_an_actionable_error_if_neither_folder_is_writable(self):
        with patch.object(storage, "_check_writable", side_effect=PermissionError("access denied")):
            with self.assertRaisesRegex(OSError, "extract it to a writable folder"):
                storage.data_directory(self.preferred, self.application)

    def test_file_access_denied_has_only_one_attempt_per_directory(self):
        with patch.object(Path, "open", side_effect=PermissionError("access denied")) as create:
            with self.assertRaises(OSError):
                storage.data_directory(self.preferred, self.application)
        self.assertEqual(create.call_count, 2)

    def test_atomic_write_creates_parent_and_replaces_existing_utf8_file(self):
        path = self.root / "settings" / "settings.json"
        storage.atomic_write_text(path, "旧设置")
        storage.atomic_write_text(path, "새 설정")
        self.assertEqual(path.read_text(encoding="utf-8"), "새 설정")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_atomic_write_cleans_temporary_file_and_preserves_target_on_failure(self):
        path = self.root / "settings.json"
        path.write_text("original", encoding="utf-8")
        with patch.object(storage.os, "replace", side_effect=PermissionError("locked")) as replace:
            with self.assertRaises(PermissionError):
                storage.atomic_write_text(path, "new")
        source, destination = replace.call_args.args
        self.assertEqual((source.parent, destination), (path.parent, path))
        self.assertFalse(source.exists())
        self.assertEqual(path.read_text(encoding="utf-8"), "original")

    @unittest.skipUnless(sys.platform == "win32", "Windows app logging")
    def test_logging_rotates_with_three_backups_and_reuses_the_active_handler(self):
        from moonlyrics.windows import app

        logger = logging.Logger("test_moonlyrics")
        self.addCleanup(lambda: [handler.close() for handler in logger.handlers])
        with patch.object(app.windows, "LOG", logger):
            app.configure_logging(self.root)
            handler, = logger.handlers
            self.assertIsInstance(handler, app.RotatingFileHandler)
            self.assertEqual((handler.maxBytes, handler.backupCount, handler.encoding), (2 * 1024 * 1024, 3, "utf-8"))
            app.configure_logging(self.root)
            self.assertEqual(logger.handlers, [handler])
            path = self.root / "MoonLyrics.log"
            handler.stream.write("x" * handler.maxBytes)
            handler.flush()
            logger.info("新日志")
            self.assertIn("新日志", path.read_text(encoding="utf-8"))
            self.assertEqual((self.root / "MoonLyrics.log.1").stat().st_size, 2 * 1024 * 1024)
            self.application.mkdir()
            app.configure_logging(self.application)
            self.assertEqual(len(logger.handlers), 1)
            self.assertIsNone(handler.stream)


@unittest.skipUnless(sys.platform == "win32", "Windows single-file launcher")
class LauncherCacheTests(unittest.TestCase):
    version = "0.2.0-test.4"

    @classmethod
    def setUpClass(cls):
        compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        if not compiler.is_file():
            raise unittest.SkipTest("Windows .NET Framework C# compiler unavailable")
        temporary = tempfile.TemporaryDirectory(prefix="launcher-cache-", dir=launcher_test_root())
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        outer = cls.root / "月光 Outer"
        outer.mkdir()
        cls.launcher = outer / "MoonLyrics 单文件.exe"
        bundle = cls.root / "payload"
        (bundle / "_internal").mkdir(parents=True)
        (bundle / "_internal" / "VERSION").write_text(cls.version, encoding="ascii")
        source = cls.root / "mock.cs"
        source.write_text(
            'using System; using System.IO; using System.Reflection;\n'
            'internal static class Mock { public static int Main(string[] args) {\n'
            '  File.WriteAllLines(args[1], new[] {\n'
            '    Environment.GetEnvironmentVariable("MOONLYRICS_LAUNCHER_DIRECTORY"),\n'
            '    Assembly.GetExecutingAssembly().Location, Environment.CurrentDirectory, args[0], args[2] });\n'
            '  return 23;\n'
            '} }\n', encoding="ascii")
        env = dict(os.environ, TEMP=str(cls.root), TMP=str(cls.root))
        subprocess.run([str(compiler), "/nologo", "/target:exe", "/out:" + str(bundle / "MoonLyrics.exe"),
                        str(source)], env=env, check=True, timeout=30, capture_output=True)
        repo = Path(__file__).resolve().parents[1]
        work = cls.root / "package"
        subprocess.run([sys.executable, "-B", str(repo / "packaging/package_singlefile.py"),
                        "--folder", str(bundle), "--output", str(cls.launcher), "--work", str(work),
                        "--version", cls.version, "--icon", str(repo / "assets/moonlyrics-icon.ico")],
                       env=env, check=True, timeout=30, capture_output=True)
        digest = hashlib.sha256((work / "application.zip").read_bytes()).hexdigest()
        cls.key = f"{cls.version}-{digest[:12]}"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(temporary.cleanup)
        self.appdata = Path(temporary.name)
        self.runtime = self.appdata / "MoonLyrics" / "runtime"
        self.cache = self.runtime / f"cache-{self.key}"
        self.env = dict(os.environ, LOCALAPPDATA=str(self.appdata), TEMP=str(self.appdata), TMP=str(self.appdata))

    def launch(self, report, mode="--startup-probe"):
        argument = 'embedded "quote" and trailing slash\\'
        with subprocess.Popen([str(self.launcher), mode, str(report), argument], env=self.env,
                              cwd=self.appdata, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW) as process:
            try:
                _, error = process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            self.assertEqual(process.returncode, 23, error.decode("utf-8", errors="replace"))
        self.assertEqual(report.read_text(encoding="utf-8").splitlines(),
                         [str(self.launcher.parent), str(self.cache / "MoonLyrics.exe"),
                          str(self.launcher.parent), mode, argument])

    def test_first_launch_extracts_and_second_launch_reuses_the_exact_cache(self):
        self.launch(self.appdata / "first report.txt")
        ready = self.cache / ".ready"
        self.assertEqual(ready.read_text(encoding="ascii"), self.key)
        self.assertEqual((self.cache / "_internal/VERSION").read_text(encoding="ascii"), self.version)
        stamp = ready.stat().st_mtime_ns
        marker = self.cache / "keep.txt"
        marker.touch()
        self.launch(self.appdata / "second report.txt", "--self-test")
        self.assertEqual(ready.stat().st_mtime_ns, stamp)
        self.assertTrue(marker.is_file())
        self.assertEqual(list(self.runtime.iterdir()), [self.cache])

    def test_startup_prunes_stale_directories_and_preserves_active_ones(self):
        stale = [self.runtime / name for name in ("cache-0.1.0-old", "run-stale123", "staging-old")]
        fresh = self.runtime / "staging-fresh"
        active_cache = self.runtime / "cache-0.1.0-inuse"
        active_staging = self.runtime / "staging-inuse"
        for path in (*stale, fresh, active_cache, active_staging):
            path.mkdir(parents=True)
            (path / "keep.txt").touch()
        lease = active_cache / ".ready"
        extraction = active_staging / ".extracting"
        lease.touch()
        extraction.touch()
        past = time.time() - 600
        for path in (stale[-1], active_staging):
            os.utime(path, (past, past))
        with lease.open("rb"), extraction.open("rb"):
            self.launch(self.appdata / "cleanup.txt")
            self.assertTrue(all(not path.exists() for path in stale))
            self.assertTrue(all((path / "keep.txt").is_file() for path in (fresh, active_cache, active_staging)))
            self.assertEqual((self.cache / ".ready").read_text(encoding="ascii"), self.key)

    def test_missing_payload_file_rebuilds_a_cache_even_with_a_valid_sentinel(self):
        self.launch(self.appdata / "first.txt")
        (self.cache / "_internal/VERSION").unlink()
        self.launch(self.appdata / "repaired.txt")
        self.assertEqual((self.cache / "_internal/VERSION").read_text(encoding="ascii"), self.version)
        self.assertEqual(list(self.runtime.iterdir()), [self.cache])

    def test_simultaneous_cold_launches_share_one_promoted_cache(self):
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as pool:
            launches = [pool.submit(self.launch, self.appdata / f"parallel-{index}.txt") for index in range(2)]
            for launch in launches:
                launch.result()
        self.assertEqual(list(self.runtime.iterdir()), [self.cache])


@unittest.skipUnless(os.environ.get("MOONLYRICS_PACKAGED_EXE"), "Opt-in verification of the built Windows EXE")
class PackagedStartupTests(unittest.TestCase):
    def test_copying_only_the_exe_survives_unwritable_temp_and_appdata(self):
        executable = Path(os.environ['MOONLYRICS_PACKAGED_EXE']).resolve()
        with tempfile.TemporaryDirectory(prefix='single-exe-', dir=launcher_test_root()) as directory:
            root = Path(directory)
            copied = root / '月光 Copied app'
            copied.mkdir()
            single = copied / 'MoonLyrics 单文件.exe'
            shutil.copyfile(executable, single)
            self.assertEqual(list(copied.iterdir()), [single])
            blocked = root / 'not-a-directory'
            blocked.write_text('not a writable directory', encoding='utf-8')
            environment = dict(os.environ, TEMP=str(blocked), TMP=str(blocked), LOCALAPPDATA=str(blocked))
            profile = copied / 'MoonLyrics-data'
            cache = None
            for run in range(2):
                report = root / f'月光 startup report {run}.json'
                result = subprocess.run([str(single), '--startup-probe', str(report)],
                                        env=environment, cwd=os.environ['SystemRoot'],
                                        timeout=30, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
                self.assertTrue(report.is_file(), 'The single-file launcher never reached Python')
                data = json.loads(report.read_text(encoding='utf-8'))
                self.assertTrue(data['ok'] and data['bundled_assets'])
                self.assertEqual(Path(data['application_directory']), copied)
                self.assertEqual(Path(data['data_directory']), profile)
                unpacked = Path(data['executable']).parent
                self.assertEqual(unpacked.parent, profile / 'runtime')
                self.assertTrue((unpacked / '.ready').is_file())
                if cache is not None:
                    self.assertEqual(unpacked, cache)
                cache = unpacked
                self.assertFalse((copied / '_internal').exists(), 'The outer EXE depends on a sibling _internal')
                if run == 0:
                    (profile / 'settings.json').write_text('{"appearance_mode":"night"}', encoding='utf-8')
            self.assertIn('night', (profile / 'settings.json').read_text(encoding='utf-8'))

    def test_single_file_uses_writable_appdata_without_requiring_a_writable_working_directory(self):
        executable = Path(os.environ['MOONLYRICS_PACKAGED_EXE']).resolve()
        with tempfile.TemporaryDirectory(prefix='normal-single-exe-', dir=launcher_test_root()) as directory:
            root = Path(directory)
            local = root / 'User AppData'
            temp = root / 'User Temp'
            local.mkdir(); temp.mkdir()
            blocked = root / 'blocked-appdata'
            blocked.write_text('not a directory', encoding='utf-8')
            for index, appdata in enumerate((local, blocked)):
                with self.subTest(appdata_available=appdata == local):
                    # Isolate this check from any portable profile beside the build EXE.
                    copied = root / f'app-{index}'
                    copied.mkdir()
                    single = copied / 'MoonLyrics.exe'
                    shutil.copyfile(executable, single)
                    report = root / f'startup-{index}.json'
                    result = subprocess.run([str(single), '--startup-probe', str(report)],
                        env=dict(os.environ, LOCALAPPDATA=str(appdata), TEMP=str(temp), TMP=str(temp)),
                        cwd=os.environ['SystemRoot'], timeout=30, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
                    data = json.loads(report.read_text(encoding='utf-8'))
                    self.assertTrue(data['ok'])
                    profile = local / 'MoonLyrics' if appdata == local else copied / 'MoonLyrics-data'
                    self.assertEqual(Path(data['data_directory']), profile)
                    unpacked = Path(data['executable']).parent
                    expected = local / 'MoonLyrics' / 'runtime' if appdata == local else temp / 'MoonLyrics-runtime'
                    self.assertEqual(unpacked.parent, expected)
                    self.assertTrue((unpacked / '.ready').is_file())

    def test_starts_with_unmodified_temp_and_appdata_environment(self):
        executable = Path(os.environ["MOONLYRICS_PACKAGED_EXE"]).resolve()
        self.assertTrue(executable.is_file())
        with tempfile.TemporaryDirectory(prefix="packaged-startup-", dir=launcher_test_root()) as directory:
            report = Path(directory) / "result.json"
            # Inherit TEMP, TMP and LOCALAPPDATA exactly as a normal launch does.
            # The self-test does not save preferences or control the user's music.
            result = subprocess.run([str(executable), "--self-test", "--report", str(report)],
                                    timeout=90, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
            self.assertTrue(report.is_file(), "The EXE never reached the application self-test")
            data = json.loads(report.read_text(encoding="utf-8"))
            self.assertTrue(data.get("ok"), data.get("error"))
            self.assertTrue(data["appearance_modes"]["system_theme_follow"])
