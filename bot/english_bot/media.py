from pathlib import Path

from english_bot.domain import UserError
from english_bot.services.processes import inside

MOVIES_FOLDER = "media"


def movie_file_name(value: str) -> str:
    """A movie record identifies a file in the shared folder, never a directory."""
    if (
        not value
        or len(value) > 255
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or any(ord(char) < 32 for char in value)
    ):
        raise ValueError("Укажите только имя видеофайла из data/media, без папок и пути.")
    return value


def movie_path(data_dir: Path, file_name: str) -> Path:
    try:
        movie_file_name(file_name)
    except ValueError as error:
        raise UserError(str(error)) from None
    root = data_dir.resolve() / MOVIES_FOLDER
    return inside(root, root / file_name)
