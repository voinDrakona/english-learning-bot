import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from english_bot.config import Settings
from english_bot.db import Movie
from english_bot.domain import UserError
from english_bot.services.importer import Collection, audit_collection, import_collection
from english_bot.services.processes import inside, run_process
from english_bot.services.scenes import SceneService, clip_bounds
from english_bot.services.speech import SpeechService, speech_text


def test_clip_contains_full_subtitle():
    for start, end, duration in [
        (0, 1000, 10),
        (9000, 10000, 10),
        (2000, 29000, 40),
        (0, 30000, 30),
    ]:
        left, length = clip_bounds(start, end, duration)
        assert 5 <= length <= 30
        assert left <= start / 1000 and left + length >= end / 1000
        assert left + length <= duration
    with pytest.raises(UserError):
        clip_bounds(0, 31000, 100)


def test_path_escape_rejected(tmp_path):
    with pytest.raises(UserError):
        inside(tmp_path, tmp_path / ".." / "private.mp4")


def test_context_specific_speech(draft):
    past = draft.model_copy(
        update={
            "expression": "read",
            "example_en": "I read this book yesterday.",
            "pronunciation_hint": "read_past",
        }
    )
    present = past.model_copy(update={"pronunciation_hint": "read_present"})
    assert speech_text(past, "word") != speech_text(present, "word")
    assert "ɹˈɛd" in speech_text(past, "example")
    noun = draft.model_copy(update={"expression": "record", "pronunciation_hint": "record_noun"})
    verb = noun.model_copy(update={"pronunciation_hint": "record_verb"})
    assert speech_text(noun, "word") != speech_text(verb, "word")
    with pytest.raises(UserError):
        speech_text(draft.model_copy(update={"expression": "lead"}), "word")


async def test_subprocess_timeout_reaps_child():
    with pytest.raises(UserError):
        await run_process(sys.executable, "-c", "import time;time.sleep(5)", timeout=0.02)


async def test_missing_speech_model_keeps_card(repo, owned, tmp_path):
    user, original = owned
    service = SpeechService(
        repo, Settings(_env_file=None, data_dir=tmp_path, piper_model=tmp_path / "missing.onnx")
    )
    with pytest.raises(UserError):
        await service.get_pronunciation(user, original.id, "word")
    assert await repo.get_card(user, original.id) == original


@pytest.mark.media
async def test_real_ffmpeg_extract_and_idempotent_import(repo, tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    source = media / "test.mp4"
    await run_process(
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=320x240:r=12",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440",
        "-t",
        "10",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        str(source),
    )
    manifest = {
        "movies": [
            {
                "title": "Synthetic test fixture — not a movie scene",
                "file_name": "test.mp4",
                "subtitles": [
                    {
                        "start_time_ms": 1000,
                        "end_time_ms": 3000,
                        "text_en": "I will look after my brother.",
                        "text_ru": "Я присмотрю за братом.",
                        "expressions": [{"expression": "look after", "surface": "look after"}],
                    }
                ],
            }
        ]
    }
    file = tmp_path / "collection.json"
    file.write_text(json.dumps(manifest))
    assert await import_collection(repo.sessions, tmp_path, file) == 1
    assert await import_collection(repo.sessions, tmp_path, file) == 0
    assert (await audit_collection(repo.sessions, tmp_path))["ready"]
    async with repo.sessions() as session:
        assert await session.scalar(select(Movie.file_name)) == "test.mp4"
    service = SceneService(repo.sessions, Settings(_env_file=None, data_dir=tmp_path))
    scene = await service.find_scene("LOOK AFTER")
    assert scene and scene["text_en"] == manifest["movies"][0]["subtitles"][0]["text_en"]
    assert await service.find_scene("look") is None
    assert await service.find_scene("art") is None
    clip = await service.extract_clip(scene["movie_path"], scene["start_ms"], scene["end_ms"])
    assert clip == await service.extract_clip(
        scene["movie_path"], scene["start_ms"], scene["end_ms"]
    )
    info = json.loads(
        await run_process(
            "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(clip)
        )
    )
    assert 5 <= float(info["format"]["duration"]) <= 5.2
    manifest["movies"][0]["subtitles"][0]["expressions"][0]["surface"] = "art"
    with pytest.raises(ValidationError):
        Collection.model_validate(manifest)
    relocated = tmp_path / "relocated"
    relocated.mkdir()
    media.rename(relocated / "media")
    restored = SceneService(repo.sessions, Settings(_env_file=None, data_dir=relocated))
    restored_scene = await restored.find_scene("look after")
    assert restored_scene["movie_path"] == relocated / "media" / "test.mp4"
    assert (await audit_collection(repo.sessions, relocated))["ready"]
    report = await audit_collection(repo.sessions, tmp_path)
    assert report["missing_movies"] == 1 and not report["ready"]


async def test_tts_wait_timeout_does_not_kill_other_worker(tmp_path, draft):
    config = Settings(
        _env_file=None, data_dir=tmp_path, piper_model=tmp_path / "model.onnx", tts_timeout=0.02
    )
    config.piper_model.touch()
    repo = AsyncMock()
    repo.get_card.return_value = draft.model_copy(update={"id": 1, "revision": 1})
    repo.get_audio.return_value = None
    service = SpeechService(repo, config)
    worker = AsyncMock()
    worker.returncode = None
    service.worker = worker
    async with service.lock:
        with pytest.raises(UserError):
            await service.get_pronunciation(1, 1, "word")
    worker.kill.assert_not_called()


@pytest.mark.tts
async def test_real_local_piper_voice(repo, tmp_path, draft):
    import os
    from time import perf_counter

    model = Path("data/voices/en_US-lessac-medium.onnx").resolve()
    if not os.getenv("RUN_LOCAL_TTS") or not model.exists():
        pytest.skip("Explicit RUN_LOCAL_TTS=1 and installed model required")
    user = await repo.get_or_create_user(1122)
    service = SpeechService(repo, Settings(_env_file=None, data_dir=tmp_path, piper_model=model))
    samples = [
        ("read", "читать", "I read a book every day.", "read_present"),
        ("read", "прочитал", "I read this book yesterday.", "read_past"),
        ("record", "запись", "This record is very old now.", "record_noun"),
        ("record", "записывать", "We record a new song today.", "record_verb"),
    ]
    try:
        assert await service.warmup()
        outputs = []
        for expression, translation, example, hint in samples:
            material = draft.model_copy(
                update={
                    "expression": expression,
                    "translation_ru": translation,
                    "example_en": example,
                    "example_answer": expression,
                    "pronunciation_hint": hint,
                }
            )
            card = (await repo.insert_card(user, material))[0]
            for target in ("word", "example"):
                path = await service.get_pronunciation(user, card.id, target)
                info = json.loads(
                    await run_process(
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_name:format=duration",
                        "-of",
                        "json",
                        str(path),
                    )
                )
                assert info["streams"][0]["codec_name"] == "opus"
                assert float(info["format"]["duration"]) > 0.2
                start = perf_counter()
                assert await service.get_pronunciation(user, card.id, target) == path
                assert perf_counter() - start < 2
                outputs.append(path)
        assert len(set(outputs)) == 8
    finally:
        await service.close()
