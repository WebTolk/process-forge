"""Runtime primitives and compatibility bindings for published admission code."""

import sys as _sys

if _sys.platform == "win32":
    from . import execution_admission as _execution_admission
    from .windows_admission import bind_registry_tasklist as _bind_registry_tasklist

    _bind_registry_tasklist(_execution_admission)
