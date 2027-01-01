"""File paths shared by Core and an operator-managed Telegram Bot API server."""

from pathlib import Path, PurePosixPath

from aiogram.client.telegram import FilesPathWrapper, TelegramAPIServer

_PREFIX_ERROR = "Local Bot API file is unavailable"


class LocalBotApiFiles(FilesPathWrapper):
    def __init__(self, path: Path, server_path: Path | None = None):
        self.path = path
        self.server_path = PurePosixPath((server_path or path).as_posix())

    def check_mount(self) -> None:
        if self.path.resolve(strict=True) != self.path or not self.path.is_dir():
            raise ValueError("Mount the Local Bot API file directory in Core")

    def to_local(self, path: Path | str) -> Path:
        # The path returned by getFile can contain the bot token. Never expose
        # it in a path-validation exception or fall back to another directory.
        raw = str(path)
        remote = PurePosixPath(raw)
        try:
            if remote.as_posix() != raw or ".." in remote.parts or "\\" in raw:
                raise ValueError
            relative = remote.relative_to(self.server_path)
            local = self.path.joinpath(*relative.parts)
            if local.resolve(strict=True) != local or not local.is_file():
                raise ValueError
            return local
        except (OSError, ValueError, RuntimeError):
            raise ValueError(_PREFIX_ERROR) from None

    def to_server(self, path: Path | str) -> str:
        # Used only for the shared read directory, not arbitrary outbound
        # files. Multipart upload remains the default.
        try:
            local = Path(path)
            relative = local.relative_to(self.path)
            if local.resolve(strict=True) != local or not local.is_file():
                raise ValueError
            return self.server_path.joinpath(*relative.parts).as_posix()
        except (OSError, ValueError, RuntimeError):
            raise ValueError(_PREFIX_ERROR) from None


def local_api(base: str, files: Path | None, server_files: Path | None) -> TelegramAPIServer:
    if files is None:  # Existing same-filesystem installations.
        return TelegramAPIServer.from_base(base, is_local=True)
    return TelegramAPIServer.from_base(base, is_local=True, wrap_local_file=LocalBotApiFiles(files, server_files))
