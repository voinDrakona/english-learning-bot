#!/usr/bin/env python3
"""Create a consistent operational backup while the bot is stopped.

Usage: python scripts/backup.py backup OUTPUT.tar.gz
       RESTORE_DATABASE_URL=..._restore python scripts/backup.py restore INPUT.tar.gz NEW_DATA_DIR
Requires pg_dump/pg_restore/psql from the PostgreSQL client tools.
"""

import argparse
import json
import os
import subprocess
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from english_bot.config import Settings


def pg_environment(raw_url):
    url = make_url(raw_url)
    if not url.drivername.startswith("postgresql") or not url.database:
        raise ValueError("PostgreSQL URL required")
    env = {
        **os.environ,
        "PGDATABASE": url.database,
        "PGUSER": url.username or "",
        "PGPASSWORD": url.password or "",
        "PGHOST": url.host or "localhost",
        "PGPORT": str(url.port or 5432),
    }
    return env


def call(*args, env, capture=False):
    result = subprocess.run(
        args,
        env=env,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=1200,
    )
    return result.stdout


def safe_members(archive):
    for member in archive.getmembers():
        path = Path(member.name)
        if path.is_absolute() or ".." in path.parts or member.issym() or member.islnk():
            raise ValueError("Unsafe backup archive")
        if path.parts[0] not in {"database.dump", "data", "manifest.json"} or not (
            member.isfile() or member.isdir()
        ):
            raise ValueError("Unexpected backup member")
    return archive.getmembers()


def backup(config, output):
    if output.exists():
        raise ValueError("Output already exists")
    # pg_dump itself uses a consistent snapshot; stop bot for files+DB consistency.
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        env = pg_environment(config.database_url.get_secret_value())
        call(
            "pg_dump",
            "--format=custom",
            "--no-owner",
            "--no-acl",
            "--file",
            str(root / "database.dump"),
            env=env,
        )
        manifest = {
            "created_at": datetime.now(UTC).isoformat(),
            "format": 1,
            "data_root": str(config.data_dir.resolve()),
            "notice": "Stop the bot before backup; .env is deliberately excluded.",
        }
        (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(output, "x:gz", dereference=False) as archive:
                archive.add(root / "database.dump", arcname="database.dump")
                archive.add(root / "manifest.json", arcname="manifest.json")
                if config.data_dir.exists():

                    def reject_links(info):
                        if info.issym() or info.islnk():
                            raise ValueError(
                                "Keep actual media files in data; symlinks are not backed up"
                            )
                        return info

                    archive.add(config.data_dir, arcname="data", filter=reject_links)
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        output.chmod(0o600)


def restore(raw_url, source, destination):
    url = make_url(raw_url)
    if not url.database or not url.database.endswith("_restore"):
        raise ValueError("RESTORE_DATABASE_URL name must end in _restore")
    if destination.exists():
        raise ValueError("NEW_DATA_DIR must not exist")
    env = pg_environment(raw_url)
    # Do not overwrite even an existing restoration schema.
    count = call(
        "psql",
        "-X",
        "-A",
        "-t",
        "-c",
        "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'",
        env=env,
        capture=True,
    )
    if count.strip() != b"0":
        raise ValueError("Restore database must be empty")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        with tarfile.open(source, "r:gz") as archive:
            archive.extractall(root, members=safe_members(archive), filter="data")
        manifest = json.loads((root / "manifest.json").read_text())
        if manifest.get("format") != 1:
            raise ValueError("Unknown backup format")
        call(
            "pg_restore",
            "--exit-on-error",
            "--single-transaction",
            "--no-owner",
            "--no-acl",
            "--dbname",
            url.database,
            str(root / "database.dump"),
            env=env,
        )
        # Movie names are relative to DATA_DIR/media and need no relocation.
        # Audio cache paths are absolute and must follow the restored data folder.
        import shutil

        shutil.copytree(root / "data", destination)
        old_root = manifest["data_root"]
        new_root = str(destination.resolve())
        # SQL values go through psql variables and literal quoting, never string interpolation.
        sql = """BEGIN;
UPDATE audio_cache SET file_path = :'newroot' || substring(file_path FROM length(:'oldroot') + 1)
WHERE left(file_path, length(:'oldroot') + 1) = :'oldroot' || '/';
COMMIT;"""
        # -c does not expand psql variables; use a temporary SQL file via -f.
        relocation = root / "relocate.sql"
        relocation.write_text(sql)
        call(
            "psql",
            "-X",
            "--set",
            "ON_ERROR_STOP=1",
            "--set",
            f"oldroot={old_root}",
            "--set",
            f"newroot={new_root}",
            "--file",
            str(relocation),
            env=env,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup")
    b.add_argument("output", type=Path)
    r = sub.add_parser("restore")
    r.add_argument("source", type=Path)
    r.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "backup":
            config = Settings()
            config.require_database()
            backup(config, args.output)
        else:
            restore(os.environ["RESTORE_DATABASE_URL"], args.source, args.destination)
    except Exception:
        print(
            "Операция не завершена. Проверьте клиент PostgreSQL, настройки, архив и отдельную пустую базу для восстановления. Секреты не выводятся."
        )
        raise SystemExit(1) from None
    print(
        "Резервная копия создана."
        if args.command == "backup"
        else "Копия восстановлена в отдельную базу и новую папку."
    )


if __name__ == "__main__":
    main()
