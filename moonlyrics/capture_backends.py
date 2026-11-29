"""Capture backend contract and ctypes bindings for Windows Graphics Capture."""
from abc import ABC, abstractmethod
import ctypes as C
from ctypes import wintypes as W
import logging
import sys
import time
from uuid import UUID


def api(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, args
    return fn


class GUID(C.Structure):
    _fields_ = [("a", W.DWORD), ("b", W.WORD), ("c", W.WORD), ("d", C.c_ubyte * 8)]


class CaptureBackend(ABC):
    """Own native capture resources on the thread that calls start and close."""
    name: str
    supports_local_exclusion: bool

    @abstractmethod
    def start(self):
        pass

    @abstractmethod
    def capture(self, hwnd, x, y, width, height, excluded_windows) -> tuple[bytes, int]:
        """Return top-down BGRA bytes and their row stride."""

    @abstractmethod
    def close(self):
        pass

    def process_events(self):
        """Dispatch native window messages for backends that own a window."""


_LOG = logging.getLogger("moonlyrics")
_PTR = C.c_void_p
_OUT = C.POINTER(_PTR)
_HR = C.c_long
_IID = C.POINTER(GUID)
_BGRA8 = 87  # DXGI_FORMAT_B8G8R8A8_UNORM, also the WinRT DirectXPixelFormat value.

# Windows SDK ABI interface IDs (the capture interfaces live in
# windows.graphics.capture.h and windows.graphics.capture.interop.h).
_ITEM_INTEROP = "3628e81b-3cac-4c60-b7f4-23ce0e0c3356"
_ITEM = "79c3f95b-31f7-4ec2-a464-632ef5d30760"
_POOL_STATICS2 = "589b103f-6bbc-5df5-a991-02e28b3b66d5"
_SESSION_STATICS = "2224a540-5974-49aa-b232-0882536f4cb5"
_SESSION2 = "2c39ae40-7d2e-5044-804e-8b6799d4cf9e"
_DXGI_DEVICE = "54ec77fa-1377-44e6-8c32-88fd5f44c84c"
_DXGI_ACCESS = "a9b3d012-3df2-4ee3-b8d1-8695f457d3c1"
_TEXTURE2D = "6f15aaf2-d208-4e89-9ab4-489535d34f9c"
_CLOSABLE = "30d5a829-7fa4-4026-83bb-d75bae4ea99e"
_CAPTURE_NAMESPACE = "Windows.Graphics.Capture."


class _Size(C.Structure):
    _fields_ = [("width", C.c_int32), ("height", C.c_int32)]


class _MonitorInfo(C.Structure):
    _fields_ = [("size", W.DWORD), ("monitor", W.RECT), ("work", W.RECT), ("flags", W.DWORD)]


class _TextureDesc(C.Structure):
    # DXGI_SAMPLE_DESC is represented by its two UINT fields.
    _fields_ = [(field, W.UINT) for field in (
        "width", "height", "mip_levels", "array_size", "format", "sample_count",
        "sample_quality", "usage", "bind_flags", "cpu_access_flags", "misc_flags")]


class _Box(C.Structure):
    _fields_ = [(field, W.UINT) for field in ("left", "top", "front", "right", "bottom", "back")]


class _Mapped(C.Structure):
    _fields_ = [("data", _PTR), ("row_pitch", W.UINT), ("depth_pitch", W.UINT)]


def _check_hr(hr, operation):
    if hr < 0:
        raise OSError(f"{operation}: HRESULT 0x{hr & 0xFFFFFFFF:08X}")


def _guid(iid):
    return GUID.from_buffer_copy(UUID(iid).bytes_le)


class _ComPtr(_PTR):
    """One reference to a COM interface, using the SDK's vtable slot numbers."""
    def call(self, slot, result, signature, *args):
        vtable = C.cast(self, C.POINTER(C.POINTER(_PTR)))[0]
        return C.WINFUNCTYPE(result, _PTR, *signature)(vtable[slot])(self, *args)

    def check(self, slot, operation, signature=(), *args):
        _check_hr(self.call(slot, _HR, signature, *args), operation)

    def result(self, slot, operation, signature=(), *args):
        result = _ComPtr()
        self.check(slot, operation, (*signature, _OUT), *args, C.byref(result))
        return result

    def query(self, iid):
        return self.result(0, "QueryInterface", (_IID,), C.byref(_guid(iid)))

    def release(self):
        if self:
            self.call(2, W.ULONG, ())
            self.value = None

    def close(self):
        if self:
            try:
                with self.query(_CLOSABLE) as closable:
                    closable.check(6, "IClosable.Close")
            except OSError:
                _LOG.debug("Could not close WGC object", exc_info=True)
            finally:
                self.release()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def _initialize_runtime():
    result = _ro_initialize(1)  # RO_INIT_MULTITHREADED
    if result == -2147417850:  # RPC_E_CHANGED_MODE: caller already has an STA.
        return False
    _check_hr(result, "RoInitialize")
    return True


def _factory(class_name, iid):
    name = _CAPTURE_NAMESPACE + class_name
    handle, result = _PTR(), _ComPtr()
    _check_hr(_create_string(name, len(name), C.byref(handle)), "WindowsCreateString")
    try:
        _check_hr(_activation_factory(handle, C.byref(_guid(iid)), C.byref(result)), name)
        return result
    finally:
        _delete_string(handle)


_HAS_WGC_APIS = sys.platform == "win32"
try:
    if _HAS_WGC_APIS:
        _combase = C.WinDLL("combase")
        _d3d11 = C.WinDLL("d3d11")
        _user32 = C.WinDLL("user32", use_last_error=True)
        _ro_initialize = api(_combase, "RoInitialize", _HR, W.UINT)
        _ro_uninitialize = api(_combase, "RoUninitialize", None)
        _create_string = api(_combase, "WindowsCreateString", _HR, W.LPCWSTR, W.UINT, _OUT)
        _delete_string = api(_combase, "WindowsDeleteString", _HR, _PTR)
        _activation_factory = api(_combase, "RoGetActivationFactory", _HR, _PTR, _IID, _OUT)
        _create_device = api(_d3d11, "D3D11CreateDevice", _HR, _PTR, W.UINT, W.HMODULE,
                             W.UINT, _PTR, W.UINT, W.UINT, _OUT, _PTR, _OUT)
        _wrap_device = api(_d3d11, "CreateDirect3D11DeviceFromDXGIDevice", _HR, _PTR, _OUT)
        _monitor_from_rect = api(_user32, "MonitorFromRect", _PTR, C.POINTER(W.RECT), W.DWORD)
        _monitor_info = api(_user32, "GetMonitorInfoW", W.BOOL, _PTR, C.POINTER(_MonitorInfo))
        _set_dpi_context = api(_user32, "SetThreadDpiAwarenessContext", _PTR, _PTR)
except (OSError, AttributeError):
    _HAS_WGC_APIS = False


class WgcBackend(CaptureBackend):
    """Capture monitor pixels with WinRT and crop on the GPU before CPU readback.

    Monitor-level WGC cannot exclude our affinity-0 windows without hiding
    them from external screenshots too. It is an explicit or recovery backend.
    """
    name = "wgc"
    supports_local_exclusion = False

    def __init__(self):
        self._initialized = False
        self._previous_dpi_context = None
        self._device, self._context, self._graphics_device = _ComPtr(), _ComPtr(), _ComPtr()
        self._pool, self._session, self._frame, self._staging = (_ComPtr() for _ in range(4))
        self._monitor_key = self._staging_size = self._last_rect = self._last_pixels = None

    @staticmethod
    def is_supported():
        if not _HAS_WGC_APIS:
            return False
        initialized = False
        try:
            initialized = _initialize_runtime()
            # Require monitor interop (Windows 10 1903) and the dispatcher-free pool.
            with (_factory("GraphicsCaptureItem", _ITEM_INTEROP),
                  _factory("Direct3D11CaptureFramePool", _POOL_STATICS2),
                  _factory("GraphicsCaptureSession", _SESSION_STATICS) as factory):
                supported = C.c_bool()
                factory.check(6, "GraphicsCaptureSession.IsSupported", (C.POINTER(C.c_bool),),
                              C.byref(supported))
                return supported.value
        except OSError:
            return False
        finally:
            if initialized:
                _ro_uninitialize()

    def start(self):
        if not _HAS_WGC_APIS:
            raise OSError("Windows Graphics Capture is unavailable")
        if self._device:
            return
        self._initialized = _initialize_runtime()
        try:
            # WGC textures use physical pixels, as do MoonLyrics' capture jobs.
            self._previous_dpi_context = _set_dpi_context(_PTR(-4))  # Per-monitor aware v2.
            if not self._previous_dpi_context:
                raise C.WinError(C.get_last_error())
            # D3D_DRIVER_TYPE_HARDWARE, D3D11_CREATE_DEVICE_BGRA_SUPPORT, SDK version 7.
            _check_hr(_create_device(None, 1, None, 0x20, None, 0, 7, C.byref(self._device),
                                     None, C.byref(self._context)), "D3D11CreateDevice")
            with self._device.query(_DXGI_DEVICE) as dxgi:
                _check_hr(_wrap_device(dxgi, C.byref(self._graphics_device)),
                          "CreateDirect3D11DeviceFromDXGIDevice")
        except Exception:
            self.close()
            raise

    def _start_monitor(self, key):
        self._close_monitor()
        with _factory("GraphicsCaptureItem", _ITEM_INTEROP) as interop:
            # IGraphicsCaptureItemInterop inherits IUnknown (CreateForMonitor is slot 4).
            with interop.result(4, "CreateForMonitor", (_PTR, _IID),
                                key[0], C.byref(_guid(_ITEM))) as item:
                size = _Size()
                item.check(7, "GraphicsCaptureItem.Size", (C.POINTER(_Size),), C.byref(size))
                with _factory("Direct3D11CaptureFramePool", _POOL_STATICS2) as factory:
                    self._pool = factory.result(6, "CreateFreeThreaded", (_PTR, W.UINT, C.c_int, _Size),
                                                self._graphics_device, _BGRA8, 2, size)
                self._session = self._pool.result(10, "CreateCaptureSession", (_PTR,), item)
        try:
            cursor = self._session.query(_SESSION2)
        except OSError:  # Optional interface on older versions of Windows 10.
            pass
        else:
            with cursor:
                cursor.check(7, "SetIsCursorCaptureEnabled", (C.c_bool,), False)
        self._session.check(6, "StartCapture")
        self._monitor_key = key

    def _read_texture(self, texture, left, top, width, height):
        if not self._staging or self._staging_size != (width, height):
            self._staging.release()
            # One mip, one array slice, single sample, staging usage, CPU read access.
            desc = _TextureDesc(width, height, 1, 1, _BGRA8, 1, 0, 3, 0, 0x20000, 0)
            self._staging = self._device.result(5, "CreateTexture2D", (C.POINTER(_TextureDesc), _PTR),
                                                C.byref(desc), None)
            self._staging_size = width, height
        box = _Box(left, top, 0, left + width, top + height, 1)
        # ID3D11DeviceContext::CopySubresourceRegion / Map / Unmap.
        self._context.call(46, None, (_PTR, W.UINT, W.UINT, W.UINT, W.UINT, _PTR, W.UINT, C.POINTER(_Box)),
                           self._staging, 0, 0, 0, 0, texture, 0, C.byref(box))
        mapped = _Mapped()
        self._context.check(14, "Map", (_PTR, W.UINT, W.UINT, W.UINT, C.POINTER(_Mapped)),
                            self._staging, 0, 1, 0, C.byref(mapped))
        try:
            return C.string_at(mapped.data, mapped.row_pitch * height), mapped.row_pitch
        finally:
            self._context.call(15, None, (_PTR, W.UINT), self._staging, 0)

    def capture(self, hwnd, x, y, width, height, excluded_windows):
        if not self._device:
            raise OSError("WGC backend has not been started")
        if min(width, height) <= 0:
            raise ValueError("Invalid WGC capture size")
        rect = W.RECT(x, y, x + width, y + height)
        # When a request straddles displays, use the monitor with the largest overlap.
        monitor = _monitor_from_rect(C.byref(rect), 0)
        info = _MonitorInfo(size=C.sizeof(_MonitorInfo))
        if not monitor or not _monitor_info(monitor, C.byref(info)):
            raise OSError("WGC capture region is outside the monitors")
        bounds = info.monitor
        key = monitor, bounds.left, bounds.top, bounds.right, bounds.bottom
        if key != self._monitor_key:
            self._start_monitor(key)

        deadline = time.perf_counter() + 1
        while True:
            frame = self._pool.result(7, "TryGetNextFrame")
            if frame:
                self._frame.close()
                self._frame = frame
                self._last_rect = None
                break
            if self._frame:
                break  # WGC may omit duplicate frames on a static desktop.
            if time.perf_counter() >= deadline:
                raise OSError("WGC did not deliver its first frame")
            time.sleep(.005)

        requested = x, y, width, height
        if requested != self._last_rect:
            size = _Size()
            self._frame.check(8, "CaptureFrame.ContentSize", (C.POINTER(_Size),), C.byref(size))
            if (size.width, size.height) != (bounds.right - bounds.left, bounds.bottom - bounds.top):
                raise OSError("WGC monitor dimensions changed during capture")
            left, top = max(x, bounds.left), max(y, bounds.top)
            cw, ch = min(x + width, bounds.right) - left, min(y + height, bounds.bottom) - top
            with self._frame.result(6, "CaptureFrame.Surface") as surface:
                with surface.query(_DXGI_ACCESS) as access:
                    with access.result(3, "GetInterface(ID3D11Texture2D)", (_IID,),
                                       C.byref(_guid(_TEXTURE2D))) as texture:
                        raw, stride = self._read_texture(texture, left - bounds.left, top - bounds.top, cw, ch)
            if (cw, ch) != (width, height):
                # Preserve desktop coordinates for crops that extend past this monitor.
                padded = bytearray(width * height * 4)
                for row in range(ch):
                    start = ((top - y + row) * width + left - x) * 4
                    padded[start:start + cw * 4] = raw[row * stride:row * stride + cw * 4]
                raw, stride = bytes(padded), width * 4
            self._last_rect, self._last_pixels = requested, (raw, stride)
        return self._last_pixels

    def _close_monitor(self):
        self._session.close()
        self._frame.close()
        self._pool.close()
        self._monitor_key = self._last_rect = self._last_pixels = None

    def close(self):
        self._close_monitor()
        self._staging.release()
        self._staging_size = None
        self._graphics_device.release()
        self._context.release()
        self._device.release()
        if self._initialized:
            _ro_uninitialize()
            self._initialized = False
        if self._previous_dpi_context:
            _set_dpi_context(self._previous_dpi_context)
            self._previous_dpi_context = None
