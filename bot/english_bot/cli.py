import argparse
import asyncio
import json
import shutil
from pathlib import Path

from sqlalchemy import text

from english_bot.config import Settings
from english_bot.db import database
from english_bot.domain import UserError
from english_bot.services.importer import audit_collection, import_collection
from english_bot.services.subtitles import import_movie


async def execute(args):
    config = Settings()
    config.require_database()
    engine, sessions = database(config.database_url.get_secret_value())
    try:
        if args.command == "doctor":
            async with engine.connect() as c:
                await c.execute(text("SELECT 1"))
                revision = await c.scalar(text("SELECT version_num FROM alembic_version"))
            report = {
                "database": True,
                "migration": revision,
                "ffmpeg": bool(shutil.which("ffmpeg")),
                "ffprobe": bool(shutil.which("ffprobe")),
                "voice_model": config.piper_model.is_file(),
                "voice_config": Path(str(config.piper_model) + ".json").is_file(),
                "telegram_configured": bool(config.bot_token.get_secret_value()),
                "llm_configured": bool(config.llm_api_key.get_secret_value()),
                "collection": await audit_collection(sessions, config.data_dir),
            }
            print(json.dumps(report, ensure_ascii=False, indent=2))
            if not all(
                report[k]
                for k in (
                    "database",
                    "ffmpeg",
                    "ffprobe",
                    "voice_model",
                    "voice_config",
                    "telegram_configured",
                    "llm_configured",
                )
            ):
                return 1
        elif args.command == "import-scenes":
            count = await import_collection(sessions, config.data_dir, args.manifest)
            print(f"Импортировано новых реплик: {count}")
        elif args.command == "import-movie":
            count = await import_movie(
                sessions,
                config.data_dir,
                file_name=args.file_name,
                title=args.title,
                subtitles_en=args.subtitles_en,
                subtitles_ru=args.subtitles_ru,
                pause_ms=args.pause_ms,
            )
            print(f"Импортировано новых реплик: {count}")
        elif args.command == "audit-scenes":
            report = await audit_collection(sessions, config.data_dir)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            if args.require_ready and not report["ready"]:
                return 1
        return 0
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description="Администрирование английского Telegram-бота")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Проверить подключение и установленные компоненты")
    import_ = sub.add_parser("import-scenes", help="Импортировать JSON-манифест видео и субтитров")
    import_.add_argument("manifest", type=Path)
    movie = sub.add_parser("import-movie", help="Импортировать фильм и целые файлы субтитров SRT")
    movie.add_argument("--file-name", required=True, help="Имя видеофайла в data/media")
    movie.add_argument("--title", required=True, help="Название фильма для пользователя")
    movie.add_argument("--subtitles-en", type=Path, help="По умолчанию data/media/<имя>.en.srt")
    movie.add_argument("--subtitles-ru", type=Path, help="По умолчанию data/media/<имя>.ru.srt")
    movie.add_argument(
        "--pause-ms", type=int, default=1500, help="Пауза между репликами, мс (1500)"
    )
    audit = sub.add_parser("audit-scenes", help="Проверить объём коллекции")
    audit.add_argument("--require-ready", action="store_true")
    audit.add_argument(
        "--require-minimum", dest="require_ready", action="store_true", help=argparse.SUPPRESS
    )
    args = parser.parse_args()
    try:
        result = asyncio.run(execute(args))
    except UserError as e:
        print(str(e))
        result = 1
    except Exception:
        print(
            "Операция не выполнена. Проверьте настройки, миграции и формат входного файла. Секреты не выводятся."
        )
        result = 1
    raise SystemExit(result)


if __name__ == "__main__":
    main()
