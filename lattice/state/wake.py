"""When the Mac last woke from sleep."""

import ctypes
from datetime import UTC, datetime


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int32)]


_LIBC = ctypes.CDLL(None)


def last_wake() -> datetime | None:
    """`kern.waketime` as UTC: the last wake, a dark wake included. None where there is no such sysctl (not macOS) or it
    reads zero (no sleep since boot)."""
    sysctl = getattr(_LIBC, "sysctlbyname", None)
    if sysctl is None:
        return None
    value, size = _Timeval(), ctypes.c_size_t(ctypes.sizeof(_Timeval))
    if sysctl(b"kern.waketime", ctypes.byref(value), ctypes.byref(size), None, ctypes.c_size_t(0)) != 0 or value.tv_sec == 0:
        return None
    return datetime.fromtimestamp(value.tv_sec, UTC).replace(microsecond=value.tv_usec)
