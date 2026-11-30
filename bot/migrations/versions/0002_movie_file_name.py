"""Store movie file names in the shared media directory."""

from pathlib import PurePosixPath

import sqlalchemy as sa
from alembic import op

revision = "0002_movie_file_name"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    movies = sa.table("movies", sa.column("id", sa.BigInteger()), sa.column("file_path", sa.Text()))
    rows = connection.execute(sa.select(movies.c.id, movies.c.file_path)).all()
    names = set()
    converted = []
    # Validate every name before changing any records. Existing IDs and foreign keys stay intact.
    for movie_id, old_path in rows:
        name = PurePosixPath(old_path.replace("\\", "/")).name
        if not name or name in {".", ".."} or len(name) > 255 or any(ord(c) < 32 for c in name):
            raise RuntimeError("Исправьте имя видеофайла перед миграцией movies.")
        if name in names:
            raise RuntimeError(
                "У фильмов совпадают имена файлов. Задайте уникальные имена перед миграцией movies."
            )
        names.add(name)
        converted.append((movie_id, name))
    for movie_id, name in converted:
        connection.execute(movies.update().where(movies.c.id == movie_id).values(file_path=name))
    op.alter_column("movies", "file_path", new_column_name="file_name", existing_type=sa.Text())


def downgrade():
    from english_bot.config import Settings

    root = Settings().data_dir.resolve() / "media"
    connection = op.get_bind()
    movies = sa.table("movies", sa.column("id", sa.BigInteger()), sa.column("file_name", sa.Text()))
    for movie_id, name in connection.execute(sa.select(movies.c.id, movies.c.file_name)).all():
        connection.execute(
            movies.update().where(movies.c.id == movie_id).values(file_name=str(root / name))
        )
    op.alter_column("movies", "file_name", new_column_name="file_path", existing_type=sa.Text())
