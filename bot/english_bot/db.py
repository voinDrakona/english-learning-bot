from datetime import UTC, date, datetime, time

from sqlalchemy import (
    ARRAY,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is None:
            raise ValueError("UTC-aware datetime required")
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value


ID = BigInteger().with_variant(Integer, "sqlite")


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    telegram_user_id: Mapped[int] = mapped_column(ID, unique=True)


class UserSettings(Base):
    __tablename__ = "user_settings"
    __table_args__ = (
        CheckConstraint("english_level IN ('A1','A2','B1','B2')", name="settings_level"),
        CheckConstraint("session_size IN (3,5,10)", name="settings_size"),
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    english_level: Mapped[str] = mapped_column(String(2), default="A2")
    session_size: Mapped[int] = mapped_column(SmallInteger, default=5)
    auto_pronunciation: Mapped[bool] = mapped_column(Boolean, default=False)
    reminder_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    reminder_time: Mapped[time] = mapped_column(Time, default=time(19))
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Samara")
    reminder_days: Mapped[list[int]] = mapped_column(
        ARRAY(SmallInteger).with_variant(JSON, "sqlite"), default=lambda: list(range(1, 8))
    )
    pause_until: Mapped[date | None] = mapped_column(Date)
    last_reminder_date: Mapped[date | None] = mapped_column(Date)


class Card(Base):
    __tablename__ = "cards"
    __table_args__ = (
        UniqueConstraint("user_id", "expression_key", "translation_key", name="uq_card_meaning"),
        Index("ix_cards_owner_expression", "user_id", "expression_key"),
        CheckConstraint("revision > 0", name="card_revision"),
        CheckConstraint("example_level IN ('A1','A2','B1','B2')", name="card_level"),
    )
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    expression: Mapped[str] = mapped_column(String(100))
    expression_key: Mapped[str] = mapped_column(String(100))
    translation_ru: Mapped[str] = mapped_column(String(200))
    translation_key: Mapped[str] = mapped_column(String(200))
    part_of_speech: Mapped[str] = mapped_column(String(50))
    example_en: Mapped[str] = mapped_column(Text)
    example_ru: Mapped[str] = mapped_column(Text)
    explanation: Mapped[str] = mapped_column(String(250))
    example_level: Mapped[str] = mapped_column(String(2))
    example_answer: Mapped[str] = mapped_column(String(100))
    pronunciation_hint: Mapped[str] = mapped_column(String(20), default="normal")
    revision: Mapped[int] = mapped_column(Integer, default=1)


class ReviewProgress(Base):
    __tablename__ = "review_progress"
    __table_args__ = (
        CheckConstraint("stage BETWEEN 0 AND 5", name="progress_stage"),
        Index("ix_progress_due", "next_review_at", "card_id"),
    )
    card_id: Mapped[int] = mapped_column(
        ForeignKey("cards.id", ondelete="CASCADE"), primary_key=True
    )
    stage: Mapped[int] = mapped_column(SmallInteger, default=0)
    next_review_at: Mapped[datetime] = mapped_column(UTCDateTime())
    reviewed_once: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ReviewHistory(Base):
    __tablename__ = "review_history"
    __table_args__ = (
        CheckConstraint("grade IN ('remembered','hard','forgot')", name="history_grade"),
        Index("ix_history_card_time", "card_id", "reviewed_at"),
    )
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    card_id: Mapped[int] = mapped_column(ForeignKey("cards.id", ondelete="CASCADE"))
    reviewed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    grade: Mapped[str] = mapped_column(String(20))


class AudioCache(Base):
    __tablename__ = "audio_cache"
    __table_args__ = (
        UniqueConstraint("card_id", "audio_type", name="uq_card_audio"),
        CheckConstraint("audio_type IN ('word','example')", name="audio_type_valid"),
    )
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    card_id: Mapped[int] = mapped_column(ForeignKey("cards.id", ondelete="CASCADE"))
    audio_type: Mapped[str] = mapped_column(String(12))
    text_value: Mapped[str] = mapped_column(Text)
    cache_key: Mapped[str] = mapped_column(String(64))
    file_path: Mapped[str] = mapped_column(Text)


class Movie(Base):
    __tablename__ = "movies"
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    file_name: Mapped[str] = mapped_column(Text, unique=True)


class Subtitle(Base):
    __tablename__ = "subtitles"
    __table_args__ = (
        CheckConstraint(
            "start_time_ms >= 0 AND end_time_ms > start_time_ms", name="subtitle_times"
        ),
        UniqueConstraint("movie_id", "start_time_ms", "end_time_ms", name="uq_subtitle_span"),
    )
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    movie_id: Mapped[int] = mapped_column(ForeignKey("movies.id", ondelete="CASCADE"))
    start_time_ms: Mapped[int] = mapped_column(Integer)
    end_time_ms: Mapped[int] = mapped_column(Integer)
    text_en: Mapped[str] = mapped_column(Text)
    text_ru: Mapped[str] = mapped_column(Text)


class SubtitleExpression(Base):
    __tablename__ = "subtitle_expressions"
    __table_args__ = (
        UniqueConstraint("subtitle_id", "expression", name="uq_subtitle_expression"),
        Index("ix_subtitle_expression", "expression"),
    )
    id: Mapped[int] = mapped_column(ID, primary_key=True)
    subtitle_id: Mapped[int] = mapped_column(ForeignKey("subtitles.id", ondelete="CASCADE"))
    expression: Mapped[str] = mapped_column(String(100))


class ProcessedUpdate(Base):
    """Technical inbox, independent of the nine domain entities."""

    __tablename__ = "processed_updates"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


def database(url: str):
    engine = create_async_engine(
        url,
        echo=False,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_timeout=4,
        connect_args={
            "timeout": 4,
            "command_timeout": 5,
            "server_settings": {"statement_timeout": "5000"},
        },
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)
