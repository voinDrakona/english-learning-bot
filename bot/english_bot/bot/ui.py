from html import escape

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

STATUS = {"new": "Новая", "learning": "Изучается", "mastered": "Освоена"}
MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Мой словарь"), KeyboardButton(text="Повторить")],
        [KeyboardButton(text="Настройки"), KeyboardButton(text="Прогресс")],
    ],
    resize_keyboard=True,
)


def keyboard(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data=data) for text, data in row]
            for row in rows
            if row
        ]
    )


def card_text(card, preview=False):
    title = "Предпросмотр изменения" if preview else "Карточка"
    text = (
        f"<b>{title}</b>\n\n<b>{escape(card.expression)}</b> — {escape(card.translation_ru)}\n"
        f"{escape(card.part_of_speech)} · {card.example_level}\n\n"
        f"{escape(card.example_en)}\n{escape(card.example_ru)}\n\n{escape(card.explanation)}"
    )
    if not preview:
        text += f"\n\n{STATUS[card.status]} · этап {card.stage}/5"
    return text


def card_keyboard(card):
    p = f"a:{card.id}:{card.revision}:"
    return keyboard(
        [
            [("Послушать слово", p + "word"), ("Послушать пример", p + "audioexample")],
            [("Выбрать перевод", f"meanings:{card.id}:{card.revision}")],
            [("Изменить перевод", p + "translation"), ("Добавить контекст", p + "context")],
            [("Другой пример", p + "example"), ("Показать сцену", p + "scene")],
            [("Удалить карточку", p + "delete")],
        ]
    )


def settings_text(s):
    days = ", ".join(["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][x - 1] for x in s["reminder_days"])
    reminder = "включены" if s["reminder_enabled"] else "выключены"
    auto = "включена" if s["auto_pronunciation"] else "выключена"
    pause = f"\nПауза до {s['pause_until'].strftime('%d.%m.%Y')}" if s["pause_until"] else ""
    return (
        f"<b>Настройки</b>\nУровень: {s['english_level']}\nКарточек за занятие: {s['session_size']}\n"
        f"Автоозвучка слова: {auto}\nНапоминания: {reminder}\n"
        f"{days}, {s['reminder_time'].strftime('%H:%M')} · {escape(s['timezone'])}{pause}"
    )


def settings_keyboard(s):
    return keyboard(
        [
            [(x, f"set:english_level:{x}") for x in ("A1", "A2", "B1", "B2")],
            [(f"{x} карточек", f"set:session_size:{x}") for x in (3, 5, 10)],
            [
                (
                    "Выключить автоозвучку" if s["auto_pronunciation"] else "Включить автоозвучку",
                    f"set:auto_pronunciation:{0 if s['auto_pronunciation'] else 1}",
                )
            ],
            [("Настроить напоминания", "rem:setup")],
            [("Отключить напоминания", "rem:disable"), ("Снять паузу", "rem:resume")],
            [(f"Пауза {x} дн.", f"rem:pause:{x}") for x in (1, 7, 30)],
            [("Часовой пояс для статистики", "rem:zone")],
        ]
    )
