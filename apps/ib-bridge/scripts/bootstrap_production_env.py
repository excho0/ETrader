#!/usr/bin/env python3
"""Create a private production Compose environment file with fresh bearer tokens."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import secrets
import stat
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.token_policy import is_plausible_production_bearer  # noqa: E402

_PLACEHOLDERS = {
    "AUTH_AGENT_TOKEN": "replace-with-a-unique-random-read-token",
    "AUTH_EXECUTE_TOKEN": "replace-with-a-different-random-execution-token",
}


class BootstrapError(Exception):
    pass


def _read_template(path: Path) -> str:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise BootstrapError("Template must be a private file owned by the current user")
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise BootstrapError("Cannot read the production environment template") from None


def _render(template: str) -> str:
    lines = template.splitlines(keepends=True)
    seen: set[str] = set()
    tokens: dict[str, str] = {}
    paper_accounts: list[str] = []
    client_ids: list[str] = []
    observer_client_ids: list[str] = []
    for key in _PLACEHOLDERS:
        token = secrets.token_urlsafe(48)
        while not is_plausible_production_bearer(token) or token in tokens.values():
            token = secrets.token_urlsafe(48)
        tokens[key] = token

    rendered: list[str] = []
    for line in lines:
        content = line.rstrip("\r\n")
        key, separator, value = content.partition("=")
        if key not in _PLACEHOLDERS:
            if key == "IB_PAPER_ACCOUNT":
                paper_accounts.append(value)
            elif key == "IB_CLIENT_ID":
                client_ids.append(value)
            elif key == "IB_EXECUTION_OBSERVER_CLIENT_ID":
                observer_client_ids.append(value)
            rendered.append(line)
            continue
        if key in seen or not separator or value != _PLACEHOLDERS[key]:
            raise BootstrapError("Template must contain each untouched token placeholder exactly once")
        seen.add(key)
        newline = line[len(content):]
        rendered.append(f"{key}={tokens[key]}{newline}")

    if seen != set(_PLACEHOLDERS):
        raise BootstrapError("Template is missing a required token placeholder")
    if len(paper_accounts) != 1 or not re.fullmatch(r"DU[A-Za-z0-9]{4,62}", paper_accounts[0]):
        raise BootstrapError("Template must contain one explicit expected Paper account ID")
    if (len(client_ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,9}", client_ids[0])
            or int(client_ids[0]) > 2147483647):
        raise BootstrapError("Template must contain one positive numeric IB_CLIENT_ID")
    if (len(observer_client_ids) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,9}", observer_client_ids[0])
            or int(observer_client_ids[0]) > 2147483647):
        raise BootstrapError("Template must contain one positive numeric IB_EXECUTION_OBSERVER_CLIENT_ID")
    if observer_client_ids[0] == client_ids[0]:
        raise BootstrapError("IB_EXECUTION_OBSERVER_CLIENT_ID must differ from IB_CLIENT_ID")
    return "".join(rendered)


def bootstrap_production_env(template: str, output: str) -> Path:
    template_path = Path(template)
    output_path = Path(output).absolute()
    rendered = _render(_read_template(template_path))
    parent = output_path.parent
    try:
        parent_info = parent.stat()
        if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.geteuid()
                or parent_info.st_mode & 0o022):
            raise BootstrapError("Output directory must be owned by the current user and not group/other writable")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(output_path, flags, 0o600)
    except FileExistsError:
        raise BootstrapError("Output already exists; refusing to replace credentials") from None
    except OSError:
        raise BootstrapError("Cannot create the production environment file") from None

    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            fd = -1
            stream.write(rendered)
            stream.flush()
            os.fsync(stream.fileno())
        directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        directory_fd = os.open(parent, directory_flags)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        try:
            output_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise BootstrapError("Could not write the production environment file") from None
    finally:
        if fd >= 0:
            os.close(fd)
    return output_path


def main() -> int:
    root = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", default=str(root / ".env.production.example"))
    parser.add_argument("--output", required=True,
                        help="new protected file, for example /etc/etrader/production.env")
    args = parser.parse_args()
    try:
        output_path = bootstrap_production_env(args.template, args.output)
    except BootstrapError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"Created {output_path} with mode 0600. Tokens were not printed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
