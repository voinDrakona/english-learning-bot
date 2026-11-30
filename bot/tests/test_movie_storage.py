import importlib.util
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from english_bot.db import Base, Movie, Subtitle, SubtitleExpression
from english_bot.domain import UserError
from english_bot.media import movie_path
from english_bot.services.importer import MovieEntry


def load_migration(name):
    path = Path(__file__).parents[1] / "migrations" / "versions" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


initial = load_migration("0001_initial")
filenames = load_migration("0002_movie_file_name")


@pytest.fixture
def legacy_connection():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                initial.upgrade()
                yield connection
    finally:
        engine.dispose()


def insert_legacy_movie(connection, movie_id=1, path="/old/data/media/titanic.mkv"):
    connection.execute(
        text("INSERT INTO movies (id, title, file_path) VALUES (:id, :title, :path)"),
        {"id": movie_id, "title": f"Film {movie_id}", "path": path},
    )


def test_media_schema_keeps_times_only_on_replicas():
    assert set(Movie.__table__.columns.keys()) == {"id", "title", "file_name"}
    assert {"start_time_ms", "end_time_ms"} <= set(Subtitle.__table__.columns.keys())
    assert set(SubtitleExpression.__table__.columns.keys()) == {"id", "subtitle_id", "expression"}


def test_movie_file_is_resolved_from_the_current_shared_folder(tmp_path):
    data_dir = tmp_path / "relocated-data"
    source = data_dir / "media" / "titanic.mkv"
    source.parent.mkdir(parents=True)
    source.touch()
    assert movie_path(data_dir, "titanic.mkv") == source


@pytest.mark.parametrize(
    "name",
    ["../movie.mp4", "/tmp/movie.mp4", "folder/movie.mp4", "folder\\movie.mp4", "..", "a\x00.mp4"],
)
def test_directory_or_path_in_movie_name_is_rejected(name, tmp_path):
    with pytest.raises(UserError):
        movie_path(tmp_path, name)


def test_movie_symlink_cannot_escape_the_shared_folder(tmp_path):
    media = tmp_path / "data" / "media"
    media.mkdir(parents=True)
    outside = tmp_path / "outside.mp4"
    outside.touch()
    (media / "movie.mp4").symlink_to(outside)
    with pytest.raises(UserError):
        movie_path(tmp_path / "data", "movie.mp4")


def test_manifest_has_a_file_name_field():
    assert "file_name" in MovieEntry.model_fields
    assert "file_path" not in MovieEntry.model_fields


def test_migration_preserves_movies_replicas_and_word_links(legacy_connection):
    connection = legacy_connection
    insert_legacy_movie(connection)
    connection.execute(
        text("INSERT INTO subtitles VALUES (2, 1, 1000, 3000, 'An English sentence.', 'Перевод.')")
    )
    connection.execute(text("INSERT INTO subtitle_expressions VALUES (3, 2, 'sentence')"))
    filenames.upgrade()
    assert connection.execute(text("SELECT id, title, file_name FROM movies")).one() == (
        1,
        "Film 1",
        "titanic.mkv",
    )
    assert connection.execute(
        text(
            "SELECT m.file_name, s.start_time_ms, s.end_time_ms, e.expression "
            "FROM movies m JOIN subtitles s ON s.movie_id=m.id "
            "JOIN subtitle_expressions e ON e.subtitle_id=s.id"
        )
    ).one() == ("titanic.mkv", 1000, 3000, "sentence")
    assert "file_path" not in {
        column["name"] for column in inspect(connection).get_columns("movies")
    }
    assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_migration_roundtrip_uses_shared_folder(legacy_connection, monkeypatch, tmp_path):
    connection = legacy_connection
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    insert_legacy_movie(connection)
    filenames.upgrade()
    filenames.downgrade()
    assert connection.scalar(text("SELECT file_path FROM movies")) == str(
        tmp_path / "media" / "titanic.mkv"
    )
    filenames.upgrade()
    assert connection.scalar(text("SELECT file_name FROM movies")) == "titanic.mkv"


def test_migration_rejects_colliding_file_names_before_changes(legacy_connection):
    connection = legacy_connection
    first = "/first/movie.mp4"
    second = "/second/movie.mp4"
    insert_legacy_movie(connection, 1, first)
    insert_legacy_movie(connection, 2, second)
    with pytest.raises(RuntimeError, match="совпадают имена"):
        filenames.upgrade()
    assert list(connection.scalars(text("SELECT file_path FROM movies ORDER BY id"))) == [
        first,
        second,
    ]
