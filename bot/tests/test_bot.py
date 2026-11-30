import json
from datetime import UTC, datetime
from itertools import count
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from english_bot.app import Application, make_dispatcher
from english_bot.config import Settings
from english_bot.domain import now_utc
from english_bot.services.cards import CardService
from english_bot.services.llm import LLMClient


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, SendMessage):
            return Message(
                message_id=len(self.calls),
                date=now_utc(),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
            )
        return True

    async def stream_content(self, *args, **kwargs):
        yield b""


class Harness:
    def __init__(self, repo, draft):
        self.session = RecordingSession()
        self.bot = Bot("123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=self.session)
        llm = AsyncMock()
        llm.prepare_card.return_value = draft
        llm.get_translation_options.return_value = ["банк", "берег"]
        self.app = Application(repo, CardService(repo, llm), llm, AsyncMock(), AsyncMock())
        self.dp = make_dispatcher(self.app)
        self.ids = count(1)

    async def send(self, text, *, uid=1001, update_id=None, group=False):
        update_id = next(self.ids) if update_id is None else update_id
        message = Message(
            message_id=update_id,
            date=datetime.now(UTC),
            chat=Chat(id=uid, type="group" if group else "private"),
            from_user=User(id=uid, is_bot=False, first_name="Test"),
            text=text,
        )
        await self.dp.feed_update(self.bot, Update(update_id=update_id, message=message))
        return update_id

    async def click(self, payload, *, uid=1001):
        index = next(self.ids)
        call = CallbackQuery(
            id=str(index),
            from_user=User(id=uid, is_bot=False, first_name="Test"),
            chat_instance="test",
            data=payload,
            message=Message(message_id=1, date=now_utc(), chat=Chat(id=uid, type="private")),
        )
        await self.dp.feed_update(self.bot, Update(update_id=index, callback_query=call))

    @property
    def messages(self):
        return [x for x in self.session.calls if isinstance(x, SendMessage)]

    @property
    def last(self):
        return self.messages[-1]

    def button(self, text):
        for row in self.last.reply_markup.inline_keyboard:
            for b in row:
                if b.text == text:
                    assert len(b.callback_data.encode()) <= 64
                    return b.callback_data
        raise AssertionError(f"Missing button: {text}")

    async def close(self):
        await self.dp.storage.close()
        await self.dp.fsm.events_isolation.close()
        await self.bot.session.close()


@pytest.fixture
async def bot(repo, draft):
    h = Harness(repo, draft)
    yield h
    await h.close()


async def test_end_to_end_create_duplicate_review_and_stale_button(bot, repo):
    await bot.send("/start")
    await bot.send("bank")
    assert "банк" in bot.last.text
    assert bot.app.llm.prepare_card.await_count == 1
    await bot.send("  BANK  ")
    assert bot.app.llm.prepare_card.await_count == 1
    await bot.send("/review")
    assert "Вспомните перевод" in bot.last.text
    await bot.click(bot.button("Показать ответ"))
    rate = bot.button("Вспомнил")
    await bot.click(rate)
    assert "Занятие закончено" in bot.last.text
    await bot.click(rate)
    assert "устарела" in bot.last.text
    user = await repo.get_or_create_user(1001)
    assert (await repo.statistics(user, now_utc()))["reviews"] == 1


async def test_refinement_cancel_then_save_separately(bot, repo, draft):
    await bot.send("bank")
    change = bot.button("Изменить перевод")
    await bot.click(change)
    bot.app.llm.prepare_card.return_value = draft.model_copy(
        update={"translation_ru": "берег", "example_en": "We sat on the river bank."}
    )
    await bot.send("берег")
    assert "Предпросмотр" in bot.last.text
    await bot.click(bot.button("Отмена"))
    user = await repo.get_or_create_user(1001)
    cards = await repo.find_cards(user, "bank")
    assert len(cards) == 1 and cards[0].translation_ru == "банк"
    await bot.click(change)
    await bot.send("берег")
    save = bot.button("Сохранить отдельно")
    await bot.click(save)
    assert len(await repo.find_cards(user, "bank")) == 2
    await bot.click(save)
    assert "устарела" in bot.last.text


async def test_two_kinds_and_gap_answer(bot, repo, draft):
    await bot.send("bank")
    user = await repo.get_or_create_user(1001)
    await repo.insert_card(user, draft.model_copy(update={"translation_ru": "берег"}))
    await bot.send("Повторить")
    await bot.click(bot.button("Показать ответ"))
    await bot.click(bot.button("Не вспомнил"))
    assert "_____" in bot.last.text
    await bot.send("BANK.")
    assert "Ответ совпал" in bot.last.text
    await bot.click(bot.button("С трудом"))
    assert "Занятие закончено" in bot.last.text
    assert (await repo.statistics(user, now_utc()))["reviews"] == 2


async def test_reminder_wizard_and_settings(bot, repo):
    await bot.send("/settings")
    await bot.click(bot.button("Настроить напоминания"))
    await bot.click(bot.button("Будни"))
    await bot.click(bot.button("Самара"))
    await bot.send("19:30")
    user = await repo.get_or_create_user(1001)
    assert not (await repo.get_settings(user))["reminder_enabled"]
    await bot.click(bot.button("Включить"))
    settings = await repo.get_settings(user)
    assert settings["reminder_enabled"] and settings["reminder_days"] == [1, 2, 3, 4, 5]
    assert settings["reminder_time"].hour == 19 and settings["reminder_time"].minute == 30
    await bot.click(bot.button("Отключить напоминания"))
    assert not (await repo.get_settings(user))["reminder_enabled"]


async def test_telegram_replayed_100_times_no_generation(bot):
    update_id = await bot.send("bank")
    original_count = len(bot.messages)
    for _ in range(100):
        await bot.send("bank", update_id=update_id)
    assert len(bot.messages) == original_count
    assert bot.app.llm.prepare_card.await_count == 1


async def test_stale_foreign_and_group_events(bot, repo):
    await bot.send("bank")
    action = bot.button("Изменить перевод")
    await bot.click(action, uid=9999)
    assert "не найдена" in bot.last.text
    count_before = len(bot.messages)
    await bot.send("bank", group=True)
    assert len(bot.messages) == count_before
    await bot.click("draft:garbage:replace")
    assert "устарела" in bot.last.text
    await bot.click("a:broken")
    assert "недоступно" in bot.last.text


async def test_invalid_input_no_llm(bot):
    for text in (" ", "абв", "a" * 101):
        await bot.send(text)
        assert "1–100" in bot.last.text
    bot.app.llm.prepare_card.assert_not_awaited()


async def test_options_and_context_paths(bot, draft, repo):
    await bot.send("bank")
    options = bot.button("Выбрать перевод")
    context = bot.button("Добавить контекст")
    await bot.click(options)
    bot.app.llm.prepare_card.return_value = draft.model_copy(update={"translation_ru": "берег"})
    await bot.click(bot.button("берег"))
    assert "Предпросмотр" in bot.last.text
    await bot.click(bot.button("Отмена"))
    await bot.click(context)
    await bot.send("We sat on the river bank.")
    assert "Предпросмотр" in bot.last.text
    await bot.click(bot.button("Заменить карточку"))
    user = await repo.get_or_create_user(1001)
    assert (await repo.find_cards(user, "bank"))[0].translation_ru == "берег"


@pytest.mark.parametrize("legacy_button", [False, True])
async def test_bank_shore_to_financial_meaning_without_regenerating_example(
    bot, repo, draft, monkeypatch, legacy_button
):
    river = draft.model_copy(
        update={
            "translation_ru": "берег",
            "example_en": "We sat on the river bank.",
            "example_ru": "Мы сидели на берегу реки.",
            "explanation": "Здесь bank означает берег реки.",
        }
    )
    requests = []

    async def provider(request):
        payload = json.loads(json.loads(request.content)["messages"][1]["content"])
        requests.append(payload)
        if "output_schema" not in payload:
            content = json.dumps({"options": ["берег", "банк", " БАНК "]})
        else:
            material = draft if payload.get("requested_translation") == "банк" else river
            content = material.model_dump_json()
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        )

    client = LLMClient(
        Settings(_env_file=None, llm_api_key="test-only"),
        httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    )
    bot.app.llm = client
    bot.app.cards.llm = client
    update_example = AsyncMock(side_effect=AssertionError("Meaning choice must not update example"))
    monkeypatch.setattr(repo, "update_example", update_example)
    try:
        await bot.send("bank")
        assert "берег" in bot.last.text
        user = await repo.get_or_create_user(1001)
        original = (await repo.find_cards(user, "bank"))[0]
        button = bot.button("Выбрать перевод")
        assert button == f"meanings:{original.id}:{original.revision}"
        if legacy_button:
            button = f"a:{original.id}:{original.revision}:options"
        await bot.click(button)
        assert "Выберите другое значение" in bot.last.text
        assert requests[-1] == {
            "expression": "bank",
            "level": "A2",
            "current_translation": "берег",
        }
        assert len(requests) == 2  # Initial card and meanings only; no new example.
        assert [b.text for row in bot.last.reply_markup.inline_keyboard for b in row] == ["банк"]
        assert await repo.get_card(user, original.id) == original
        await bot.click(bot.button("банк"))
        assert "Предпросмотр" in bot.last.text and "банк" in bot.last.text
        assert await repo.get_card(user, original.id) == original
        await bot.click(bot.button("Заменить карточку"))
        changed = await repo.get_card(user, original.id)
        assert changed.translation_ru == "банк" and changed.example_en == draft.example_en
        assert changed.stage == 0 and changed.revision == original.revision + 1
        assert len(requests) == 3
        update_example.assert_not_awaited()
    finally:
        await client.close()


async def test_translation_choices_still_work_after_same_example_error(bot):
    await bot.send("bank")
    choose_translation = bot.button("Выбрать перевод")
    await bot.click(bot.button("Другой пример"))
    assert "Сервис вернул тот же пример" in bot.last.text
    before = bot.app.llm.prepare_card.await_count
    await bot.click(choose_translation)
    assert "Выберите другое значение" in bot.last.text
    assert bot.app.llm.prepare_card.await_count == before
    assert bot.button("берег").startswith("opt:")


async def test_html_escaped_in_cards(bot, draft):
    bot.app.llm.prepare_card.return_value = draft.model_copy(
        update={"translation_ru": "банк <script>"}
    )
    await bot.send("bank")
    assert "&lt;script&gt;" in bot.last.text


async def test_refinement_failure_preserves_original(bot, repo):
    from english_bot.domain import UserError

    await bot.send("bank")
    change = bot.button("Изменить перевод")
    user = await repo.get_or_create_user(1001)
    before = (await repo.find_cards(user, "bank"))[0]
    await bot.click(change)
    bot.app.llm.prepare_card.side_effect = UserError("Сервис временно недоступен.")
    await bot.send("берег")
    assert "недоступен" in bot.last.text
    assert (await repo.find_cards(user, "bank"))[0] == before


async def test_end_early_keeps_completed_grade(bot, repo, draft):
    await bot.send("bank")
    user = await repo.get_or_create_user(1001)
    await repo.insert_card(user, draft.model_copy(update={"translation_ru": "берег"}))
    await bot.send("/review")
    await bot.click(bot.button("Показать ответ"))
    await bot.click(bot.button("Вспомнил"))
    await bot.click(bot.button("Закончить занятие"))
    assert (await repo.statistics(user, now_utc()))["reviews"] == 1
