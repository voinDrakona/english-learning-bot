from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from english_bot.db import (
    AudioCache,
    Card,
    ProcessedUpdate,
    ReviewHistory,
    ReviewProgress,
    User,
    UserSettings,
)
from english_bot.domain import (
    CardDraft,
    CardView,
    NotFound,
    StaleAction,
    Tokens,
    UserError,
    card_status,
    normalize,
    now_utc,
    schedule,
)


def insert(model, session):
    return (sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert)(model)


DRAFT_FIELDS = tuple(CardDraft.model_fields)


def view(card: Card, progress: ReviewProgress) -> CardView:
    return CardView(
        **{f: getattr(card, f) for f in DRAFT_FIELDS},
        id=card.id,
        stage=progress.stage,
        status=card_status(progress.stage, progress.reviewed_once),
        next_review_at=progress.next_review_at,
        revision=card.revision,
        review_version=progress.version,
    )


def settings_dict(settings: UserSettings) -> dict:
    return {c.name: getattr(settings, c.name) for c in UserSettings.__table__.columns}


class Repository:
    def __init__(self, sessions, tokens: Tokens, default_timezone: str = "Europe/Samara"):
        self.sessions = sessions
        self.tokens = tokens
        self.default_timezone = default_timezone

    async def claim_update(self, key: str) -> bool:
        async with self.sessions.begin() as s:
            result = await s.execute(
                insert(ProcessedUpdate, s)
                .values(key=key, created_at=now_utc())
                .on_conflict_do_nothing()
                .returning(ProcessedUpdate.key)
            )
            return result.scalar_one_or_none() is not None

    async def get_or_create_user(self, telegram_user_id: int) -> int:
        async with self.sessions.begin() as s:
            await s.execute(
                insert(User, s)
                .values(telegram_user_id=telegram_user_id)
                .on_conflict_do_nothing(index_elements=[User.telegram_user_id])
            )
            user_id = await s.scalar(
                select(User.id).where(User.telegram_user_id == telegram_user_id)
            )
            # Use SQLAlchemy column defaults on the insert, not DB implicit NULLs.
            await s.execute(
                insert(UserSettings, s)
                .values(user_id=user_id, timezone=self.default_timezone)
                .on_conflict_do_nothing(index_elements=[UserSettings.user_id])
            )
            return user_id

    async def _owned(self, s, user_id: int, card_id: int, lock: bool = False):
        stmt = (
            select(Card, ReviewProgress)
            .join(ReviewProgress)
            .where(Card.id == card_id, Card.user_id == user_id)
        )
        if lock:
            stmt = stmt.with_for_update(of=(Card, ReviewProgress))
        row = (await s.execute(stmt)).first()
        if row is None:
            raise NotFound()
        return row

    async def get_card(self, user_id: int, card_id: int) -> CardView:
        async with self.sessions() as s:
            return view(*await self._owned(s, user_id, card_id))

    async def find_cards(self, user_id: int, expression: str) -> list[CardView]:
        async with self.sessions() as s:
            rows = await s.execute(
                select(Card, ReviewProgress)
                .join(ReviewProgress)
                .where(Card.user_id == user_id, Card.expression_key == normalize(expression))
                .order_by(Card.id)
            )
            return [view(*row) for row in rows]

    async def list_cards(
        self, user_id: int, status=None, query=None, page=1
    ) -> tuple[list[CardView], bool]:
        if page < 1 or page > 100000 or status not in {None, "new", "learning", "mastered"}:
            raise UserError("Неверные параметры страницы словаря.")
        stmt = select(Card, ReviewProgress).join(ReviewProgress).where(Card.user_id == user_id)
        if status == "new":
            stmt = stmt.where(ReviewProgress.reviewed_once.is_(False))
        elif status == "mastered":
            stmt = stmt.where(ReviewProgress.stage == 5, ReviewProgress.reviewed_once.is_(True))
        elif status == "learning":
            stmt = stmt.where(ReviewProgress.reviewed_once.is_(True), ReviewProgress.stage < 5)
        if query:
            # contains(autoescape) treats '%' and '_' literally.
            stmt = stmt.where(Card.expression_key.contains(normalize(query), autoescape=True))
        async with self.sessions() as s:
            rows = list(
                (
                    await s.execute(
                        stmt.order_by(Card.expression_key, Card.id)
                        .offset((page - 1) * 10)
                        .limit(11)
                    )
                ).all()
            )
            return [view(*row) for row in rows[:10]], len(rows) > 10

    async def insert_card(self, user_id: int, draft: CardDraft, *, initial=False) -> list[CardView]:
        async with self.sessions.begin() as s:
            # Serialize inserts for one owner; enforce uniqueness in the database as well.
            await s.scalar(select(User.id).where(User.id == user_id).with_for_update())
            stmt = (
                select(Card, ReviewProgress)
                .join(ReviewProgress)
                .where(Card.user_id == user_id, Card.expression_key == normalize(draft.expression))
            )
            if not initial:
                stmt = stmt.where(Card.translation_key == normalize(draft.translation_ru))
            existing = (await s.execute(stmt.order_by(Card.id))).all()
            if existing:
                return [view(*r) for r in existing]
            card = Card(
                user_id=user_id,
                **draft.model_dump(),
                expression_key=normalize(draft.expression),
                translation_key=normalize(draft.translation_ru),
            )
            s.add(card)
            await s.flush()
            progress = ReviewProgress(card_id=card.id, next_review_at=now_utc())
            s.add(progress)
            await s.flush()
            return [view(card, progress)]

    async def confirm_card_change(
        self, user_id, card_id, draft: CardDraft, token, action
    ) -> CardView:
        if action not in {"replace", "separate"}:
            raise UserError("Неизвестное действие с карточкой.")
        async with self.sessions.begin() as s:
            # Same lock order as insertion, then card/progress.
            await s.scalar(select(User.id).where(User.id == user_id).with_for_update())
            card, progress = await self._owned(s, user_id, card_id, True)
            self.tokens.check(token, "change", user_id, view(card, progress))
            existing = (
                await s.execute(
                    select(Card, ReviewProgress)
                    .join(ReviewProgress)
                    .where(
                        Card.user_id == user_id,
                        Card.expression_key == normalize(draft.expression),
                        Card.translation_key == normalize(draft.translation_ru),
                        Card.id != card_id,
                    )
                    .order_by(Card.id)
                )
            ).first()
            if existing:
                return view(*existing)
            if action == "separate":
                # Same normalized meaning as the original is not a new card.
                if (card.expression_key, card.translation_key) == (
                    normalize(draft.expression),
                    normalize(draft.translation_ru),
                ):
                    return view(card, progress)
                new_card = Card(
                    user_id=user_id,
                    **draft.model_dump(),
                    expression_key=normalize(draft.expression),
                    translation_key=normalize(draft.translation_ru),
                )
                s.add(new_card)
                await s.flush()
                new_progress = ReviewProgress(card_id=new_card.id, next_review_at=now_utc())
                s.add(new_progress)
                await s.flush()
                return view(new_card, new_progress)
            for field in DRAFT_FIELDS:
                setattr(card, field, getattr(draft, field))
            card.expression_key, card.translation_key = (
                normalize(draft.expression),
                normalize(draft.translation_ru),
            )
            card.revision += 1
            progress.stage, progress.reviewed_once = 0, False
            progress.next_review_at = now_utc()
            progress.version += 1
            await s.execute(delete(AudioCache).where(AudioCache.card_id == card_id))
            await s.flush()
            return view(card, progress)

    async def update_example(
        self, user_id, card_id, draft: CardDraft, expected_revision: int
    ) -> CardView:
        async with self.sessions.begin() as s:
            card, progress = await self._owned(s, user_id, card_id, True)
            if card.revision != expected_revision:
                raise StaleAction()
            if (
                normalize(card.expression) != normalize(draft.expression)
                or normalize(card.translation_ru) != normalize(draft.translation_ru)
                or normalize(card.part_of_speech) != normalize(draft.part_of_speech)
                or card.pronunciation_hint != draft.pronunciation_hint
            ):
                raise UserError(
                    "Сервис изменил значение слова. Прежний пример сохранён; повторите запрос."
                )
            if normalize(card.example_en) == normalize(draft.example_en):
                raise UserError(
                    "Сервис вернул тот же пример. Прежний пример сохранён; повторите запрос."
                )
            for field in (
                "example_en",
                "example_ru",
                "explanation",
                "example_level",
                "example_answer",
                "pronunciation_hint",
            ):
                setattr(card, field, getattr(draft, field))
            card.revision += 1
            # Word audio stays usable only if its pronunciation did not change.
            await s.execute(
                delete(AudioCache).where(
                    AudioCache.card_id == card_id, AudioCache.audio_type == "example"
                )
            )
            await s.flush()
            return view(card, progress)

    async def delete_card(self, user_id, card_id, token):
        async with self.sessions.begin() as s:
            card, progress = await self._owned(s, user_id, card_id, True)
            self.tokens.check(token, "delete", user_id, view(card, progress))
            await s.delete(card)

    async def get_due_cards(self, user_id, now: datetime, limit=5) -> list[CardView]:
        if limit not in {3, 5, 10}:
            raise UserError("Размер занятия должен быть 3, 5 или 10.")
        async with self.sessions() as s:
            rows = await s.execute(
                select(Card, ReviewProgress)
                .join(ReviewProgress)
                .where(Card.user_id == user_id, ReviewProgress.next_review_at <= now)
                .order_by(ReviewProgress.next_review_at, Card.id)
                .limit(limit)
            )
            return [view(*row) for row in rows]

    async def submit_review(self, user_id, card_id, grade, task_token, now: datetime) -> CardView:
        async with self.sessions.begin() as s:
            card, progress = await self._owned(s, user_id, card_id, True)
            self.tokens.check(task_token, "review", user_id, view(card, progress))
            if progress.next_review_at > now:
                raise StaleAction()
            progress.stage, progress.next_review_at = schedule(progress.stage, grade, now)
            progress.reviewed_once = True
            progress.version += 1
            s.add(ReviewHistory(card_id=card_id, reviewed_at=now, grade=grade))
            await s.flush()
            return view(card, progress)

    async def get_settings(self, user_id) -> dict:
        async with self.sessions() as s:
            settings = await s.get(UserSettings, user_id)
            if not settings:
                raise UserError("Отправьте /start для начала работы.")
            return settings_dict(settings)

    async def update_settings(self, user_id, changes: dict) -> dict:
        allowed = {
            "english_level",
            "session_size",
            "auto_pronunciation",
            "reminder_enabled",
            "reminder_time",
            "timezone",
            "reminder_days",
            "pause_until",
        }
        if not changes or not changes.keys() <= allowed:
            raise UserError("Неизвестная настройка.")
        if "english_level" in changes and changes["english_level"] not in {"A1", "A2", "B1", "B2"}:
            raise UserError("Выберите уровень A1, A2, B1 или B2.")
        if "session_size" in changes and changes["session_size"] not in {3, 5, 10}:
            raise UserError("Выберите 3, 5 или 10 карточек.")
        for field in ("auto_pronunciation", "reminder_enabled"):
            if field in changes and not isinstance(changes[field], bool):
                raise UserError("Неверное значение настройки.")
        if "reminder_days" in changes:
            days = changes["reminder_days"]
            if (
                not isinstance(days, list)
                or not days
                or any(type(x) is not int or not 1 <= x <= 7 for x in days)
            ):
                raise UserError("Выберите дни недели от 1 до 7.")
            changes = {**changes, "reminder_days": sorted(set(days))}
        if "timezone" in changes:
            try:
                ZoneInfo(changes["timezone"])
            except (ZoneInfoNotFoundError, ValueError, TypeError):
                raise UserError(
                    "Укажите существующий часовой пояс IANA, например Europe/Samara."
                ) from None
        if "reminder_time" in changes and (
            not isinstance(changes["reminder_time"], time) or changes["reminder_time"].tzinfo
        ):
            raise UserError("Укажите местное время в формате ЧЧ:ММ.")
        if (
            "pause_until" in changes
            and changes["pause_until"] is not None
            and type(changes["pause_until"]) is not date
        ):
            raise UserError("Неверная дата окончания паузы.")
        async with self.sessions.begin() as s:
            obj = await s.get(UserSettings, user_id, with_for_update=True)
            if not obj:
                raise UserError("Отправьте /start для начала работы.")
            for k, v in changes.items():
                setattr(obj, k, v)
            await s.flush()
            return settings_dict(obj)

    async def statistics(self, user_id, now: datetime) -> dict:
        settings = await self.get_settings(user_id)
        zone = ZoneInfo(settings["timezone"])
        today = now.astimezone(zone).date()
        begin = datetime.combine(today - timedelta(days=6), time.min, zone).astimezone(UTC)
        end = datetime.combine(today + timedelta(days=1), time.min, zone).astimezone(UTC)
        async with self.sessions() as s:
            rows = await s.execute(
                select(ReviewProgress.stage, ReviewProgress.reviewed_once, func.count())
                .join(Card)
                .where(Card.user_id == user_id)
                .group_by(ReviewProgress.stage, ReviewProgress.reviewed_once)
            )
            counts = {"new": 0, "learning": 0, "mastered": 0}
            for stage, reviewed, count in rows:
                counts[card_status(stage, reviewed)] += count
            counts["reviews"] = await s.scalar(
                select(func.count())
                .select_from(ReviewHistory)
                .join(Card)
                .where(
                    Card.user_id == user_id,
                    ReviewHistory.reviewed_at >= begin,
                    ReviewHistory.reviewed_at < end,
                )
            )
            return counts

    async def reminder_candidates(self):
        async with self.sessions() as s:
            rows = await s.execute(
                select(UserSettings, User.telegram_user_id)
                .join(User)
                .where(UserSettings.reminder_enabled.is_(True))
            )
            return [(settings_dict(setting), telegram_id) for setting, telegram_id in rows]

    async def claim_reminder(self, user_id: int, local_date: date, now: datetime) -> bool:
        # Lock and re-check all settings inside the same transaction as the claim.
        async with self.sessions.begin() as s:
            settings = await s.get(UserSettings, user_id, with_for_update=True)
            if not settings:
                return False
            local = now.astimezone(ZoneInfo(settings.timezone))
            if (
                not settings.reminder_enabled
                or local.date() != local_date
                or local.isoweekday() not in settings.reminder_days
                or (settings.pause_until and local.date() < settings.pause_until)
                or settings.last_reminder_date == local.date()
                or local.hour != settings.reminder_time.hour
                or local.minute != settings.reminder_time.minute
            ):
                return False
            due = await s.scalar(
                select(Card.id)
                .join(ReviewProgress)
                .where(Card.user_id == user_id, ReviewProgress.next_review_at <= now)
                .limit(1)
            )
            if due is None:
                return False
            settings.last_reminder_date = local_date
            return True

    async def get_audio(self, user_id, card_id, target, cache_key):
        async with self.sessions() as s:
            await self._owned(s, user_id, card_id)
            row = await s.scalar(
                select(AudioCache).where(
                    AudioCache.card_id == card_id,
                    AudioCache.audio_type == target,
                    AudioCache.cache_key == cache_key,
                )
            )
            return row.file_path if row else None

    async def save_audio(
        self, user_id, card_id, target, text_value, path, expected_revision, cache_key=None
    ):
        cache_key = cache_key or text_value
        async with self.sessions.begin() as s:
            card, _ = await self._owned(s, user_id, card_id, True)
            if card.revision != expected_revision:
                raise StaleAction()
            await s.execute(
                insert(AudioCache, s)
                .values(
                    card_id=card_id,
                    audio_type=target,
                    text_value=text_value,
                    cache_key=cache_key,
                    file_path=str(path),
                )
                .on_conflict_do_update(
                    index_elements=[AudioCache.card_id, AudioCache.audio_type],
                    set_={"text_value": text_value, "cache_key": cache_key, "file_path": str(path)},
                )
            )
