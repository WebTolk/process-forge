"""Replace a file even while Windows readers hold delete-sharing handles."""

from __future__ import annotations

import sys
from pathlib import Path
from time import monotonic, sleep


class SharingTimeout(TimeoutError):
    """A reader still denied replacement at the end of the retry window."""


def try_replace_shared_file(staged: Path, path: Path) -> bool:
    """Replace even with delete-sharing readers, or report unsupported rename flags."""
    if sys.platform != "win32":
        raise OSError("windows_publication_unsupported")
    import _winapi
    import ctypes
    from ctypes import wintypes

    rename = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    rename.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    rename.restype = wintypes.BOOL

    name = str(path.absolute())
    name_bytes = len(name.encode("utf-16-le"))

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD),
            ("root_directory", wintypes.HANDLE),
            ("name_bytes", wintypes.DWORD),
            ("name", wintypes.WCHAR * (name_bytes // 2 + 1)),
        ]

    replace_existing = 0x1
    posix_semantics = 0x2
    info = RenameInfo(replace_existing | posix_semantics, None, name_bytes, name)
    delete_access = 0x10000
    share_read_write_delete = 0x7
    file_rename_info_ex = 22
    handle = _winapi.CreateFile(
        str(staged),
        delete_access,
        share_read_write_delete,
        0,
        _winapi.OPEN_EXISTING,
        0,
        0,
    )
    primary: BaseException | None = None
    try:
        deadline = monotonic() + 0.05
        retries = 0
        while not rename(
            handle, file_rename_info_ex, ctypes.byref(info), ctypes.sizeof(info)
        ):
            error = ctypes.WinError(ctypes.get_last_error())
            # Older Windows versions and some filesystems reject FileRenameInfoEx.
            if error.winerror in {1, 50, 87}:
                return False
            # ERROR_SHARING_VIOLATION leaves both names untouched. In particular,
            # ERROR_ACCESS_DENIED alone is ambiguous and must propagate.
            if error.winerror != 32:
                raise error
            remaining = deadline - monotonic()
            if remaining > 0 and retries < 5:
                retries += 1
                sleep(min(0.01, remaining))
                if monotonic() < deadline:
                    continue
            raise SharingTimeout(
                error.errno, "rename_sharing_timeout", None, error.winerror
            ) from error
        return True
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            _winapi.CloseHandle(handle)
        except OSError as error:
            if primary is None:
                raise
            primary.add_note(
                f"session_rename_handle_close_failed: {error.errno}/"
                f"{getattr(error, 'winerror', None)}"
            )
