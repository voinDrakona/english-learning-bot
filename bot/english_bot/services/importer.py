import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, select

from english_bot.db import Movie, Subtitle, SubtitleExpression
from english_bot.domain import (
    UserError,
    expression_input,
    normalize,
    phrase_pattern,
    related_surface,
)
from english_bot.media import movie_file_name, movie_path
from english_bot.services.processes import run_process


class IndexedExpression(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expression: str = Field(min_length=1, max_length=100)
    surface: str = Field(min_length=1, max_length=100)


class SceneEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    start_time_ms: int = Field(ge=0)
    end_time_ms: int = Field(gt=0)
    text_en: str = Field(min_length=1, max_length=1000)
    text_ru: str = Field(min_length=1, max_length=1000)
    expressions: list[IndexedExpression] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_scene(self):
        if not 0 < self.end_time_ms - self.start_time_ms <= 30000:
            raise ValueError("Subtitle interval must be 1–30000 ms")
        for item in self.expressions:
            expression_input(item.expression)
            if not phrase_pattern(item.surface).search(self.text_en):
                raise ValueError("Indexed surface must occur as whole words in subtitle")
            if not related_surface(item.expression, item.surface):
                raise ValueError("Indexed surface must be a form of the complete expression")
        return self


class MovieEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=255)
    file_name: str = Field(min_length=1, max_length=255)
    subtitles: list[SceneEntry] = Field(min_length=1, max_length=100000)

    @field_validator("file_name")
    @classmethod
    def valid_file_name(cls, value):
        return movie_file_name(value)


class Collection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    movies: list[MovieEntry] = Field(min_length=1, max_length=1000)


async def import_collection(sessions, data_dir: Path, manifest: Path):
    if manifest.stat().st_size > 25 * 1024 * 1024:
        raise UserError("Манифест слишком большой (максимум 25 МБ).")
    collection = Collection.model_validate_json(manifest.read_text(encoding="utf-8"))
    return await import_entries(sessions, data_dir, collection)


async def import_entries(sessions, data_dir: Path, collection: Collection):
    checked = []
    for movie in collection.movies:
        path = movie_path(data_dir, movie.file_name)
        if not path.is_file():
            raise UserError("Файл фильма из манифеста не найден в data/media.")
        metadata = json.loads(
            await run_process(
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
                timeout=5,
            )
        )
        duration = float(metadata["format"]["duration"])
        if duration < 5 or any(x.end_time_ms > duration * 1000 + 50 for x in movie.subtitles):
            raise UserError("Тайм-коды выходят за границы видео либо видео короче 5 секунд.")
        checked.append(movie)
    added = 0
    async with sessions.begin() as s:
        for entry in checked:
            movie = await s.scalar(select(Movie).where(Movie.file_name == entry.file_name))
            if movie is None:
                movie = Movie(title=entry.title, file_name=entry.file_name)
                s.add(movie)
                await s.flush()
            elif movie.title != entry.title:
                raise UserError(
                    "Файл фильма уже импортирован с другим названием. Изменения отменены."
                )
            for scene in entry.subtitles:
                subtitle = await s.scalar(
                    select(Subtitle).where(
                        Subtitle.movie_id == movie.id,
                        Subtitle.start_time_ms == scene.start_time_ms,
                        Subtitle.end_time_ms == scene.end_time_ms,
                    )
                )
                if subtitle is None:
                    subtitle = Subtitle(
                        movie_id=movie.id, **scene.model_dump(exclude={"expressions"})
                    )
                    s.add(subtitle)
                    await s.flush()
                    added += 1
                elif (subtitle.text_en, subtitle.text_ru) != (scene.text_en, scene.text_ru):
                    raise UserError("У существующей реплики другие субтитры. Изменения отменены.")
                existing = set(
                    (
                        await s.scalars(
                            select(SubtitleExpression.expression).where(
                                SubtitleExpression.subtitle_id == subtitle.id
                            )
                        )
                    ).all()
                )
                for item in scene.expressions:
                    key = normalize(item.expression)
                    if key not in existing:
                        s.add(SubtitleExpression(subtitle_id=subtitle.id, expression=key))
                        existing.add(key)
    return added


async def audit_collection(sessions, data_dir: Path):
    async with sessions() as s:
        scenes = await s.scalar(select(func.count()).select_from(Subtitle))
        expressions = await s.scalar(
            select(func.count(func.distinct(SubtitleExpression.expression)))
        )
        movies = list((await s.scalars(select(Movie))).all())
        missing = sum(not movie_path(data_dir, m.file_name).is_file() for m in movies)
        return {
            "scenes": scenes,
            "expressions": expressions,
            "missing_movies": missing,
            "ready": scenes > 0 and expressions > 0 and missing == 0,
        }
