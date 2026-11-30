import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from typing import Literal

import snowballstemmer
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Level = Literal["A1", "A2", "B1", "B2"]
Grade = Literal["remembered", "hard", "forgot"]
Status = Literal["new", "learning", "mastered"]
Hint = Literal["normal", "read_present", "read_past", "record_noun", "record_verb"]
WORDS = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*")
STEMMER = snowballstemmer.stemmer("english")
IRREGULAR = {
    "am": "be",
    "is": "be",
    "are": "be",
    "was": "be",
    "were": "be",
    "been": "be",
    "went": "go",
    "gone": "go",
    "did": "do",
    "done": "do",
    "had": "have",
    "got": "get",
    "gotten": "get",
    "made": "make",
    "took": "take",
    "taken": "take",
    "saw": "see",
    "seen": "see",
    "came": "come",
    "bought": "buy",
    "brought": "bring",
    "thought": "think",
    "taught": "teach",
    "caught": "catch",
    "found": "find",
    "felt": "feel",
    "left": "leave",
    "kept": "keep",
    "slept": "sleep",
    "lost": "lose",
    "said": "say",
    "told": "tell",
    "spoke": "speak",
    "spoken": "speak",
    "wrote": "write",
    "written": "write",
    "ate": "eat",
    "eaten": "eat",
    "drank": "drink",
    "drunk": "drink",
    "ran": "run",
    "gave": "give",
    "given": "give",
    "knew": "know",
    "known": "know",
    "grew": "grow",
    "grown": "grow",
    "flew": "fly",
    "flown": "fly",
    "chose": "choose",
    "chosen": "choose",
    "broke": "break",
    "broken": "break",
    "wore": "wear",
    "worn": "wear",
    "met": "meet",
    "paid": "pay",
    "sat": "sit",
    "stood": "stand",
    "understood": "understand",
    "held": "hold",
    "heard": "hear",
    "became": "become",
    "began": "begin",
    "begun": "begin",
    "lay": "lie",
    "lain": "lie",
    "lying": "lie",
    "dying": "die",
    "tying": "tie",
    "children": "child",
    "men": "man",
    "women": "woman",
    "people": "person",
    "feet": "foot",
    "teeth": "tooth",
    "mice": "mouse",
}


def expression_stems(value: str) -> tuple[str, ...]:
    return tuple(
        STEMMER.stemWord(IRREGULAR.get(w.lower(), w.lower())) for w in WORDS.findall(value)
    )


def related_surface(expression: str, surface: str) -> bool:
    return expression_stems(expression) == expression_stems(surface)


class UserError(Exception):
    """Safe, user-facing error. Never include external responses or secrets."""


class StaleAction(UserError):
    def __init__(self):
        super().__init__("Эта кнопка устарела. Откройте карточку или занятие заново.")


class NotFound(UserError):
    def __init__(self):
        super().__init__("Карточка не найдена или уже удалена.")


def normalize(text: str) -> str:
    return " ".join(text.strip().split()).casefold()


def expression_input(text: str) -> str:
    # Limit before normalization, so a large input cannot evade the contract.
    if not text.strip() or len(text) > 100 or not re.search("[a-zA-Z]", text):
        raise UserError("Отправьте английское слово или выражение длиной 1–100 символов.")
    if any(ord(c) < 32 and not c.isspace() for c in text):
        raise UserError("Уберите управляющие символы из выражения.")
    return " ".join(text.strip().split())


def short_input(text: str, limit: int, name: str) -> str:
    if not text.strip() or len(text) > limit:
        raise UserError(f"{name}: введите от 1 до {limit} символов.")
    return text.strip()


def answer_key(text: str) -> str:
    return normalize(text).rstrip(".!?,;:… ")


def phrase_pattern(phrase: str) -> re.Pattern:
    return re.compile(
        r"(?<![A-Za-z])" + r"\s+".join(re.escape(x) for x in phrase.split()) + r"(?![A-Za-z])", re.I
    )


def now_utc() -> datetime:
    return datetime.now(UTC)


class CardDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expression: str = Field(min_length=1, max_length=100)
    translation_ru: str = Field(min_length=1, max_length=200)
    part_of_speech: str = Field(min_length=1, max_length=50)
    example_en: str = Field(min_length=1, max_length=500)
    example_ru: str = Field(min_length=1, max_length=500)
    explanation: str = Field(
        min_length=1, max_length=250, description="Краткое пояснение значения на русском языке."
    )
    example_level: Level
    # Exact surface form from the example: e.g. "looked after" for "look after".
    example_answer: str = Field(
        min_length=1,
        max_length=100,
        description="Только изучаемое выражение в точной форме из example_en, без соседних слов.",
    )
    pronunciation_hint: Hint = "normal"

    @field_validator("expression")
    @classmethod
    def valid_expression(cls, value):
        return expression_input(value)

    @model_validator(mode="after")
    def valid_example(self):
        if not 4 <= len(WORDS.findall(self.example_en)) <= 15:
            raise ValueError("Example must contain 4–15 English words")
        if not phrase_pattern(self.example_answer).search(self.example_en):
            raise ValueError("Exact answer must occur as whole words in example")
        if not related_surface(self.expression, self.example_answer):
            raise ValueError("Example answer must be a form of the whole expression")
        for text in (self.translation_ru, self.example_ru, self.explanation):
            if not re.search("[А-Яа-яЁё]", text):
                raise ValueError("Russian translations and explanation are required")
        if re.search("[А-Яа-яЁё]", self.example_en):
            raise ValueError("Example must be English")
        hint = self.pronunciation_hint
        tokens = {x.lower() for x in WORDS.findall(self.example_answer)}
        expression_tokens = {x.lower() for x in WORDS.findall(self.expression)}
        if "read" in tokens | expression_tokens and hint not in {"read_present", "read_past"}:
            raise ValueError("read requires tense-specific pronunciation")
        if "record" in tokens | expression_tokens and hint not in {"record_noun", "record_verb"}:
            raise ValueError("record requires part-of-speech pronunciation")
        if hint.startswith("read_") and "read" not in tokens | expression_tokens:
            raise ValueError("Invalid pronunciation hint")
        if hint.startswith("record_") and "record" not in tokens | expression_tokens:
            raise ValueError("Invalid pronunciation hint")
        return self

    @property
    def gap_text(self) -> str:
        return phrase_pattern(self.example_answer).sub("_____", self.example_en, count=1)


class CardView(CardDraft):
    id: int
    status: Status
    stage: int
    next_review_at: datetime
    revision: int
    review_version: int


def schedule(stage: int, grade: Grade, now: datetime) -> tuple[int, datetime]:
    if grade == "remembered":
        stage = min(stage + 1, 5)
        return stage, now + timedelta(days=[0, 1, 3, 7, 14, 30][stage])
    if grade == "hard":
        return max(stage - 1, 0), now + timedelta(days=1)
    if grade == "forgot":
        return 0, now + timedelta(minutes=10)
    raise UserError("Неизвестная оценка.")


def card_status(stage: int, reviewed_once: bool) -> Status:
    return "new" if not reviewed_once else "mastered" if stage == 5 else "learning"


class Tokens:
    def __init__(self, secret: bytes):
        self.secret = secret

    def make(self, purpose: str, user_id: int, card: CardView) -> str:
        raw = f"{purpose}:{user_id}:{card.id}:{card.revision}:{card.review_version}"
        return hmac.new(self.secret, raw.encode(), hashlib.sha256).hexdigest()[:20]

    def check(self, token: str, purpose: str, user_id: int, card: CardView):
        if not hmac.compare_digest(token, self.make(purpose, user_id, card)):
            raise StaleAction()
