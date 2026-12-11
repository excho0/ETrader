"""Emit a bearer header for a local Codex MCP connection from a private token file."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path


def _read_token(path: str) -> str:
    token_path = Path(path)
    if (not token_path.is_absolute() or token_path.name in {'', '.', '..'}
            or any(part in {'.', '..'} for part in token_path.parts)):
        raise ValueError('invalid path')
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory_fd = os.open(os.sep, directory_flags)
    try:
        # Walk from the filesystem root by directory descriptor so O_NOFOLLOW
        # applies to every component, not only the final parent path.
        for component in token_path.parent.parts[1:]:
            child_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        directory = os.fstat(directory_fd)
        if directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            raise ValueError('unsafe directory')
        fd = os.open(token_path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory_fd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size > 513):
                raise ValueError('unsafe token file')
            data = os.read(fd, 514)
        finally:
            os.close(fd)
    finally:
        os.close(directory_fd)
    # Permit a single trailing newline but reject whitespace or header controls.
    if data.endswith(b'\n'):
        data = data[:-1]
    if not 32 <= len(data) <= 512 or any(c < 33 or c > 126 for c in data):
        raise ValueError('invalid token')
    return data.decode('ascii')


def main() -> int:
    if len(sys.argv) != 2:
        print('MCP credential helper requires one absolute token-file path', file=sys.stderr)
        return 2
    try:
        token = _read_token(sys.argv[1])
    except (OSError, ValueError):
        print('MCP credential unavailable or unsafe', file=sys.stderr)
        return 2
    print(json.dumps({'Authorization': f'Bearer {token}'}, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
