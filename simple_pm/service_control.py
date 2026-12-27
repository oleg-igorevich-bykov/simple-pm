"""Windows session-local service control. Kernel objects expire with their owners."""
import ctypes
from ctypes import wintypes
from hashlib import sha256
from multiprocessing.shared_memory import SharedMemory
import os
from pathlib import Path
import struct
from time import monotonic


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_IDENTITY = struct.Struct("<IQ")
_WAIT_TIMEOUT = 258
_SYNCHRONIZE = 0x00100000
_QUERY_LIMITED = 0x1000


def _api(name, result, *parameters):
    function = getattr(_kernel, name)
    function.restype = result
    function.argtypes = parameters
    return function


_handle = wintypes.HANDLE
_dword = wintypes.DWORD
_bool = wintypes.BOOL
_name = wintypes.LPCWSTR
_close = _api("CloseHandle", _bool, _handle)
_open = _api("OpenProcess", _handle, _dword, _bool, _dword)
_times = _api("GetProcessTimes", _bool, _handle, *([ctypes.POINTER(ctypes.c_ulonglong)] * 4))
_create = _api("CreateEventW", _handle, ctypes.c_void_p, _bool, _bool, _name)
_event = _api("OpenEventW", _handle, _dword, _bool, _name)
_signal = _api("SetEvent", _bool, _handle)
_wait = _api("WaitForSingleObject", _dword, _handle, _dword)


def _key(root):
    normalized = os.path.normcase(str(Path(root).resolve(strict=True)))
    return "Local\\SimplePM-" + sha256(normalized.encode("utf-8")).hexdigest()


def _birth(process):
    times = [ctypes.c_ulonglong() for _ in range(4)]
    if not _times(process, *(ctypes.byref(t) for t in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    return times[0].value


def _wait_for(handle, timeout):
    value = _wait(handle, 0xFFFFFFFF if timeout is None else min(0xFFFFFFFE, int(timeout * 1000)))
    if value not in (0, _WAIT_TIMEOUT):
        raise ctypes.WinError(ctypes.get_last_error())
    return value == 0


class ServiceControl:
    """Expose the Event interface to the worker and a local stop command."""

    def __init__(self, root):
        key = _key(root)
        self.registration = SharedMemory(name=key, create=True, size=_IDENTITY.size)
        try:
            pid = os.getpid()
            birth = _birth(_api("GetCurrentProcess", _handle)())
            self.handle = _create(None, True, False, f"{key}-{pid}-{birth}")
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
            self.registration.buf[:_IDENTITY.size] = _IDENTITY.pack(pid, birth)
        except BaseException:
            self.registration.close()
            raise

    def close(self):
        self.registration.close()
        _close(self.handle)

    def set(self):
        if not _signal(self.handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def is_set(self):
        return self.wait(0)

    def wait(self, timeout=None):
        return _wait_for(self.handle, timeout)


def request_stop(root, timeout):
    deadline = monotonic() + timeout
    key = _key(root)
    try:
        registration = SharedMemory(name=key)
    except FileNotFoundError:
        return "absent"
    try:
        pid, birth = _IDENTITY.unpack_from(registration.buf)
    finally:
        registration.close()
    if not pid or not birth:
        return "starting"
    process = _open(_SYNCHRONIZE | _QUERY_LIMITED, False, pid)
    if not process:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER for a departed PID
            return "absent"
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if _birth(process) != birth:
            return "absent"
        handle = _event(0x0002, False, f"{key}-{pid}-{birth}")  # EVENT_MODIFY_STATE
        if handle:
            try:
                if not _signal(handle):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _close(handle)
        elif ctypes.get_last_error() != 2:
            raise ctypes.WinError(ctypes.get_last_error())
        return "stopped" if _wait_for(process, max(0, deadline - monotonic())) else "timeout"
    finally:
        _close(process)
