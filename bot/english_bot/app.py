import logging
from contextlib import suppress
from dataclasses import dataclass

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, Message, Update
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import text

from english_bot.bot.handlers import make_router
from english_bot.config import Settings
from english_bot.db import database
from english_bot.domain import Tokens, UserError
from english_bot.repository import Repository
from english_bot.services.cards import CardService
from english_bot.services.llm import LLMClient
from english_bot.services.reminders import ReminderService
from english_bot.services.scenes import SceneService
from english_bot.services.speech import SpeechService

log = logging.getLogger(__name__)


@dataclass
class Application:
    repo: Repository
    cards: CardService
    llm: LLMClient
    speech: SpeechService
    scenes: SceneService


class Guard(BaseMiddleware):
    def __init__(self, app):
        self.app = app

    async def __call__(self, handler, event: Update, data):
        incoming = event.message or event.callback_query
        if not incoming:
            return
        call = incoming if isinstance(incoming, CallbackQuery) else None
        message = call.message if call else incoming
        if call:
            with suppress(TelegramAPIError):
                await call.answer()
        if not isinstance(message, Message) or not incoming.from_user or incoming.from_user.is_bot:
            return
        if message.chat.type != "private":
            return  # No personal vocabulary in groups or channels.
        try:
            if not await self.app.repo.claim_update(f"{data['bot'].id}:{event.update_id}"):
                return
            user_id = await self.app.repo.get_or_create_user(incoming.from_user.id)
            data.update(app=self.app, user_id=user_id)
            return await handler(event, data)
        except UserError as e:
            await message.answer(str(e), parse_mode=None)
        except (ValueError, IndexError, KeyError, TypeError):
            # Malformed callback payloads must not crash the dispatcher or disclose data.
            log.warning("invalid_action")
            await message.answer("Действие недоступно. Откройте меню заново: /start")
        except Exception:
            # Intentionally no exception repr/SQL/user text in logs.
            log.error("update_failed")
            with suppress(TelegramAPIError):
                await message.answer(
                    "Временная ошибка. Несохранённые действия не подтверждены. Повторите запрос позже."
                )


def make_dispatcher(app):
    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    dp.update.outer_middleware(Guard(app))
    dp.include_router(make_router())
    return dp


def setup_logging(config):
    class Redact(logging.Filter):
        def filter(self, record):
            msg = record.getMessage()
            for secret in (
                config.bot_token,
                config.llm_api_key,
                config.database_url,
                config.app_secret,
            ):
                value = secret.get_secret_value()
                if value:
                    msg = msg.replace(value, "[secret]")
            record.msg, record.args, record.exc_info, record.exc_text = msg, (), None, None
            return True

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(Redact())
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    for name in ("aiogram", "httpx", "httpcore", "sqlalchemy", "apscheduler"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


async def run(config: Settings):
    config.require_bot()
    setup_logging(config)
    engine, sessions = database(config.database_url.get_secret_value())
    bot = Bot(
        config.bot_token.get_secret_value(),
        session=AiohttpSession(timeout=10),
        default=DefaultBotProperties(parse_mode="HTML"),
    )
    llm = LLMClient(config)
    repo = Repository(sessions, Tokens(config.signing_key), config.default_timezone)
    speech = SpeechService(repo, config)
    app = Application(repo, CardService(repo, llm), llm, speech, SceneService(sessions, config))
    scheduler = AsyncIOScheduler(timezone="UTC")
    lock_connection = None
    try:
        lock_connection = await engine.connect()
        # A dedicated connection keeps a session-level lock for this bot's lifetime.
        acquired = await lock_connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": 0x454E470000000000 + bot.id}
        )
        if not acquired:
            raise UserError("Этот бот уже запущен с данной базой. Остановите второй экземпляр.")
        # Fail before polling if migrations were not applied.
        await lock_connection.execute(text("SELECT version_num FROM alembic_version"))
        await lock_connection.commit()
        await speech.warmup()
        reminders = ReminderService(repo, bot)
        scheduler.add_job(
            reminders.process_due_reminders,
            "interval",
            seconds=15,
            id="reminders",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=5,
        )
        scheduler.start()
        dp = make_dispatcher(app)
        # Preserve queued user messages; never use drop_pending_updates=True.
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(
            bot, allowed_updates=["message", "callback_query"], tasks_concurrency_limit=20
        )
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await speech.close()
        await llm.close()
        await bot.session.close()
        if lock_connection:
            # Session lock must be explicitly released before returning to a pool.
            with suppress(Exception):
                await lock_connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": 0x454E470000000000 + bot.id}
                )
            await lock_connection.close()
        await engine.dispose()
