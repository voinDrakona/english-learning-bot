import asyncio

from english_bot.app import run
from english_bot.config import Settings
from english_bot.domain import UserError


def main():
    try:
        asyncio.run(run(Settings()))
    except (ValueError, UserError) as e:
        # Pydantic validation may contain sensitive input; show only a generic error.
        message = (
            str(e)
            if isinstance(e, UserError)
            else "Проверьте настройки .env (BOT_TOKEN, DATABASE_URL и тайм-ауты)."
        )
        print(message)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        pass
    except Exception:
        print(
            "Не удалось запустить бот. Проверьте PostgreSQL, миграции и интернет-подключение. Секреты не выводятся."
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
