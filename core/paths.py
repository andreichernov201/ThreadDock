"""Validate managed paths below a trusted data volume, including missing leaves."""

import os
import stat
from pathlib import Path, PureWindowsPath


def local_path(root: Path, relative: Path | str, *, allow_hardlink: bool = False) -> Path:
    if not isinstance(relative, (str, Path)):
        raise ValueError("Invalid local path")
    raw = relative.as_posix() if isinstance(relative, Path) else relative
    if "\\" in raw or ":" in raw or "\0" in raw or PureWindowsPath(raw).anchor:
        raise ValueError("Invalid local path")
    path = root
    try:
        for part in raw.split("/"):
            if part in {"", ".", ".."} or (
                os.name == "nt"
                and (
                    os.path.isreserved(part) if hasattr(os.path, "isreserved") else PureWindowsPath(part).is_reserved()
                )
            ):
                raise ValueError("Invalid local path component")
            path = path / part
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if path.is_junction() or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError("Unsupported local path")
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1 and not allow_hardlink:
                raise ValueError("Shared local file")
    except OSError as error:
        raise ValueError("Unavailable local path") from error
    return path
