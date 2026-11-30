import secrets
from datetime import time, timedelta
from html import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, Message

from english_bot.bot.ui import (
    MENU,
    STATUS,
    card_keyboard,
    card_text,
    keyboard,
    settings_keyboard,
    settings_text,
)
from english_bot.domain import CardDraft, StaleAction, UserError, answer_key, now_utc, short_input


class Input(StatesGroup):
    text = State()


def nonce():
    return secrets.token_hex(5)


def valid_pending(data, key, token):
    item = data.get(key)
    if not item or item.get("nonce") != token or now_utc().timestamp() > item.get("expires", 0):
        raise StaleAction()
    return item


def expiry():
    return now_utc().timestamp() + 15 * 60


async def show_card(message, card, app, user_id, *, auto=True):
    await message.answer(card_text(card), reply_markup=card_keyboard(card))
    settings = await app.repo.get_settings(user_id)
    if auto and settings["auto_pronunciation"]:
        try:
            path = await app.speech.get_pronunciation(user_id, card.id, "word")
            await message.answer_voice(FSInputFile(path))
        except UserError as e:
            await message.answer(str(e))


async def show_cards(message, cards, app, user_id):
    if len(cards) == 1:
        await show_card(message, cards[0], app, user_id)
    else:
        await message.answer(
            "У выражения сохранено несколько значений. Выберите:",
            reply_markup=keyboard(
                [[(f"{c.expression} — {c.translation_ru}"[:60], f"c:{c.id}")] for c in cards]
            ),
        )


async def show_translation_options(message, state, app, user_id, card_id, revision):
    card = await app.repo.get_card(user_id, card_id)
    if card.revision != revision:
        raise StaleAction()
    settings = await app.repo.get_settings(user_id)
    options = await app.llm.get_translation_options(
        card.expression,
        settings["english_level"],
        current_translation=card.translation_ru,
    )
    # Listing meanings never regenerates or changes the saved example.
    source = {
        "card_id": card.id,
        "token": app.repo.tokens.make("change", user_id, card),
        "nonce": nonce(),
        "expires": expiry(),
        "options": options,
    }
    await state.clear()
    await state.update_data(source=source)
    await message.answer(
        f"Сейчас: <b>{escape(card.expression)} — {escape(card.translation_ru)}</b>\n"
        "Выберите другое значение для предпросмотра:",
        reply_markup=keyboard(
            [[(text[:60], f"opt:{source['nonce']}:{i}")] for i, text in enumerate(options)]
        ),
    )


async def show_dictionary(message, app, user_id, state, status="all", page=1):
    data = await state.get_data()
    query = data.get("dictionary_query")
    cards, has_more = await app.repo.list_cards(
        user_id, None if status == "all" else status, query, page
    )
    rows = [
        [(f"{c.expression} — {c.translation_ru} · {STATUS[c.status]}"[:60], f"c:{c.id}")]
        for c in cards
    ]
    rows += [
        [
            ("Все", "lst:all:1"),
            ("Новые", "lst:new:1"),
            ("Изучаются", "lst:learning:1"),
            ("Освоены", "lst:mastered:1"),
        ]
    ]
    pages = []
    if page > 1:
        pages.append(("←", f"lst:{status}:{page - 1}"))
    if has_more:
        pages.append(("→", f"lst:{status}:{page + 1}"))
    rows += [pages, [("Найти слово", "search"), ("Сбросить поиск", "searchclear")]]
    label = f"Мой словарь · страница {page}"
    if query:
        label += f"\nПоиск: {escape(query)}"
    if not cards:
        label += "\nНичего не найдено. Для добавления отправьте английское слово."
    await message.answer(label, reply_markup=keyboard(rows))


async def preview(message, state, draft, source):
    pending = {**source, "nonce": nonce(), "expires": expiry(), "draft": draft.model_dump()}
    await state.set_state(None)
    await state.update_data(draft=pending)
    n = pending["nonce"]
    await message.answer(
        card_text(draft, True),
        reply_markup=keyboard(
            [
                [("Заменить карточку", f"draft:{n}:replace")],
                [("Сохранить отдельно", f"draft:{n}:separate")],
                [("Отмена", f"draft:{n}:cancel")],
            ]
        ),
    )


async def show_task(message, state, app, user_id):
    data = await state.get_data()
    session = data.get("session")
    if not session:
        raise StaleAction()
    while session["index"] < len(session["tasks"]):
        index = session["index"]
        task = session["tasks"][index]
        try:
            card = await app.repo.get_card(user_id, task["card_id"])
            app.repo.tokens.check(task["token"], "review", user_id, card)
        except UserError:
            session["index"] += 1
            await state.update_data(session=session)
            continue
        kind = task["kind"]
        prompt = (
            f"Вспомните перевод:\n\n<b>{escape(card.expression)}</b>"
            if kind == "translation"
            else f"Заполните пропуск английским выражением. Напишите ответ сообщением.\n\n{escape(card.gap_text)}"
        )
        session["revealed"] = False
        await state.update_data(session=session, mode="gap" if kind == "gap" else "review_wait")
        await state.set_state(Input.text)
        await message.answer(
            f"<b>Карточка {index + 1}/{len(session['tasks'])}</b>\n\n" + prompt,
            reply_markup=keyboard(
                [
                    [("Показать ответ", f"rv:{session['nonce']}:{index}:show")],
                    [("Закончить занятие", f"rv:{session['nonce']}:{index}:end")],
                ]
            ),
        )
        return
    await state.clear()
    await message.answer("Занятие закончено. Выставленные оценки сохранены.", reply_markup=MENU)


async def reveal(message, state, app, user_id, supplied=None):
    data = await state.get_data()
    session = data.get("session")
    if not session or session["index"] >= len(session["tasks"]) or session.get("revealed"):
        raise StaleAction()
    task = session["tasks"][session["index"]]
    card = await app.repo.get_card(user_id, task["card_id"])
    app.repo.tokens.check(task["token"], "review", user_id, card)
    result = ""
    if supplied is not None:
        result = (
            "Ответ совпал.\n\n"
            if answer_key(supplied) == answer_key(card.example_answer)
            else "Правильный вариант показан ниже.\n\n"
        )
    session["revealed"] = True
    await state.update_data(session=session, mode="review_grade")
    p = f"rv:{session['nonce']}:{session['index']}:"
    await message.answer(
        result + card_text(card),
        reply_markup=keyboard(
            [
                [
                    ("Вспомнил", p + "remembered"),
                    ("С трудом", p + "hard"),
                    ("Не вспомнил", p + "forgot"),
                ],
                [("Закончить занятие", p + "end")],
            ]
        ),
    )


async def reminder_days(message, state):
    await state.set_state(Input.text)
    await state.update_data(mode="reminder_days")
    await message.answer(
        "Выберите дни напоминаний или напишите номера через запятую: 1 — понедельник, 7 — воскресенье. Отмена: /cancel",
        reply_markup=keyboard(
            [
                [("Каждый день", "days:1,2,3,4,5,6,7")],
                [("Будни", "days:1,2,3,4,5"), ("Выходные", "days:6,7")],
            ]
        ),
    )


async def reminder_zone(message, state, *, standalone=False):
    await state.set_state(Input.text)
    await state.update_data(mode="zone_only" if standalone else "reminder_zone")
    await message.answer(
        "Выберите город или отправьте часовой пояс IANA, например Asia/Yekaterinburg.",
        reply_markup=keyboard(
            [
                [("Самара", "zone:Europe/Samara"), ("Москва", "zone:Europe/Moscow")],
                [("Париж", "zone:Europe/Paris"), ("UTC", "zone:UTC")],
            ]
        ),
    )


def make_router():
    router = Router()

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext):
        await state.clear()
        await message.answer(
            "Отправьте английское слово или выражение — я сохраню карточку с переводом и примером.\n\n"
            "В карточке можно уточнить значение, послушать произношение и найти сцену. Повторения доступны сразу; напоминания и автоозвучка включаются в настройках.\n\n"
            "/dictionary — словарь\n/review — повторить\n/settings — настройки\n/progress — прогресс\n/cancel — отменить действие\n/help — помощь",
            reply_markup=MENU,
        )

    @router.message(Command("help"))
    async def help_(message: Message):
        await message.answer(
            "Добавить слово: просто отправьте bank или look after.\n"
            "Перевод уточняется через предпросмотр: заменить карточку, сохранить другое значение отдельно или отменить. Замена начинает повторение заново.\n"
            "На повторении сначала откройте ответ, затем оцените себя. «Не вспомнил» — через 10 минут; «С трудом» — через сутки.\n"
            "Напоминания приходят только в выбранные дни и время, при наличии слов к повторению.\n"
            "Тексты для карточки передаются внешнему сервису перевода, включая добавленный вами контекст. Telegram ID и словарь туда не отправляются. Озвучка создаётся локально.\n"
            "Сцены доступны только из подготовленной коллекции. Голосовые ответы и проверка произношения в эту версию не входят.\n"
            "Отменить действие или закончить занятие: /cancel",
            reply_markup=MENU,
        )

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext):
        await state.clear()
        await message.answer(
            "Действие отменено. Уже сохранённые оценки остаются.", reply_markup=MENU
        )

    @router.message(Command("dictionary"))
    @router.message(F.text == "Мой словарь")
    async def dictionary(message: Message, state: FSMContext, app, user_id):
        await state.clear()
        await show_dictionary(message, app, user_id, state)

    @router.message(Command("settings"))
    @router.message(F.text == "Настройки")
    async def settings(message: Message, state: FSMContext, app, user_id):
        await state.clear()
        s = await app.repo.get_settings(user_id)
        await message.answer(settings_text(s), reply_markup=settings_keyboard(s))

    @router.message(Command("progress"))
    @router.message(F.text == "Прогресс")
    async def progress(message: Message, state: FSMContext, app, user_id):
        await state.clear()
        counts = await app.repo.statistics(user_id, now_utc())
        await message.answer(
            f"<b>Прогресс</b>\nНовых: {counts['new']}\nИзучается: {counts['learning']}\n"
            f"Освоено: {counts['mastered']}\nОценок за 7 календарных дней: {counts['reviews']}"
        )

    @router.message(Command("review"))
    @router.message(F.text == "Повторить")
    async def review(message: Message, state: FSMContext, app, user_id):
        await state.clear()
        s = await app.repo.get_settings(user_id)
        cards = await app.repo.get_due_cards(user_id, now_utc(), s["session_size"])
        if not cards:
            await message.answer(
                "Пока нет карточек к повторению. Добавьте слово или вернитесь позже.",
                reply_markup=MENU,
            )
            return
        tasks = [
            {
                "card_id": c.id,
                "token": app.repo.tokens.make("review", user_id, c),
                "kind": "gap" if i % 2 else "translation",
            }
            for i, c in enumerate(cards)
        ]
        await state.update_data(
            session={"nonce": nonce(), "index": 0, "tasks": tasks, "revealed": False}
        )
        await show_task(message, state, app, user_id)

    @router.callback_query(F.data.startswith("c:"))
    async def open_card(call: CallbackQuery, state: FSMContext, app, user_id):
        await state.clear()
        await show_card(
            call.message,
            await app.repo.get_card(user_id, int(call.data.split(":")[1])),
            app,
            user_id,
        )

    @router.callback_query(F.data.startswith("lst:"))
    async def list_page(call: CallbackQuery, state: FSMContext, app, user_id):
        _, status, page = call.data.split(":")
        await state.set_state(None)
        await show_dictionary(call.message, app, user_id, state, status, int(page))

    @router.callback_query(F.data.in_({"search", "searchclear"}))
    async def search(call: CallbackQuery, state: FSMContext, app, user_id):
        await state.clear()
        if call.data == "searchclear":
            await show_dictionary(call.message, app, user_id, state)
        else:
            await state.set_state(Input.text)
            await state.update_data(mode="search")
            await call.message.answer(
                "Введите часть английского выражения для поиска. Отмена: /cancel"
            )

    @router.callback_query(F.data.startswith("meanings:"))
    async def translation_options(call: CallbackQuery, state: FSMContext, app, user_id):
        _, card_id, revision = call.data.split(":")
        await show_translation_options(
            call.message, state, app, user_id, int(card_id), int(revision)
        )

    @router.callback_query(F.data.startswith("a:"))
    async def card_action(call: CallbackQuery, state: FSMContext, app, user_id):
        _, id_, revision, action = call.data.split(":")
        card_id = int(id_)
        if action == "options":
            # Previously sent cards keep the same meaning-selection behavior.
            await show_translation_options(
                call.message, state, app, user_id, card_id, int(revision)
            )
            return
        card = await app.repo.get_card(user_id, card_id)
        if card.revision != int(revision):
            raise StaleAction()
        if action in {"word", "audioexample"}:
            target = "word" if action == "word" else "example"
            await call.message.answer_voice(
                FSInputFile(await app.speech.get_pronunciation(user_id, card_id, target))
            )
        elif action == "scene":
            scene = await app.scenes.find_scene(card.expression)
            if not scene:
                await call.message.answer(
                    "В подготовленной коллекции нет подходящей сцены для этого выражения."
                )
                return
            path = await app.scenes.extract_clip(
                scene["movie_path"], scene["start_ms"], scene["end_ms"]
            )
            await call.message.answer_video(FSInputFile(path), supports_streaming=True)
            await call.message.answer(
                f"<b>{escape(scene['title'])}</b>\n{escape(scene['text_en'])}\n{escape(scene['text_ru'])}"
            )
        elif action == "example":
            updated = await app.cards.regenerate_example(user_id, card_id)
            await show_card(call.message, updated, app, user_id, auto=False)
        elif action == "delete":
            token = app.repo.tokens.make("delete", user_id, card)
            await call.message.answer(
                f"Удалить карточку «{escape(card.expression)} — {escape(card.translation_ru)}»?",
                reply_markup=keyboard(
                    [[("Удалить", f"del:{card_id}:{token}"), ("Отмена", f"c:{card_id}")]]
                ),
            )
        elif action in {"translation", "context"}:
            await state.clear()
            source = {
                "card_id": card_id,
                "token": app.repo.tokens.make("change", user_id, card),
                "nonce": nonce(),
                "expires": expiry(),
            }
            await state.set_state(Input.text)
            await state.update_data(source=source, mode=action)
            await call.message.answer(
                "Введите русский перевод (до 200 символов). Отмена: /cancel"
                if action == "translation"
                else "Отправьте исходное английское предложение (до 500 символов). Отмена: /cancel"
            )
        else:
            raise StaleAction()

    @router.callback_query(F.data.startswith("opt:"))
    async def option(call: CallbackQuery, state: FSMContext, app, user_id):
        _, token, index = call.data.split(":")
        source = valid_pending(await state.get_data(), "source", token)
        if not 0 <= int(index) < len(source.get("options", [])):
            raise StaleAction()
        draft = await app.cards.prepare_change(
            user_id, source["card_id"], source["token"], translation=source["options"][int(index)]
        )
        await preview(call.message, state, draft, source)

    @router.callback_query(F.data.startswith("draft:"))
    async def confirm(call: CallbackQuery, state: FSMContext, app, user_id):
        _, token, action = call.data.split(":")
        pending = valid_pending(await state.get_data(), "draft", token)
        if action == "cancel":
            await state.clear()
            await call.message.answer("Изменение отменено. Исходная карточка сохранена.")
            return
        card = await app.repo.confirm_card_change(
            user_id,
            pending["card_id"],
            CardDraft.model_validate(pending["draft"]),
            pending["token"],
            action,
        )
        await state.clear()
        await show_card(call.message, card, app, user_id)

    @router.callback_query(F.data.startswith("del:"))
    async def delete(call: CallbackQuery, app, user_id):
        _, card_id, token = call.data.split(":")
        await app.repo.delete_card(user_id, int(card_id), token)
        await call.message.answer("Карточка удалена.")

    @router.callback_query(F.data.startswith("rv:"))
    async def review_action(call: CallbackQuery, state: FSMContext, app, user_id):
        _, token, index, action = call.data.split(":")
        data = await state.get_data()
        session = data.get("session")
        if not session or session["nonce"] != token or session["index"] != int(index):
            raise StaleAction()
        if action == "end":
            await state.clear()
            await call.message.answer(
                "Занятие завершено. Уже выставленные оценки сохранены.", reply_markup=MENU
            )
        elif action == "show":
            await reveal(call.message, state, app, user_id)
        elif action in {"remembered", "hard", "forgot"}:
            if not session.get("revealed"):
                raise StaleAction()
            task = session["tasks"][session["index"]]
            card = await app.repo.submit_review(
                user_id, task["card_id"], action, task["token"], now_utc()
            )
            s = await app.repo.get_settings(user_id)
            when = card.next_review_at.astimezone(ZoneInfo(s["timezone"])).strftime(
                "%d.%m.%Y %H:%M"
            )
            await call.message.answer(f"Оценка сохранена. Следующее повторение: {when}.")
            session["index"] += 1
            await state.update_data(session=session)
            await show_task(call.message, state, app, user_id)
        else:
            raise StaleAction()

    @router.callback_query(F.data.startswith("set:"))
    async def set_setting(call: CallbackQuery, app, user_id):
        _, key, value = call.data.split(":")
        if key == "session_size":
            value = int(value)
        elif key == "auto_pronunciation":
            if value not in {"0", "1"}:
                raise StaleAction()
            value = value == "1"
        elif key != "english_level":
            raise StaleAction()
        s = await app.repo.update_settings(user_id, {key: value})
        await call.message.answer(settings_text(s), reply_markup=settings_keyboard(s))

    @router.callback_query(F.data.startswith("rem:"))
    async def reminders(call: CallbackQuery, state: FSMContext, app, user_id):
        parts = call.data.split(":")
        action = parts[1]
        s = await app.repo.get_settings(user_id)
        if action == "setup":
            await state.clear()
            await reminder_days(call.message, state)
            return
        if action == "zone":
            await state.clear()
            await reminder_zone(call.message, state, standalone=True)
            return
        if action == "disable":
            changes = {"reminder_enabled": False}
        elif action == "resume":
            changes = {"pause_until": None}
        elif action == "pause" and int(parts[2]) in {1, 7, 30}:
            changes = {
                "pause_until": now_utc().astimezone(ZoneInfo(s["timezone"])).date()
                + timedelta(days=int(parts[2]))
            }
        elif action == "confirm":
            data = await state.get_data()
            pending = valid_pending(data, "reminder", parts[2])
            changes = {
                "reminder_enabled": True,
                "reminder_days": pending["days"],
                "timezone": pending["timezone"],
                "reminder_time": time.fromisoformat(pending["time"]),
                "pause_until": None,
            }
        else:
            raise StaleAction()
        s = await app.repo.update_settings(user_id, changes)
        await state.clear()
        await call.message.answer(settings_text(s), reply_markup=settings_keyboard(s))

    @router.callback_query(F.data.startswith("days:"))
    async def days(call: CallbackQuery, state: FSMContext):
        data = await state.get_data()
        if data.get("mode") != "reminder_days":
            raise StaleAction()
        values = [int(x) for x in call.data.split(":")[1].split(",")]
        await state.update_data(reminder={"days": values, "nonce": nonce(), "expires": expiry()})
        await reminder_zone(call.message, state)

    @router.callback_query(F.data.startswith("zone:"))
    async def zone(call: CallbackQuery, state: FSMContext, app, user_id):
        await accept_zone(call.message, state, app, user_id, call.data.split(":", 1)[1])

    @router.message(F.text)
    async def text(message: Message, state: FSMContext, app, user_id):
        if message.text.startswith("/"):
            await message.answer("Неизвестная команда. Список команд: /help")
            return
        data = await state.get_data()
        mode = data.get("mode") if await state.get_state() else None
        if mode in {"translation", "context"}:
            source = data["source"]
            valid_pending(data, "source", source["nonce"])
            value = short_input(
                message.text,
                200 if mode == "translation" else 500,
                "Перевод" if mode == "translation" else "Контекст",
            )
            if mode == "context" and not any("a" <= c.lower() <= "z" for c in value):
                raise UserError("Контекст должен содержать английское предложение.")
            draft = await app.cards.prepare_change(
                user_id,
                source["card_id"],
                source["token"],
                translation=value if mode == "translation" else None,
                context=value if mode == "context" else None,
            )
            await preview(message, state, draft, source)
        elif mode == "search":
            query = short_input(message.text, 100, "Поиск")
            await state.clear()
            await state.update_data(dictionary_query=query)
            await show_dictionary(message, app, user_id, state)
        elif mode == "gap":
            await reveal(message, state, app, user_id, short_input(message.text, 100, "Ответ"))
        elif mode in {"review_wait", "review_grade"}:
            await message.answer("Используйте кнопки текущего задания. Закончить занятие: /cancel")
        elif mode == "reminder_days":
            try:
                days = sorted(set(int(x.strip()) for x in message.text.split(",")))
            except ValueError:
                raise UserError("Введите дни через запятую, например 1,3,5.") from None
            if not days or any(not 1 <= x <= 7 for x in days):
                raise UserError("Допустимы номера дней от 1 до 7.")
            await state.update_data(reminder={"days": days, "nonce": nonce(), "expires": expiry()})
            await reminder_zone(message, state)
        elif mode in {"zone_only", "reminder_zone"}:
            await accept_zone(message, state, app, user_id, message.text.strip())
        elif mode == "reminder_time":
            try:
                parsed = time.fromisoformat(message.text.strip())
                if len(message.text.strip()) != 5 or parsed.tzinfo:
                    raise ValueError
            except ValueError:
                raise UserError("Введите время в формате ЧЧ:ММ, например 19:30.") from None
            reminder = data["reminder"]
            reminder.update(time=parsed.isoformat(), expires=expiry())
            await state.set_state(None)
            await state.update_data(reminder=reminder)
            await message.answer(
                f"Включить напоминания в {parsed.strftime('%H:%M')} ({escape(reminder['timezone'])}), дни: "
                + ", ".join(map(str, reminder["days"]))
                + "?\nТолько при наличии карточек к повторению, не чаще одной попытки в день.",
                reply_markup=keyboard([[("Включить", f"rem:confirm:{reminder['nonce']}")]]),
            )
        else:
            await state.clear()
            await show_cards(
                message, await app.cards.create_or_open_card(user_id, message.text), app, user_id
            )

    @router.message()
    async def unsupported(message: Message):
        await message.answer("Отправьте английское слово текстом. Команды и помощь: /help")

    @router.callback_query()
    async def unknown_callback(call: CallbackQuery):
        raise StaleAction()

    return router


async def accept_zone(message, state, app, user_id, value):
    data = await state.get_data()
    if data.get("mode") not in {"zone_only", "reminder_zone"} or not await state.get_state():
        raise StaleAction()
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise UserError("Часовой пояс не найден. Пример: Europe/Samara.") from None
    if data["mode"] == "zone_only":
        s = await app.repo.update_settings(user_id, {"timezone": value})
        await state.clear()
        await message.answer(settings_text(s), reply_markup=settings_keyboard(s))
    else:
        reminder = data["reminder"]
        reminder["timezone"] = value
        await state.update_data(reminder=reminder, mode="reminder_time")
        await message.answer(
            "Отправьте местное время напоминания в формате ЧЧ:ММ, например 19:30. Отмена: /cancel"
        )
