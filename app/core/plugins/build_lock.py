"""Serialize trusted index writers and checkers without leaving checkout lock files."""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import ctypes
    import hashlib
    from ctypes import wintypes

    @contextmanager
    def index_lock(root: Path) -> Iterator[None]:
        # A global named mutex also covers checkouts shared by Windows service sessions.
        path = os.path.normcase(str(root.resolve()))
        digest = hashlib.sha256(os.fsencode(path)).hexdigest()
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateMutexW
        create.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        create.restype = wintypes.HANDLE
        wait = kernel.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        release = kernel.ReleaseMutex
        release.argtypes = [wintypes.HANDLE]
        release.restype = wintypes.BOOL
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        mutex = create(None, False, "Global\\Everunfold.PluginIndex." + digest)
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            # WAIT_ABANDONED grants ownership after the previous process died.
            if wait(mutex, 0xFFFFFFFF) not in (0, 0x80):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                release(mutex)
        finally:
            close(mutex)

else:
    import fcntl

    @contextmanager
    def index_lock(root: Path) -> Iterator[None]:
        descriptor = os.open(root, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)
