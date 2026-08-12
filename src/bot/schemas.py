"""Структуры разбора рилса и поиска: то, что GigaChat обязан вернуть.

Описания полей (`description`) уходят в JSON Schema, но правила поведения им
доверять нельзя: проверено на Фазе 3 — GigaChat читает схему как ограничение
формата, а инструкции из `description` почти игнорирует. Поэтому здесь короткие
подписи «что это за поле», а все правила живут в системных промптах
(`analysis.py`, `graphs/search.py`).
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# Ограничения на вход модели: длинный рилс даёт транскрипт на несколько тысяч
# символов, а платим мы за токены. Обрезка по границе слова, чтобы не рвать
# слово пополам.
MAX_CAPTION_CHARS = 2000
MAX_TRANSCRIPT_CHARS = 6000
# Пометка короткая по смыслу («показать другу»), длинный ввод — не пометка.
MAX_NOTE_CHARS = 300


# Таксономия фиксированная, а не свободная строка: со свободной одна тема
# получила бы пять названий («питомцы», «животные», «коты», «кошки», «домашние
# животные»), и `/cat` перестал бы работать. Список меняется в одном месте.
#
# Docstring у класса намеренно короткий: pydantic кладёт его в JSON Schema, то
# есть модель прочитает его как часть промпта. Рассуждения для читателя кода
# держим в комментариях, чтобы не тратить на них токены и не сбивать модель.
class Category(StrEnum):
    """Тема видео."""

    pets = "питомцы"
    travel = "путешествия"
    auto = "авто"
    food = "еда"
    tech = "технологии"
    sport = "спорт"
    health = "здоровье"
    finance = "финансы"
    home = "дом_и_ремонт"
    beauty = "красота"
    education = "образование"
    business = "бизнес"
    kids = "дети"
    hobby = "хобби"
    other = "другое"


ContentType = Literal[
    "обзор", "подборка", "туториал", "рецепт",
    "влог", "новость", "реклама", "развлечение", "другое",
]

EntityType = Literal["brand", "product", "place", "person", "org", "other"]


class Entity(BaseModel):
    """Конкретный объект из видео: марка, товар, место, человек."""

    name: str = Field(description="Название так, как его назвали в видео")
    type: EntityType = Field(description="Тип объекта")


class ReelAnalysis(BaseModel):
    """Результат разбора одного рилса."""

    title: str = Field(
        description="Короткое название, 3-8 слов, по делу и без кликбейта. "
                    "Пример: «Обзор сухого корма для стерилизованных кошек»"
    )
    summary: str = Field(
        description="2-3 предложения: о чём видео и что полезного из него можно "
                    "вынести. Без вводных слов вроде «в этом видео»"
    )
    category: Category = Field(description="Одна категория из списка")
    content_type: ContentType = Field(description="Формат подачи")
    tags: list[str] = Field(
        description="От 5 до 12 тегов в нижнем регистре, без решётки. Одиночные слова "
                    "или короткие словосочетания: корм, стерилизованные кошки, ветеринар. "
                    "Меньше пяти — недостаточно"
    )
    # Ни у одного поля нет значения по умолчанию, и это осознанно: pydantic не
    # включает поля с default в "required", а GigaChat при strict-схеме такие
    # поля спокойно опускает. Проверено на живом рилсе — с default_factory
    # entities и synonyms приходили пустыми, то есть модель их просто не
    # заполняла. Пустой список она вернуть по-прежнему может, но теперь ей
    # приходится хотя бы подумать над полем.
    entities: list[Entity] = Field(
        description="Конкретные марки, товары, места, люди, организации, названные "
                    "в видео, на кадрах или в подписи (город и страна — тоже place). "
                    "Ничего не додумывать; если таких нет — пустой список"
    )
    synonyms: list[str] = Field(
        description="5-10 запросов целиком, которыми владелец стал бы искать это видео "
                    "через полгода, своими словами и разговорно: «чем кормить кошку "
                    "после стерилизации», «тот обзор кошачьего корма». Не отдельные "
                    "слова — для слов есть теги. Пустым оставлять нельзя"
    )
    language: str = Field(
        description="Язык содержимого двухбуквенным кодом: ru, en, es"
    )

    @field_validator("tags", "synonyms", mode="after")
    @classmethod
    def _tidy_phrases(cls, value: list[str]) -> list[str]:
        """Приводит теги к единому виду.

        Модель то и дело возвращает «#Корм» вместо «корм», а иногда повторяет
        один тег дважды. Чинить это в запросе к БД поздно — в индекс попадёт
        мусор, а в карточке будут видны разнобойные теги.
        """
        seen: list[str] = []
        for item in value:
            cleaned = re.sub(r"\s+", " ", str(item).lstrip("#").strip().lower())
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return seen[:12]

    @field_validator("title", "summary", mode="after")
    @classmethod
    def _strip(cls, value: str) -> str:
        return re.sub(r"\s+", " ", value).strip()

    @field_validator("language", mode="after")
    @classmethod
    def _language_code(cls, value: str) -> str:
        """Оставляет только двухбуквенный код, иначе пустую строку.

        Проверено на живом запросе: при json_schema все поля обязательны, и на
        материале без явного языка (картинка без текста) модель присылает "",
        а не значение по умолчанию. Бывает и «русский» вместо «ru». Пустая
        строка честнее выдуманного кода: язык всё равно надёжнее берётся от
        whisper, а при беззвучном рилсе он просто неизвестен.
        """
        code = value.strip().lower()[:2]
        # isascii обязателен: без него «русский» превратилось бы в «ру».
        return code if len(code) == 2 and code.isascii() and code.isalpha() else ""


# --------------------------------------------------------------------------- #
# Поиск
# --------------------------------------------------------------------------- #

# «Тема не важна» — отдельное значение, а не пустая строка: при strict-схеме все
# поля обязательны, и модели нужно чем-то ответить, когда в запросе темы нет.
ANY_CATEGORY = "любая"

# Список тем для запроса собирается из Category, а не переписывается руками:
# разойдись они, модель начала бы возвращать категорию, которой нет ни у одного
# видео, и фильтр молча отсекал бы всё.
QueryCategory = StrEnum(
    "QueryCategory",
    [(item.name, item.value) for item in Category] + [("any", ANY_CATEGORY)],
)


class SearchQuery(BaseModel):
    """Разобранный запрос пользователя."""

    keywords: list[str] = Field(
        description="Слова и короткие словосочетания для поиска, включая синонимы"
    )
    category: QueryCategory = Field(description="Тема запроса или «любая»")

    @field_validator("keywords", mode="after")
    @classmethod
    def _tidy_keywords(cls, value: list[str]) -> list[str]:
        """Чистит ключевые слова до попадания в tsquery.

        Кавычки и ведущий минус — синтаксис `websearch_to_tsquery`: минус
        означает «без этого слова», то есть ключевое слово «-корм» выбросило бы
        из выдачи именно то, что искали.
        """
        seen: list[str] = []
        for item in value:
            cleaned = re.sub(r"[\"'<>]", " ", str(item)).strip().lower()
            cleaned = re.sub(r"\s+", " ", cleaned.lstrip("-+ ")).strip()
            if len(cleaned) > 1 and cleaned not in seen:
                seen.append(cleaned)
        return seen[:12]


class RerankHit(BaseModel):
    """Одно видео, признанное подходящим."""

    id: int = Field(description="id видео из списка кандидатов")
    score: int = Field(description="Насколько подходит, от 0 до 10")
    reason: str = Field(description="Почему подходит, до 10 слов")

    @field_validator("score", mode="after")
    @classmethod
    def _clamp(cls, value: int) -> int:
        # Модель регулярно выходит за границы («95 из 100»), а пороги дальше
        # считаются в десятибалльной шкале.
        return max(0, min(10, value))


class RerankResult(BaseModel):
    """Ответ модели на этапе ранжирования."""

    hits: list[RerankHit] = Field(description="Подходящие видео, самое подходящее первым")


def clip(text: str | None, limit: int) -> str:
    """Обрезает по границе слова. Пустая строка на None — так проще в промпте."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = head.rfind(" ")
    return (head[:cut] if cut > limit * 0.8 else head) + "…"


def build_search_blob(
    analysis: ReelAnalysis | None,
    *,
    caption: str | None,
    transcript: str | None,
    author: str | None = None,
    user_note: str | None = None,
) -> str:
    """Склеивает всё, по чему ищем, в одно поле.

    Из этой строки Postgres сам считает `search_tsv` (генерируемая колонка), так
    что рассинхронизировать индекс и данные невозможно.

    Подпись и транскрипт идут в блоб целиком, а не только через пересказ модели:
    в них остаются точные названия и фразы, которые модель могла опустить как
    несущественные, а искать человек будет именно по ним.

    `analysis is None` — разбор не удался. Блоб всё равно собирается: рилс
    останется находимым по подписи и речи, пока не переразберём.
    """
    parts: list[str] = []

    if analysis is not None:
        parts += [
            analysis.title,
            analysis.summary,
            analysis.category.value,
            analysis.content_type,
            " ".join(analysis.tags),
            " ".join(entity.name for entity in analysis.entities),
            " ".join(analysis.synonyms),
        ]

    # Автор — тоже поисковый признак: «что там было у nomad eyes». Личная
    # пометка — своими словами человека, часто не пересекается с содержимым
    # видео вовсе («показать другу»), и найти её нужно так же дословно.
    parts += [author or "", caption or "", transcript or "", user_note or ""]
    return "\n".join(part for part in parts if part and part.strip())
