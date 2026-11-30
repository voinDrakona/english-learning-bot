import os
import uuid

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from english_bot.db import Base
from english_bot.domain import CardDraft, Tokens
from english_bot.repository import Repository


@pytest.fixture(params=["sqlite", "postgres"])
async def repo(request, tmp_path):
    schema = None
    if request.param == "postgres":
        url = os.getenv("TEST_DATABASE_URL")
        if not url:
            pytest.skip(
                "TEST_DATABASE_URL is not configured; PostgreSQL concurrency requires CI/local server"
            )
        parsed = make_url(url)
        if not parsed.database.endswith("_test"):
            pytest.fail(
                "TEST_DATABASE_URL database name MUST end with _test; production databases are forbidden"
            )
        schema = "case_" + uuid.uuid4().hex
        admin = create_async_engine(url, hide_parameters=True)
        async with admin.begin() as c:
            await c.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(
            url, hide_parameters=True, connect_args={"server_settings": {"search_path": schema}}
        )
    else:
        engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "test.sqlite"))

        @event.listens_for(engine.sync_engine, "connect")
        def fk(dbapi, _):
            dbapi.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    repository = Repository(
        async_sessionmaker(engine, expire_on_commit=False), Tokens(b"tests-only-secret")
    )
    repository.test_backend = request.param
    try:
        yield repository
    finally:
        await engine.dispose()
        if schema:
            async with admin.begin() as c:
                await c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


@pytest.fixture
def draft():
    return CardDraft(
        expression="bank",
        translation_ru="банк",
        part_of_speech="noun",
        example_en="The bank is near my house.",
        example_ru="Банк находится рядом с моим домом.",
        explanation="Здесь bank — финансовое учреждение.",
        example_level="A2",
        example_answer="bank",
    )


@pytest.fixture
async def owned(repo, draft):
    user = await repo.get_or_create_user(1001)
    card = (await repo.insert_card(user, draft))[0]
    return user, card
