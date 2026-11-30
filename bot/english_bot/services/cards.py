from english_bot.domain import expression_input


class CardService:
    def __init__(self, repository, llm):
        self.repo, self.llm = repository, llm

    async def create_or_open_card(self, user_id, expression):
        expression = expression_input(expression)
        cards = await self.repo.find_cards(user_id, expression)
        if cards:
            return cards
        settings = await self.repo.get_settings(user_id)
        draft = await self.llm.prepare_card(expression, settings["english_level"])
        # For a context-free request the model must preserve the requested expression.
        from english_bot.domain import UserError, normalize

        if normalize(draft.expression) != normalize(expression):
            raise UserError("Сервис изменил исходное выражение. Попробуйте отправить его ещё раз.")
        return await self.repo.insert_card(user_id, draft, initial=True)

    async def prepare_change(self, user_id, card_id, token, *, translation=None, context=None):
        card = await self.repo.get_card(user_id, card_id)
        self.repo.tokens.check(token, "change", user_id, card)
        settings = await self.repo.get_settings(user_id)
        return await self.llm.prepare_card(
            card.expression,
            settings["english_level"],
            requested_translation=translation,
            context_en=context,
        )

    async def regenerate_example(self, user_id, card_id):
        card = await self.repo.get_card(user_id, card_id)
        settings = await self.repo.get_settings(user_id)
        draft = await self.llm.prepare_card(
            card.expression,
            settings["english_level"],
            requested_translation=card.translation_ru,
            previous_example=card.example_en,
            fixed_part_of_speech=card.part_of_speech,
            fixed_pronunciation=card.pronunciation_hint,
        )
        return await self.repo.update_example(user_id, card_id, draft, card.revision)
