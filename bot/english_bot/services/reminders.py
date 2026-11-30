import logging
from contextlib import suppress
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramForbiddenError

from english_bot.domain import now_utc

log = logging.getLogger(__name__)


class ReminderService:
    def __init__(self, repo, bot):
        self.repo, self.bot = repo, bot

    async def process_due_reminders(self, now=None):
        now = now or now_utc()
        try:
            candidates = await self.repo.reminder_candidates()
        except Exception:
            log.warning("reminder_candidates_failed")
            return
        for settings, telegram_id in candidates:
            try:
                local_date = now.astimezone(ZoneInfo(settings["timezone"])).date()
                if not await self.repo.claim_reminder(settings["user_id"], local_date, now):
                    continue
                # Date is committed BEFORE Telegram: at most one attempt per local day.
                await self.bot.send_message(
                    telegram_id, "Пора повторить слова. Начать короткое занятие: /review"
                )
            except TelegramForbiddenError:
                with suppress(Exception):
                    await self.repo.update_settings(
                        settings["user_id"], {"reminder_enabled": False}
                    )
            except Exception:
                log.warning("reminder_attempt_failed")
