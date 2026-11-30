import asyncio
import json

import httpx
import pytest

from english_bot.config import Settings
from english_bot.domain import UserError
from english_bot.services.llm import LLMClient


def client_with(handler, timeout=1):
    config = Settings(_env_file=None, llm_api_key="test-secret", llm_timeout=timeout)
    return LLMClient(config, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_only_required_information_sent(draft):
    requests = []

    async def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": draft.model_dump_json()}}
                ]
            },
        )

    client = client_with(handler)
    try:
        assert await client.prepare_card("bank", "A2") == draft
        payload = json.loads(requests[0]["messages"][1]["content"])
        assert set(payload) == {"expression", "level", "output_schema"}
        assert "test-secret" not in json.dumps(requests)
    finally:
        await client.close()


@pytest.mark.parametrize(
    "body",
    [
        {"choices": []},
        {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": "not json"}}]},
        {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]},
    ],
)
async def test_bad_json_does_not_escape(body):
    client = client_with(lambda _: httpx.Response(200, json=body))
    try:
        with pytest.raises(UserError) as err:
            await client.prepare_card("bank", "A2")
        assert "test-secret" not in str(err.value)
    finally:
        await client.close()


async def test_total_deadline():
    async def handler(_):
        await asyncio.sleep(1)
        return httpx.Response(500)

    client = client_with(handler, timeout=0.02)
    try:
        with pytest.raises(UserError):
            await client.prepare_card("bank", "A2")
    finally:
        await client.close()


async def test_wrong_level_and_translation_rejected(draft):
    client = client_with(
        lambda _: httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": draft.model_dump_json()}}
                ]
            },
        )
    )
    try:
        with pytest.raises(UserError):
            await client.prepare_card("bank", "B2")
        with pytest.raises(UserError):
            await client.prepare_card("bank", "A2", requested_translation="берег")
    finally:
        await client.close()


def card_response(material):
    return httpx.Response(
        200,
        json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(material)}}]},
    )


@pytest.mark.parametrize(
    "expression,example,answer,expected",
    [
        ("bank", "I need to go to the bank today.", "go to the bank", "bank"),
        (
            "look after",
            "She looked after her little brother.",
            "looked after her little brother",
            "looked after",
        ),
        ("child", "The children play in the park.", "The children", "children"),
    ],
)
async def test_overlong_gap_answer_uses_only_the_studied_expression(
    draft, expression, example, answer, expected
):
    material = {
        **draft.model_dump(),
        "expression": expression,
        "example_en": example,
        "example_answer": answer,
    }
    client = client_with(lambda _: card_response(material))
    try:
        card = await client.prepare_card(expression, "A2")
        assert card.example_answer == expected
        assert card.gap_text == example.replace(expected, "_____", 1)
        assert card.example_en == example
        assert material["example_answer"] == answer
    finally:
        await client.close()


@pytest.mark.parametrize(
    "material_changes",
    [
        {"example_answer": "house"},
        {"example_en": "The bank owns several banks nearby.", "example_answer": "bank and banks"},
        {
            "expression": "look after",
            "example_en": "I look, after some thought, outside.",
            "example_answer": "look after some thought",
        },
    ],
)
async def test_gap_answer_is_not_guessed_when_unrelated_or_ambiguous(draft, material_changes):
    material = {**draft.model_dump(), **material_changes}
    client = client_with(lambda _: card_response(material))
    try:
        with pytest.raises(UserError):
            await client.prepare_card(material["expression"], "A2")
    finally:
        await client.close()


async def test_english_explanation_from_real_provider_response_is_rejected(draft):
    material = {
        **draft.model_dump(),
        "example_en": "I need to go to the bank to deposit my money.",
        "example_ru": "Мне нужно сходить в банк, чтобы положить деньги на счет.",
        "explanation": "A bank is a financial institution where you can keep money.",
        "example_answer": "go to the bank",
    }
    client = client_with(lambda _: card_response(material))
    try:
        with pytest.raises(UserError):
            await client.prepare_card("bank", "A2")
    finally:
        await client.close()


async def test_missing_gap_answer_is_not_filled_in(draft):
    material = draft.model_dump(exclude={"example_answer"})
    client = client_with(lambda _: card_response(material))
    try:
        with pytest.raises(UserError):
            await client.prepare_card("bank", "A2")
    finally:
        await client.close()


async def test_cloudru_wire_contract(draft):
    seen = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": draft.model_dump_json()}}
                ]
            },
        )

    client = client_with(handler)
    try:
        assert await client.prepare_card("bank", "A2") == draft
        request = seen[0]
        assert str(request.url) == "https://foundation-models.api.cloud.ru/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-secret"
        body = json.loads(request.content)
        assert body["model"] == "ai-sage/GigaChat3-10B-A1.8B"
        assert body["max_tokens"] == 2500
        assert body["temperature"] == 0.5 and body["top_p"] == 0.95
        assert body["presence_penalty"] == 0
        assert "response_format" not in body
        assert "test-secret" not in request.content.decode()
        assert len(seen) == 1
    finally:
        await client.close()


async def test_json_mode_can_be_enabled_explicitly(draft):
    seen = []

    async def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": draft.model_dump_json()}}
                ]
            },
        )

    config = Settings(_env_file=None, llm_api_key="test-secret", llm_response_format="json_object")
    client = LLMClient(config, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        await client.prepare_card("bank", "A2")
        assert seen[0]["response_format"] == {"type": "json_object"}
    finally:
        await client.close()


@pytest.mark.parametrize("wrapper", ["{}", "```json\n{}\n```", "```\n{}\n```"])
async def test_complete_fenced_card_is_valid(draft, wrapper):
    content = wrapper.replace("{}", draft.model_dump_json())
    client = client_with(
        lambda _: httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        )
    )
    try:
        assert await client.prepare_card("bank", "A2") == draft
    finally:
        await client.close()


@pytest.mark.parametrize(
    "content",
    [
        "[]",
        "null",
        "42",
        'Explanation: {"expression":"bank"}',
        "```json\n{}\n``` and extra text",
        None,
    ],
)
async def test_non_object_or_extra_text_rejected(content):
    client = client_with(
        lambda _: httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        )
    )
    try:
        with pytest.raises(UserError):
            await client.prepare_card("bank", "A2")
    finally:
        await client.close()


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 429, 500])
async def test_cloudru_errors_do_not_leak_response_or_retry(status):
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(status, text="test-secret internal-provider-diagnostics")

    client = client_with(handler)
    try:
        with pytest.raises(UserError) as err:
            await client.prepare_card("bank", "A2")
        assert "test-secret" not in str(err.value)
        assert "internal-provider-diagnostics" not in str(err.value)
        assert "Прежние данные сохранены" in str(err.value)
        assert len(calls) == 1
    finally:
        await client.close()


@pytest.mark.parametrize(
    "options,expected",
    [
        (["берег", "банк", " БАНК "], ["банк"]),
        (["БЕРЕГ", "банк", "крен"], ["банк", "крен"]),
    ],
)
async def test_translation_options_exclude_current_meaning_and_normalized_duplicates(
    options, expected
):
    seen = []

    async def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"options": options})},
                    }
                ]
            },
        )

    client = client_with(handler)
    try:
        assert (
            await client.get_translation_options("bank", "A2", current_translation="берег")
            == expected
        )
        assert len(seen) == 1
        payload = json.loads(seen[0]["messages"][1]["content"])
        assert payload == {"expression": "bank", "level": "A2", "current_translation": "берег"}
        assert "previous_example" not in payload and "output_schema" not in payload
    finally:
        await client.close()


@pytest.mark.parametrize("options", [[], [" БЕРЕГ "]])
async def test_no_other_meanings_explains_manual_translation_without_retry(options):
    calls = []

    async def handler(request):
        calls.append(request)
        return card_response({"options": options})

    client = client_with(handler)
    try:
        with pytest.raises(UserError, match="Сервис не предложил других значений") as err:
            await client.get_translation_options("bank", "A2", current_translation="берег")
        assert "Изменить перевод" in str(err.value)
        assert "Прежняя карточка сохранена" in str(err.value)
        assert len(calls) == 1
    finally:
        await client.close()


@pytest.mark.parametrize("options", [None, {}, [""], [1], ["bank"], ["б" * 201], ["банк"] * 4])
async def test_invalid_translation_options_are_rejected(options):
    client = client_with(lambda _: card_response({"options": options}))
    try:
        with pytest.raises(UserError, match="Не удалось получить варианты перевода"):
            await client.get_translation_options("bank", "A2", current_translation="берег")
    finally:
        await client.close()
