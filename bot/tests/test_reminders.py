from datetime import UTC, datetime, time, timedelta
from unittest.mock import AsyncMock

import pytest

from english_bot.services.reminders import ReminderService

# Monday 19:30 in Samara.
NOW = datetime(2026, 11, 16, 15, 30, tzinfo=UTC)


async def enable(repo, user):
    await repo.update_settings(
        user,
        {
            "reminder_enabled": True,
            "reminder_days": [1],
            "reminder_time": time(19, 30),
            "timezone": "Europe/Samara",
        },
    )


async def test_disabled_by_default(repo, owned):
    user, _ = owned
    assert not await repo.claim_reminder(user, NOW.date(), NOW)


async def test_one_attempt_even_after_failure_and_restart(repo, owned):
    user, _ = owned
    await enable(repo, user)
    bot = AsyncMock()
    bot.send_message.side_effect = RuntimeError("network unavailable")
    await ReminderService(repo, bot).process_due_reminders(NOW)
    await ReminderService(repo, bot).process_due_reminders(NOW + timedelta(seconds=15))
    assert bot.send_message.await_count == 1
    assert (await repo.get_settings(user))["last_reminder_date"] == NOW.date()


async def test_no_catchup(repo, owned):
    user, _ = owned
    await enable(repo, user)
    assert not await repo.claim_reminder(user, NOW.date(), NOW + timedelta(minutes=1))
    assert await repo.claim_reminder(user, NOW.date(), NOW)
    assert not await repo.claim_reminder(user, NOW.date(), NOW)


async def test_pause_and_empty_due(repo, owned):
    user, card = owned
    await enable(repo, user)
    await repo.update_settings(user, {"pause_until": NOW.date() + timedelta(days=1)})
    assert not await repo.claim_reminder(user, NOW.date(), NOW)
    await repo.update_settings(user, {"pause_until": NOW.date()})
    assert await repo.claim_reminder(user, NOW.date(), NOW)


async def test_no_reminder_without_due_cards(repo):
    user = await repo.get_or_create_user(77)
    await enable(repo, user)
    assert not await repo.claim_reminder(user, NOW.date(), NOW)


async def test_dst_fall_back_only_one_attempt(repo, owned):
    user, _ = owned
    await repo.update_settings(
        user,
        {
            "reminder_enabled": True,
            "reminder_days": [7],
            "reminder_time": time(2, 30),
            "timezone": "Europe/Paris",
        },
    )
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    second = first + timedelta(hours=1)
    # Card must be due before the DST test date.
    from sqlalchemy import update

    from english_bot.db import ReviewProgress

    async with repo.sessions.begin() as s:
        await s.execute(update(ReviewProgress).values(next_review_at=first - timedelta(days=1)))
    assert await repo.claim_reminder(user, first.date(), first)
    assert not await repo.claim_reminder(user, second.date(), second)


@pytest.mark.parametrize(
    "changes",
    [
        {"english_level": "C2"},
        {"session_size": 100},
        {"reminder_days": [0, 8]},
        {"reminder_days": []},
        {"timezone": "Wrong/Zone"},
        {"user_id": 999},
        {"auto_pronunciation": "true"},
        {"reminder_time": "19:30"},
    ],
)
async def test_invalid_settings(repo, owned, changes):
    from english_bot.domain import UserError

    with pytest.raises(UserError):
        await repo.update_settings(owned[0], changes)
