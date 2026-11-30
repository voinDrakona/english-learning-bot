import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from english_bot.db import AudioCache, ReviewHistory, ReviewProgress
from english_bot.domain import NotFound, StaleAction, UserError, now_utc
from english_bot.services.cards import CardService


async def test_defaults_and_dedup(repo, draft, owned):
    user, card = owned
    assert await repo.get_or_create_user(1001) == user
    s = await repo.get_settings(user)
    assert (
        s["english_level"],
        s["session_size"],
        s["auto_pronunciation"],
        s["reminder_enabled"],
    ) == ("A2", 5, False, False)
    cards = await repo.insert_card(
        user, draft.model_copy(update={"expression": "  BANK "}), initial=True
    )
    assert len(cards) == 1 and cards[0].id == card.id
    assert (await repo.find_cards(user, "BANK"))[0].id == card.id
    assert card.status == "new" and card.stage == 0


async def test_owner_checks_all_operations(repo, owned, draft):
    user, card = owned
    other = await repo.get_or_create_user(1002)
    calls = [
        lambda: repo.get_card(other, card.id),
        lambda: repo.delete_card(other, card.id, "invalid"),
        lambda: repo.submit_review(other, card.id, "remembered", "invalid", now_utc()),
        lambda: repo.confirm_card_change(other, card.id, draft, "invalid", "replace"),
        lambda: repo.update_example(other, card.id, draft, card.revision),
        lambda: repo.get_audio(other, card.id, "word", "text"),
        lambda: repo.save_audio(other, card.id, "word", "text", "/tmp/a.ogg", card.revision),
    ]
    for _ in range(3):
        for call in calls:
            with pytest.raises(NotFound):
                await call()
    assert await repo.get_card(user, card.id) == card
    assert await repo.find_cards(other, "bank") == []


async def test_rating_is_atomic_and_stale(repo, owned):
    user, card = owned
    now = now_utc()
    token = repo.tokens.make("review", user, card)
    rated = await repo.submit_review(user, card.id, "remembered", token, now)
    assert rated.stage == 1 and rated.next_review_at == now + timedelta(days=1)
    with pytest.raises(StaleAction):
        await repo.submit_review(user, card.id, "remembered", token, now)
    async with repo.sessions() as s:
        assert await s.scalar(select(func.count()).select_from(ReviewHistory)) == 1
    assert (await repo.get_card(user, card.id)).review_version == 2


async def test_replace_reset_and_invalidate(repo, owned, draft):
    user, card = owned
    old_task = repo.tokens.make("review", user, card)
    rated = await repo.submit_review(user, card.id, "remembered", old_task, now_utc())
    await repo.save_audio(user, card.id, "word", "cached", "/tmp/old.ogg", card.revision)
    bank_river = draft.model_copy(
        update={
            "translation_ru": "берег",
            "example_en": "We sat on the river bank.",
            "example_ru": "Мы сидели на берегу реки.",
        }
    )
    updated = await repo.confirm_card_change(
        user, card.id, bank_river, repo.tokens.make("change", user, rated), "replace"
    )
    assert updated.stage == 0 and updated.status == "new" and updated.revision == 2
    assert updated.next_review_at <= now_utc()
    assert await repo.get_audio(user, card.id, "word", "cached") is None
    with pytest.raises(StaleAction):
        await repo.submit_review(user, card.id, "forgot", old_task, now_utc())
    async with repo.sessions() as s:
        assert await s.scalar(select(func.count()).select_from(ReviewHistory)) == 1


async def test_separate_and_duplicate_meaning(repo, owned, draft):
    user, original = owned
    draft2 = draft.model_copy(update={"translation_ru": "берег"})
    token = repo.tokens.make("change", user, original)
    separate = await repo.confirm_card_change(user, original.id, draft2, token, "separate")
    assert separate.id != original.id
    assert await repo.get_card(user, original.id) == original
    duplicate = await repo.confirm_card_change(user, original.id, draft2, token, "replace")
    assert duplicate.id == separate.id
    assert len(await repo.find_cards(user, "bank")) == 2
    await repo.delete_card(user, original.id, repo.tokens.make("delete", user, original))
    assert (await repo.find_cards(user, "bank"))[0].id == separate.id


async def test_stale_draft(repo, owned, draft):
    user, card = owned
    token = repo.tokens.make("change", user, card)
    await repo.submit_review(
        user, card.id, "remembered", repo.tokens.make("review", user, card), now_utc()
    )
    with pytest.raises(StaleAction):
        await repo.confirm_card_change(user, card.id, draft, token, "replace")


async def test_another_example_preserves_schedule(repo, owned, draft):
    user, card = owned
    new = draft.model_copy(
        update={
            "example_en": "We can visit the bank tomorrow.",
            "example_ru": "Мы можем сходить в банк завтра.",
        }
    )
    result = await repo.update_example(user, card.id, new, card.revision)
    assert (result.stage, result.next_review_at, result.translation_ru) == (
        card.stage,
        card.next_review_at,
        card.translation_ru,
    )
    assert result.example_en != card.example_en and result.revision == card.revision + 1
    with pytest.raises(StaleAction):
        await repo.update_example(user, card.id, new, card.revision)
    bad = new.model_copy(update={"translation_ru": "берег"})
    with pytest.raises(UserError):
        await repo.update_example(user, card.id, bad, result.revision)
    assert (await repo.get_card(user, card.id)).translation_ru == "банк"


async def test_pagination_filters_and_literal_search(repo, owned, draft):
    user, card = owned
    for i in range(12):
        await repo.insert_card(user, draft.model_copy(update={"translation_ru": f"банк {i}"}))
    cards, more = await repo.list_cards(user)
    assert len(cards) == 10 and more
    cards2, more2 = await repo.list_cards(user, page=2)
    assert len(cards2) == 3 and not more2
    assert not await repo.list_cards(user, query="%") == (cards, more)
    assert (await repo.list_cards(user, query="%"))[0] == []
    assert len((await repo.list_cards(user, query="BANK"))[0]) == 10
    assert (await repo.list_cards(user, status="learning"))[0] == []
    await repo.submit_review(
        user, card.id, "hard", repo.tokens.make("review", user, card), now_utc()
    )
    assert len((await repo.list_cards(user, status="learning"))[0]) == 1


async def test_deleted_cascades(repo, owned):
    user, card = owned
    card = await repo.submit_review(
        user, card.id, "forgot", repo.tokens.make("review", user, card), now_utc()
    )
    await repo.save_audio(user, card.id, "word", "key", "/tmp/a.ogg", card.revision)
    await repo.delete_card(user, card.id, repo.tokens.make("delete", user, card))
    async with repo.sessions() as s:
        for model in (ReviewHistory, ReviewProgress, AudioCache):
            assert await s.scalar(select(func.count()).select_from(model)) == 0


async def test_duplicate_update_100_times(repo):
    assert await repo.claim_update("bot:1")
    for _ in range(100):
        assert not await repo.claim_update("bot:1")


async def test_stats_calendar_timezone(repo, owned, draft):
    user, original = owned
    await repo.update_settings(user, {"timezone": "Europe/Samara"})
    now = datetime(2026, 11, 15, 1, tzinfo=UTC)
    # 2 new, 3 learning, 1 mastered.
    cards = [original]
    for i in range(5):
        cards += await repo.insert_card(
            user, draft.model_copy(update={"translation_ru": f"вариант {i}"})
        )
    async with repo.sessions.begin() as s:
        for i, card in enumerate(cards):
            p = await s.get(ReviewProgress, card.id)
            p.stage, p.reviewed_once = (0, False) if i < 2 else (1, True) if i < 5 else (5, True)
        s.add_all(
            [
                ReviewHistory(
                    card_id=original.id,
                    reviewed_at=datetime(2026, 11, 8, 20, tzinfo=UTC),
                    grade="hard",
                ),
                ReviewHistory(
                    card_id=original.id,
                    reviewed_at=datetime(2026, 11, 8, 19, 59, tzinfo=UTC),
                    grade="hard",
                ),
                ReviewHistory(card_id=original.id, reviewed_at=now, grade="remembered"),
            ]
        )
    assert await repo.statistics(user, now) == {
        "new": 2,
        "learning": 3,
        "mastered": 1,
        "reviews": 2,
    }


async def test_saved_cards_work_when_llm_down(repo, owned):
    class BrokenLLM:
        async def prepare_card(self, *args):
            raise RuntimeError("must never call for saved expression")

    user, original = owned
    service = CardService(repo, BrokenLLM())
    assert (await service.create_or_open_card(user, "BANK"))[0] == original


async def test_due_order_and_limit(repo, draft):
    user = await repo.get_or_create_user(2001)
    for i in range(12):
        await repo.insert_card(user, draft.model_copy(update={"translation_ru": f"смысл {i}"}))
    assert len(await repo.get_due_cards(user, now_utc(), 5)) == 5
    assert len(await repo.get_due_cards(user, now_utc(), 10)) == 10
    assert len(await repo.get_due_cards(user, now_utc() - timedelta(days=1), 5)) == 0


async def test_concurrent_rating_postgres(repo, owned):
    if repo.test_backend != "postgres":
        pytest.skip("Row-lock concurrency is tested on PostgreSQL only")
    user, card = owned
    token = repo.tokens.make("review", user, card)
    results = await asyncio.gather(
        *[repo.submit_review(user, card.id, "remembered", token, now_utc()) for _ in range(10)],
        return_exceptions=True,
    )
    assert sum(not isinstance(x, Exception) for x in results) == 1
    assert sum(isinstance(x, StaleAction) for x in results) == 9


async def test_concurrent_card_insert_postgres(repo, draft):
    if repo.test_backend != "postgres":
        pytest.skip("Concurrent writer locks require PostgreSQL")
    user = await repo.get_or_create_user(3001)
    results = await asyncio.gather(
        *[repo.insert_card(user, draft, initial=True) for _ in range(10)]
    )
    assert len({result[0].id for result in results}) == 1


async def test_100_cards_survive_10_connection_pool_reopens(repo, draft):
    user = await repo.get_or_create_user(9001)
    expected = []
    for i in range(100):
        expected += await repo.insert_card(
            user, draft.model_copy(update={"translation_ru": f"значение {i}"})
        )
    await repo.update_settings(user, {"english_level": "B2", "session_size": 10})
    card = expected[0]
    rated = await repo.submit_review(
        user, card.id, "remembered", repo.tokens.make("review", user, card), now_utc()
    )
    engine = repo.sessions.kw["bind"]
    for _ in range(10):
        await engine.dispose()
        cards = []
        for page in range(1, 11):
            rows, _ = await repo.list_cards(user, page=page)
            cards.extend(rows)
        assert len(cards) == 100
        assert {x.id for x in cards} == {x.id for x in expected}
        assert await repo.get_card(user, rated.id) == rated
        assert (await repo.get_settings(user))["english_level"] == "B2"
        assert (await repo.statistics(user, now_utc()))["reviews"] == 1
