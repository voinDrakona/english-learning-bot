import asyncio
import hashlib
import json
from pathlib import Path

from sqlalchemy import select

from english_bot.db import Movie, Subtitle, SubtitleExpression
from english_bot.domain import WORDS, UserError, expression_stems, related_surface
from english_bot.media import MOVIES_FOLDER, movie_path
from english_bot.services.processes import inside, run_process


def clip_bounds(start_ms: int, end_ms: int, duration: float) -> tuple[float, float]:
    start, end = start_ms / 1000, end_ms / 1000
    if start < 0 or end <= start or end > duration + 0.05 or end - start > 30 or duration < 5:
        raise UserError("Для этой реплики нельзя подготовить сцену длиной 5–30 секунд.")
    length = min(30.0, max(5.0, end - start + 1.0))
    left = max(0.0, start - (length - (end - start)) / 2)
    if left + length > duration:
        left = max(0.0, duration - length)
    return left, length


def contains_expression(expression: str, text: str) -> bool:
    size = len(WORDS.findall(expression))
    if not size:
        return False
    words = list(WORDS.finditer(text))
    for index in range(len(words) - size + 1):
        window = words[index : index + size]
        if any(
            not text[a.end() : b.start()].isspace()
            for a, b in zip(window, window[1:], strict=False)
        ):
            continue
        if related_surface(expression, text[window[0].start() : window[-1].end()]):
            return True
    return False


def audio_map(metadata: dict) -> str:
    streams = [
        stream
        for stream in metadata.get("streams", [])
        if stream.get("codec_type") == "audio" and isinstance(stream.get("index"), int)
    ]
    for stream in streams:
        language = str(stream.get("tags", {}).get("language", "")).lower()
        if language in {"eng", "en", "english"} or language.startswith("en-"):
            return f"0:{stream['index']}"
    return f"0:{streams[0]['index']}" if streams else "0:a:0?"


class SceneService:
    def __init__(self, sessions, config):
        self.sessions, self.config = sessions, config
        self.root = config.data_dir.resolve() / MOVIES_FOLDER
        self.folder = config.data_dir.resolve() / "clips"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = asyncio.Lock()
        self.expression_index = None

    async def find_scene(self, expression):
        async with self.sessions() as s:
            # Administrative imports run while the bot is stopped; rebuild once on startup.
            if self.expression_index is None:
                index = {}
                for value in await s.scalars(select(SubtitleExpression.expression).distinct()):
                    index.setdefault(expression_stems(value), []).append(value)
                self.expression_index = index
            stems = expression_stems(expression)
            matching = set(self.expression_index.get(stems, []))
            if len(stems) > 1:
                matching.update(self.expression_index.get(stems[:1], []))
            if not matching:
                return None
            rows = (
                await s.execute(
                    select(Subtitle, Movie)
                    .join(Movie)
                    .join(SubtitleExpression)
                    .where(
                        SubtitleExpression.expression.in_(matching),
                        Subtitle.end_time_ms - Subtitle.start_time_ms <= 30000,
                    )
                    .distinct()
                    .order_by(Subtitle.id)
                )
            ).all()
            # Skip unavailable assets instead of pretending a scene exists.
            for subtitle, movie in rows:
                if not contains_expression(expression, subtitle.text_en):
                    continue
                path = movie_path(self.config.data_dir, movie.file_name)
                if path.is_file():
                    return {
                        "title": movie.title,
                        "text_en": subtitle.text_en,
                        "text_ru": subtitle.text_ru,
                        "movie_path": path,
                        "start_ms": subtitle.start_time_ms,
                        "end_ms": subtitle.end_time_ms,
                    }
        return None

    async def extract_clip(self, movie_path, start_ms, end_ms):
        path = inside(self.root, Path(movie_path))
        if not path.is_file():
            raise UserError("Видеофайл сцены сейчас недоступен.")
        try:
            async with asyncio.timeout(self.config.media_timeout):
                async with self.lock:
                    stat = path.stat()
                    key = hashlib.sha256(
                        f"{path}:{stat.st_mtime_ns}:{stat.st_size}:{start_ms}:{end_ms}:v2".encode()
                    ).hexdigest()
                    output = self.folder / f"{key}.mp4"
                    if output.is_file():
                        return output
                    metadata = json.loads(
                        await run_process(
                            "ffprobe",
                            "-v",
                            "error",
                            "-show_entries",
                            "format=duration:stream=index,codec_type:stream_tags=language",
                            "-of",
                            "json",
                            str(path),
                            timeout=4,
                        )
                    )
                    left, length = clip_bounds(
                        start_ms, end_ms, float(metadata["format"]["duration"])
                    )
                    tmp = output.with_suffix(".tmp.mp4")
                    try:
                        await run_process(
                            "ffmpeg",
                            "-nostdin",
                            "-y",
                            "-loglevel",
                            "error",
                            "-ss",
                            str(left),
                            "-i",
                            str(path),
                            "-t",
                            str(length),
                            "-map",
                            "0:v:0",
                            "-map",
                            audio_map(metadata),
                            "-vf",
                            "scale=w='min(854,iw)':h=-2",
                            "-c:v",
                            "libx264",
                            "-preset",
                            "veryfast",
                            "-pix_fmt",
                            "yuv420p",
                            "-crf",
                            "25",
                            "-c:a",
                            "aac",
                            "-b:a",
                            "96k",
                            "-movflags",
                            "+faststart",
                            str(tmp),
                            timeout=self.config.media_timeout,
                        )
                        if tmp.stat().st_size > 49 * 1024 * 1024:
                            raise UserError(
                                "Сцена слишком велика для отправки. Выберите другую карточку."
                            )
                        tmp.replace(output)
                        return output
                    finally:
                        tmp.unlink(missing_ok=True)
        except (TimeoutError, ValueError, KeyError):
            raise UserError("Не удалось подготовить сцену. Попробуйте позже.") from None
