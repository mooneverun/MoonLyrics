"""Verify worker publication, backend selection, and native WGC readback."""
from hashlib import blake2b
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

if sys.platform == "win32":
    from moonlyrics import windows_capture as capture


@unittest.skipUnless(sys.platform == "win32", "Windows desktop capture")
class BackendTests(unittest.TestCase):
    def setUp(self):
        def rectangle(hwnd, rect):
            rect._obj.right, rect._obj.bottom = 6, 2
            return True

        def origin(hwnd, point):
            point._obj.x, point._obj.y = 100, 100
            return True

        for mock in (
            patch.object(capture, "client_rect", side_effect=rectangle),
            patch.object(capture, "client_origin", side_effect=origin),
            patch.object(capture, "metrics", side_effect={76: 0, 77: 0, 78: 1920, 79: 1080}.__getitem__),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def region(self, **kwargs):
        region = capture.DesktopRegion(**kwargs)
        self.addCleanup(region.close)
        return region

    def wait_until(self, condition):
        deadline = time.monotonic() + 2
        while not condition():
            self.assertLess(time.monotonic(), deadline, "Capture worker did not respond")
            time.sleep(.005)

    def failed_attempt(self, region):
        try:
            region.capture(123, 0)
        except OSError:
            pass  # The worker can fail before the initial request leaves capture().
        self.wait_until(lambda: region.worker.error is not None)
        with self.assertRaises(OSError):
            region.capture(123, 0)

    def test_worker_packs_and_fingerprints_pixels_without_ui_bytes_comparisons(self):
        class PixelsWithoutEquality(bytes):
            def __ne__(self, other):
                raise AssertionError("Capture compared the full pixel buffers")

            __eq__ = __ne__

        packed = bytes(range(48))
        changed = b"\xff" + packed[1:]
        backend = Mock(spec=capture.CaptureBackend)
        backend.capture.side_effect = [
            (packed[:24] + b"a" * 8 + packed[24:] + b"b" * 8, 32),
            (packed[:24] + b"c" * 8 + packed[24:] + b"d" * 8, 32),
            (PixelsWithoutEquality(changed), 24),
            (PixelsWithoutEquality(changed), 24),
        ]
        hash_threads = []

        def fingerprint(pixels, *, digest_size):
            hash_threads.append(threading.get_ident())
            return blake2b(pixels, digest_size=digest_size)

        region = self.region()
        with patch.object(capture, "MagnificationBackend", return_value=backend), \
                patch.object(capture, "blake2b", side_effect=fingerprint):
            for serial, (pixels, revision) in enumerate(((packed, 1), (packed, 1), (changed, 2), (changed, 2)), 1):
                self.assertIsNone(region.capture(123, 0))
                self.wait_until(lambda: region.worker.latest is not None and region.worker.latest[1] == serial)
                self.assertEqual(region.capture(123, 0, refresh=False), (6, 2, 0))
                job, _, _, digest, duration = region.worker.latest
                self.assertEqual(job, (123, 100, 100, 6, 2))
                self.assertEqual(digest, blake2b(pixels, digest_size=16).digest())
                self.assertEqual(bytes(region.buffer), pixels)
                self.assertEqual(region.revision, revision)
                self.assertEqual(region.capture_ms, duration)
        self.assertNotEqual(region.worker.ident, threading.get_ident())
        self.assertEqual(hash_threads, [region.worker.ident] * 4)

    def test_auto_keeps_magnification_until_third_failure_then_uses_wgc(self):
        region = self.region(backend="auto", fallback_after_failures=3)
        shared = self.region(shared_with=region)
        wgc = Mock(spec=capture.CaptureBackend)
        wgc.capture.return_value = bytes(48), 24
        with patch.object(capture, "mag_initialize", return_value=False) as initialize, \
                patch.object(capture, "WgcBackend") as factory:
            factory.is_supported.return_value = True
            factory.return_value = wgc
            for _ in range(3):
                self.failed_attempt(region)
                self.assertEqual(region.backend_name, "magnification")
                self.assertEqual(shared.backend_name, "magnification")
                factory.is_supported.assert_not_called()
                region.reset()
            with self.assertLogs("moonlyrics", level="WARNING") as logs:
                self.assertIsNone(region.capture(123, 0))
            self.assertIn("after 3 failed attempts", logs.output[0])
            self.wait_until(lambda: region.worker.latest is not None)
            self.assertEqual(region.capture(123, 0, refresh=False), (6, 2, 0))
            self.assertEqual(region.backend_name, "wgc")
            self.assertEqual(shared.backend_name, "wgc")
            self.assertEqual(initialize.call_count, 3)
            factory.is_supported.assert_called_once()
            wgc.start.assert_called_once()
            self.assertTrue(region.close())
            wgc.close.assert_called_once()

    def test_auto_retries_magnification_if_wgc_is_unsupported(self):
        region = self.region()
        with patch.object(capture, "mag_initialize", return_value=False) as initialize, \
                patch.object(capture, "WgcBackend") as factory:
            factory.is_supported.return_value = False
            for _ in range(4):
                self.failed_attempt(region)
                self.assertEqual(region.backend_name, "magnification")
                region.reset()
            self.assertEqual(initialize.call_count, 4)
            factory.is_supported.assert_called_once()
            factory.assert_not_called()

    def test_success_breaks_the_failure_streak(self):
        region = self.region(fallback_after_failures=2)
        mag = Mock(spec=capture.CaptureBackend)
        mag.capture.return_value = bytes(48), 24
        with patch.object(capture, "mag_initialize", return_value=False), \
                patch.object(capture.WgcBackend, "is_supported", return_value=True) as supported:
            self.failed_attempt(region)
            region.reset()
            with patch.object(capture, "MagnificationBackend", return_value=mag):
                self.assertIsNone(region.capture(123, 0))
                self.wait_until(lambda: region.worker.latest is not None)
                self.assertEqual(region.capture(123, 0, refresh=False), (6, 2, 0))
                region.reset()
            self.failed_attempt(region)
            region.reset()
            self.failed_attempt(region)
            self.assertEqual(region.backend_name, "magnification")
            supported.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "Windows Graphics Capture")
class WgcSmokeTests(unittest.TestCase):
    def test_real_monitor_crop_and_close(self):
        if not capture.WgcBackend.is_supported():
            self.skipTest("Windows Graphics Capture is unsupported")
        backend = capture.WgcBackend()
        self.assertFalse(backend.supports_local_exclusion)
        for dimensions in ((71, 53), (33, 21)):
            try:
                backend.start()
                width, height = dimensions
                raw, stride = backend.capture(0, 32, 32, width, height, ())
                self.assertIsInstance(raw, bytes)
                self.assertGreaterEqual(stride, width * 4)
                self.assertEqual(len(raw), stride * height)
                self.assertEqual(raw[(height // 2) * stride + (width // 2) * 4 + 3], 255)
            finally:
                backend.close()
        backend.close()
