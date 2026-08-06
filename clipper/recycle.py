"""Send files and folders to the OS Recycle Bin instead of destroying them.

Why this exists
---------------
Deleting a campaign removes the user's OWN source footage -- often the only
copy of something they downloaded by hand, sometimes hundreds of megabytes.
`shutil.rmtree` on a web-UI click is an unrecoverable answer to a misclick, so
deletion routes through the Recycle Bin and the user can put it back.

Why ctypes rather than a package
--------------------------------
`send2trash` would do this cross-platform, but `requirements.txt` is a curated
list where every entry carries a justification, and this project is a
local-only Windows tool. `SHFileOperationW` is a documented shell API reachable
from the standard library, so the Recycle Bin costs no dependency at all.

The honest limitation, stated loudly because it is a real one
------------------------------------------------------------
`FOF_ALLOWUNDO` is a REQUEST, not a guarantee. Windows silently falls back to a
permanent delete when the Recycle Bin cannot hold the item -- it is disabled
for the drive, the item is on a network share or removable media, or it exceeds
the bin's size cap. We cannot reliably detect that in advance, so the UI says
so rather than promising recoverability it cannot deliver. That is also why the
whole-campaign path additionally makes the user type the campaign id: the
typed confirmation is what actually protects them, and the Recycle Bin is the
safety net on top.

Everything here refuses rather than guesses. A path that is not where it should
be raises; nothing is deleted on a maybe.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

from .errors import ClipperError

# --- SHFileOperationW ------------------------------------------------------
# https://learn.microsoft.com/windows/win32/api/shellapi/nf-shellapi-shfileoperationw

_FO_DELETE = 0x0003

_FOF_SILENT = 0x0004  # no progress dialog from a background process
_FOF_NOCONFIRMATION = 0x0010  # we already confirmed, in our own UI
_FOF_ALLOWUNDO = 0x0040  # THE point of this module: use the Recycle Bin
_FOF_NOERRORUI = 0x0400  # report errors to us, never as a modal dialog


class _SHFILEOPSTRUCTW(ctypes.Structure):
    # Natural alignment, matching shellapi.h -- this struct is NOT pragma-packed
    # there, so a packed definition here would misread every field after
    # fFlags (a WORD followed by padding) and delete the wrong thing.
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


class RecycleError(ClipperError):
    """The delete did not happen. Nothing was removed."""


def recycle_supported() -> bool:
    """True when this process can use the Recycle Bin at all."""
    return sys.platform == "win32"


def send_to_recycle_bin(path: Path) -> None:
    """Move `path` (file or directory) to the Recycle Bin.

    Raises RecycleError on any failure, including a partial or user-aborted
    operation. It never falls back to a permanent delete: a caller that wanted
    one has to say so itself, in its own code, where it is readable.
    """
    target = Path(path)
    if not target.exists():
        raise RecycleError(f"Nothing to delete: {target} does not exist.")

    if not recycle_supported():
        raise RecycleError(
            f"Recycle Bin deletion is implemented for Windows only, and this "
            f"is {sys.platform!r}. Nothing was deleted -- remove the folder "
            f"yourself if that is what you want."
        )

    # Must be absolute: SHFileOperationW resolves relative paths against the
    # process working directory, which is not something a web request should
    # ever depend on.
    resolved = target.resolve()

    # pFrom is a double-null-terminated list of paths. A single trailing NUL
    # (what a plain Python string gives ctypes) makes the API read past the
    # buffer for a second entry.
    op = _SHFILEOPSTRUCTW(
        hwnd=None,
        wFunc=_FO_DELETE,
        pFrom=str(resolved) + "\0\0",
        pTo=None,
        fFlags=(_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI),
        fAnyOperationsAborted=False,
        hNameMappings=None,
        lpszProgressTitle=None,
    )

    # Returns 0 on success. Non-zero is its OWN error code, not GetLastError --
    # calling GetLastError here would report an unrelated stale value.
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code != 0:
        raise RecycleError(
            f"Windows refused to recycle {resolved}: SHFileOperationW returned "
            f"0x{code:X}. Nothing was deleted."
        )
    if op.fAnyOperationsAborted:
        raise RecycleError(
            f"The delete of {resolved} was aborted part-way. Some of it may "
            f"still be on disk -- check the folder and the Recycle Bin."
        )
    if resolved.exists():
        # Belt and braces: a 0 return with the path still present means
        # something we do not understand happened, and reporting success would
        # tell the user their campaign is gone when it is not.
        raise RecycleError(
            f"Windows reported success but {resolved} is still on disk. "
            f"Treat this as a failed delete."
        )
