"""Prepare complete movie subtitles for the existing transactional importer."""

import re
from dataclasses import dataclass
from html import unescape
from pathlib import Path

from pydantic import ValidationError

from english_bot.domain import IRREGULAR, WORDS, UserError
from english_bot.media import movie_path
from english_bot.services.importer import (
    Collection,
    IndexedExpression,
    MovieEntry,
    SceneEntry,
    import_entries,
)

TIMING = re.compile(
    r"^(\d{1,3}):([0-5]\d):([0-5]\d)[,.](\d{3})\s*-->\s*"
    r"(\d{1,3}):([0-5]\d):([0-5]\d)[,.](\d{3})(?:\s+.*)?$"
)
ABBREVIATIONS = {"mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "etc."}


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


def clean_subtitle(text: str) -> str:
    text = unescape(re.sub(r"</?[A-Za-z][^>]*>", "", text))
    text = re.sub(r"\{[^}]*\}|\[[^\]]*\]", "", text)
    text = re.sub(r"(?m)^\s*[-–—]\s*", "", text)
    return " ".join(text.split())


def read_srt(path: Path) -> list[Cue]:
    if not path.is_file():
        raise UserError(f"Не найден файл субтитров: {path.name}")
    if path.stat().st_size > 25 * 1024 * 1024:
        raise UserError("Файл субтитров слишком большой (максимум 25 МБ).")
    content = path.read_bytes()
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = content.decode("cp1251")
        except UnicodeDecodeError:
            raise UserError("Сохраните субтитры в кодировке UTF-8.") from None
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    cues = []
    for number, block in enumerate(re.split(r"\n\s*\n", text), 1):
        lines = block.splitlines()
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        match = TIMING.fullmatch(lines[0].strip()) if lines else None
        if not match:
            raise UserError(f"Некорректный формат SRT: блок {number} файла {path.name}.")
        h, m, s, ms, eh, em, es, ems = map(int, match.groups())
        start = ((h * 60 + m) * 60 + s) * 1000 + ms
        end = ((eh * 60 + em) * 60 + es) * 1000 + ems
        if end <= start:
            raise UserError(f"Неверный интервал в блоке {number} файла {path.name}.")
        value = clean_subtitle("\n".join(lines[1:]))
        if value:
            cues.append(Cue(start, end, value))
    if not cues:
        raise UserError(f"В файле {path.name} нет текстовых реплик.")
    return sorted(cues, key=lambda cue: (cue.start_ms, cue.end_ms))


def sentence_finished(text: str) -> bool:
    ending = text.rstrip("\"'’”)]")
    if ending.endswith("...") or not ending:
        return False
    return ending.split()[-1].lower() not in ABBREVIATIONS and ending.endswith((".", "!", "?"))


def group_cues(cues: list[Cue], pause_ms: int = 1500) -> list[Cue]:
    if not 0 <= pause_ms <= 10000:
        raise UserError("Порог паузы должен быть от 0 до 10000 миллисекунд.")
    groups = []
    current = None
    for cue in cues:
        if not WORDS.search(cue.text):
            continue
        if cue.end_ms - cue.start_ms > 30000:
            raise UserError("В SRT есть реплика длиннее 30 секунд. Разделите её по смыслу.")
        if current and (
            sentence_finished(current.text)
            or cue.start_ms - current.end_ms > pause_ms
            or cue.end_ms - current.start_ms > 30000
        ):
            groups.append(current)
            current = None
        current = (
            Cue(current.start_ms, max(current.end_ms, cue.end_ms), current.text + " " + cue.text)
            if current
            else cue
        )
    if current:
        groups.append(current)
    if not groups:
        raise UserError("В английских субтитрах нет реплик с английскими словами.")
    return groups


def prepare_movie(
    data_dir: Path,
    file_name: str,
    title: str,
    subtitles_en: Path | None = None,
    subtitles_ru: Path | None = None,
    pause_ms: int = 1500,
) -> MovieEntry:
    video = movie_path(data_dir, file_name)
    english = read_srt(subtitles_en or video.with_name(video.stem + ".en.srt"))
    russian = read_srt(subtitles_ru or video.with_name(video.stem + ".ru.srt"))
    groups = group_cues(english, pause_ms)
    entries = []
    cursor = 0
    for group in groups:
        while cursor < len(russian) and russian[cursor].end_ms <= group.start_ms:
            cursor += 1
        translation = []
        index = cursor
        while index < len(russian) and russian[index].start_ms < group.end_ms:
            cue = russian[index]
            if cue.end_ms > group.start_ms:
                translation.append(cue.text)
            index += 1
        if not translation:
            raise UserError(
                f"Нет русского перевода для реплики с {group.start_ms / 1000:g} с. "
                "Проверьте, что оба SRT относятся к одной версии фильма и совпадают по времени."
            )
        expressions = {}
        for word in WORDS.findall(group.text):
            expression = IRREGULAR.get(word.lower(), word.lower())
            expressions.setdefault(
                expression, IndexedExpression(expression=expression, surface=word)
            )
        try:
            entries.append(
                SceneEntry(
                    start_time_ms=group.start_ms,
                    end_time_ms=group.end_ms,
                    text_en=group.text,
                    text_ru=" ".join(translation),
                    expressions=list(expressions.values()),
                )
            )
        except (ValidationError, ValueError):
            raise UserError(
                f"Реплика с {group.start_ms / 1000:g} с превышает ограничения импорта. "
                "Проверьте текст и границы этой реплики в SRT."
            ) from None
    try:
        return MovieEntry(title=title, file_name=file_name, subtitles=entries)
    except ValidationError:
        raise UserError("Укажите название фильма длиной 1–255 символов и имя видеофайла.") from None


async def import_movie(sessions, data_dir: Path, **options):
    movie = prepare_movie(data_dir, **options)
    return await import_entries(sessions, data_dir, Collection(movies=[movie]))
