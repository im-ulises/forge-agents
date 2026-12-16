#!/usr/bin/env python3
"""Atomically exchange two sibling static directories on Linux."""
import ctypes
import os
import sys
from pathlib import Path


def exchange(live: Path, staged: Path) -> None:
    if (live.resolve().parent != staged.resolve().parent or live == staged
            or any(path.is_symlink() or not path.is_dir() for path in (live, staged))):
        raise ValueError("Expected two distinct sibling directories")
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    at_fdcwd = -100
    rename_exchange = 2
    if rename(at_fdcwd, os.fsencode(live), at_fdcwd, os.fsencode(staged), rename_exchange):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: exchange-chat-ui.py LIVE_DIRECTORY STAGED_DIRECTORY")
    exchange(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute())
