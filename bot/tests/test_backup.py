import importlib.util
import io
import tarfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "backup", Path(__file__).parents[1] / "scripts" / "backup.py"
)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


def test_backup_environment_not_command_line():
    env = backup.pg_environment("postgresql+asyncpg://someone:password%40test@localhost:5433/demo")
    assert env["PGPASSWORD"] == "password@test"
    assert env["PGDATABASE"] == "demo" and env["PGPORT"] == "5433"


@pytest.mark.parametrize("name", ["../../escape", "/absolute/path", "unexpected.txt"])
def test_restore_rejects_archive_escape(name):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        archive.addfile(tarfile.TarInfo(name))
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r") as archive:
        with pytest.raises(ValueError):
            backup.safe_members(archive)


def test_restore_rejects_symlinks():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        info = tarfile.TarInfo("data/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r") as archive:
        with pytest.raises(ValueError):
            backup.safe_members(archive)
