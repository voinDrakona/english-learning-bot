from pathlib import Path

import pytest

from english_bot.config import Settings
from english_bot.domain import UserError
from english_bot.services.importer import audit_collection
from english_bot.services.processes import run_process
from english_bot.services.scenes import SceneService, audio_map, contains_expression
from english_bot.services.subtitles import Cue, group_cues, import_movie, prepare_movie, read_srt

ENGLISH = """1
00:00:01,000 --> 00:00:02,000
She looked

2
00:00:02,100 --> 00:00:03,000
after the children.

3
00:00:05,000 --> 00:00:06,000
We went to the bank.
"""
RUSSIAN = """10
00:00:01,000 --> 00:00:03,000
Она присматривала за детьми.

20
00:00:05,000 --> 00:00:06,000
Мы пошли в банк.
"""


def movie_files(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    (media / "test.en.srt").write_text(ENGLISH, encoding="utf-8")
    (media / "test.ru.srt").write_text(RUSSIAN, encoding="utf-8")
    return media


def test_srt_bom_styles_line_breaks_and_stage_directions(tmp_path):
    path = tmp_path / "subtitles.srt"
    path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n<i>Hello</i>\nworld.\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\n[Music]\n",
        encoding="utf-8-sig",
    )
    assert read_srt(path) == [Cue(1000, 2000, "Hello world.")]


def test_russian_srt_windows_encoding(tmp_path):
    path = tmp_path / "subtitles.srt"
    path.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nПривет.\n".encode("cp1251"))
    assert read_srt(path)[0].text == "Привет."


@pytest.mark.parametrize(
    "timing", ["invalid", "00:00:02,000 --> 00:00:01,000", "00:60:00,000 --> 00:60:01,000"]
)
def test_malformed_subtitles_are_rejected(tmp_path, timing):
    path = tmp_path / "bad.srt"
    path.write_text(f"1\n{timing}\nHello there.\n")
    with pytest.raises(UserError):
        read_srt(path)


def test_missing_subtitle_file_is_explained(tmp_path):
    with pytest.raises(UserError, match="Не найден файл субтитров"):
        read_srt(tmp_path / "missing.en.srt")


def test_sentences_and_pauses_define_replica_boundaries():
    cues = [
        Cue(0, 1000, "I will"),
        Cue(1200, 2000, "look after my brother."),
        Cue(2200, 2500, "Mr."),
        Cue(2600, 3000, "Smith is here."),
        Cue(6000, 6500, "And then"),
        Cue(9000, 10000, "we left."),
    ]
    assert group_cues(cues) == [
        Cue(0, 2000, "I will look after my brother."),
        Cue(2200, 3000, "Mr. Smith is here."),
        Cue(6000, 6500, "And then"),
        Cue(9000, 10000, "we left."),
    ]


def test_merged_replica_is_bounded_by_clip_duration():
    assert len(group_cues([Cue(0, 15000, "We continued"), Cue(15050, 31000, "our journey")])) == 2
    with pytest.raises(UserError, match="длиннее 30 секунд"):
        group_cues([Cue(0, 31000, "A long sentence.")])


def test_complete_srt_is_grouped_translated_and_indexed(tmp_path):
    movie_files(tmp_path)
    movie = prepare_movie(tmp_path, "test.mp4", "Test film")
    assert movie.file_name == "test.mp4" and len(movie.subtitles) == 2
    first = movie.subtitles[0]
    assert (first.start_time_ms, first.end_time_ms) == (1000, 3000)
    assert first.text_en == "She looked after the children."
    assert first.text_ru == "Она присматривала за детьми."
    index = {item.expression: item.surface for item in first.expressions}
    assert index["child"] == "children"
    assert index["looked"] == "looked"


def test_missing_russian_translation_is_not_fabricated(tmp_path):
    media = movie_files(tmp_path)
    (media / "test.ru.srt").write_text(
        "1\n00:00:08,000 --> 00:00:09,000\nДругая реплика.\n", encoding="utf-8"
    )
    with pytest.raises(UserError, match="Нет русского перевода"):
        prepare_movie(tmp_path, "test.mp4", "Test film")


@pytest.mark.parametrize(
    "expression,text,found",
    [
        ("look after", "She looked after the children.", True),
        ("child", "She looked after the children.", True),
        ("go to", "We went to the bank.", True),
        ("art", "We went to a party.", False),
        ("look for", "She looked after the children.", False),
        ("look after", "I look, after some thought, outside.", False),
    ],
)
def test_phrase_search_preserves_word_boundaries(expression, text, found):
    assert contains_expression(expression, text) is found


def test_english_audio_track_is_selected():
    metadata = {
        "streams": [
            {"index": 0, "codec_type": "video"},
            {"index": 1, "codec_type": "audio", "tags": {"language": "rus"}},
            {"index": 2, "codec_type": "audio", "tags": {"language": "eng"}},
        ]
    }
    assert audio_map(metadata) == "0:2"
    assert audio_map({"streams": [{"index": 1, "codec_type": "audio"}]}) == "0:1"
    assert audio_map({}) == "0:a:0?"


@pytest.mark.media
async def test_whole_movie_import_search_and_real_clip(repo, tmp_path):
    media = movie_files(tmp_path)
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
        str(media / "test.mp4"),
    )
    assert (
        await import_movie(repo.sessions, tmp_path, file_name="test.mp4", title="Synthetic test")
        == 2
    )
    assert (
        await import_movie(repo.sessions, tmp_path, file_name="test.mp4", title="Synthetic test")
        == 0
    )
    service = SceneService(repo.sessions, Settings(_env_file=None, data_dir=tmp_path))
    scene = await service.find_scene("look after")
    assert scene["text_en"] == "She looked after the children."
    assert (await service.find_scene("child"))["start_ms"] == 1000
    assert (await service.find_scene("go to"))["start_ms"] == 5000
    assert await service.find_scene("look for") is None
    assert await service.find_scene("art") is None
    clip = await service.extract_clip(scene["movie_path"], scene["start_ms"], scene["end_ms"])
    assert Path(clip).is_file()
    assert (
        await service.extract_clip(scene["movie_path"], scene["start_ms"], scene["end_ms"]) == clip
    )
    assert (await audit_collection(repo.sessions, tmp_path))["ready"]
    for language, value in (("en", "We arrived at the bank."), ("ru", "Мы пришли в банк.")):
        (media / f"test.{language}.srt").write_text(
            f"1\n00:00:11,000 --> 00:00:12,000\n{value}\n", encoding="utf-8"
        )
    with pytest.raises(UserError, match="Тайм-коды выходят за границы"):
        await import_movie(repo.sessions, tmp_path, file_name="test.mp4", title="Synthetic test")
    assert (await audit_collection(repo.sessions, tmp_path))["scenes"] == 2
