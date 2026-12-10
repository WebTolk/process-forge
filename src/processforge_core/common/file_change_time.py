"""Change tokens from open file handles on supported filesystems."""

from __future__ import annotations

import os
import sys

_NANOSECONDS_PER_SECOND = 1_000_000_000
_POSIX_TIMESTAMP_GUARD_NS = 50_000_000


def settled_file_change_time(change_time: int, observed_ns: int) -> bool:
    """Determine whether the native change time can support a cached read."""
    if sys.platform == "win32":
        # FILE_BASIC_INFO.ChangeTime can stay unchanged across in-place edits.
        return False
    # POSIX ctime can reflect a coarse kernel clock. Treat a very recent
    # timestamp as unstable and always read through whole-second timestamps.
    return (
        change_time % _NANOSECONDS_PER_SECOND != 0
        and change_time <= observed_ns - _POSIX_TIMESTAMP_GUARD_NS
    )


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation_time", ctypes.c_longlong),
            ("access_time", ctypes.c_longlong),
            ("write_time", ctypes.c_longlong),
            ("change_time", ctypes.c_longlong),
            ("attributes", wintypes.DWORD),
        ]

    _file_basic_info = 0  # FILE_INFO_BY_HANDLE_CLASS.FileBasicInfo
    _query_file_info = ctypes.WinDLL("kernel32").GetFileInformationByHandleEx
    _query_file_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _query_file_info.restype = wintypes.BOOL

    def file_change_time(fd: int, info: os.stat_result) -> int | None:
        """Read the Windows change time from the open file handle."""
        # Windows st_ctime is creation time on supported Python versions.
        basic = _FileBasicInfo()
        if _query_file_info(
            msvcrt.get_osfhandle(fd),
            _file_basic_info,
            ctypes.byref(basic),
            ctypes.sizeof(basic),
        ):
            return int(basic.change_time) or None
        return None

else:

    def file_change_time(fd: int, info: os.stat_result) -> int | None:
        """Return the POSIX change time from the observed file metadata."""
        return info.st_ctime_ns or None
