"""Прогон графа поиска без Telegram — инструмент подбора промптов Фазы 4.

Печатает, во что превратился запрос, сколько кандидатов дал каждый этап и что
осталось после ранжирования. Ищет по коллекции указанного пользователя.

    docker compose run --rm worker python scripts/probe_search.py "корм для кошек"

Флаги:
    --user=<id>   чья коллекция (по умолчанию единственный владелец в БД)
    --quiet       без лога библиотек, только результат
"""

from __future__ import annotations

import asyncio
import logging
import sys

from bot import db
from bot.config import settings
from bot.graphs.search import search_graph
from bot.handlers import format_search_results

OK = "\033[32m✓\033[0m"
FAIL = "\033[31m✗\033[0m"


def section(title: str) -> None:
    print(f"\n\033[1m{title}\033[0m")


async def resolve_user(explicit: int | None) -> int | None:
    """Чью коллекцию искать: указанного пользователя или единственного в БД."""
    if explicit is not None:
        return explicit
    rows = await db.pool().fetch(
        "SELECT tg_user_id, count(*) AS n FROM videos GROUP BY 1 ORDER BY n DESC"
    )
    if not rows:
        return None
    if len(rows) > 1:
        print("В базе несколько владельцев, укажите --user=<id>:")
        for row in rows:
            print(f"  {row['tg_user_id']} — {row['n']} видео")
        return None
    return rows[0]["tg_user_id"]


async def run(query: str, *, user_id: int | None, quiet: bool) -> int:
    logging.basicConfig(
        level="WARNING" if quiet else settings.log_level,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    await db.init_pool()
    await db.apply_migrations()

    try:
        tg_user_id = await resolve_user(user_id)
        if tg_user_id is None:
            print(f"{FAIL} Коллекция пуста — сначала сохраните пару рилсов.")
            return 1

        state = await search_graph.ainvoke({"query": query, "tg_user_id": tg_user_id})

        section("Запрос")
        print(f"  как спросили: {query}")
        print(f"  ключевые слова: {', '.join(state.get('keywords') or []) or '— нет —'}")
        print(f"  тема: {state.get('category')}")
        if state.get("degraded"):
            print(f"  {FAIL} модель не участвовала — резервный путь")

        section("Кандидаты")
        print(f"  источник: {state.get('source')}")
        print(f"  отобрано: {len(state.get('candidates') or [])}")

        section("Выдача")
        results = state.get("results") or []
        if not results:
            print("  — ничего не подошло —")
        for number, item in enumerate(results, start=1):
            print(f"  {number}. [{item['id']}] {item['title']} · {item.get('category')}")
            if item.get("reason"):
                print(f"     почему: {item['reason']}")
        print(f"  всего подошло: {state.get('total_found', len(results))}")

        section("Сообщение в Telegram")
        for line in format_search_results(state).splitlines():
            print(f"  {line}")
    finally:
        await db.close_pool()

    print(f"\n{OK} Готово")
    return 0


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = [a for a in sys.argv[1:] if a.startswith("--")]
    if not args:
        print(__doc__)
        return 2

    user_id: int | None = None
    for flag in flags:
        if flag.startswith("--user="):
            user_id = int(flag.split("=", 1)[1])

    return asyncio.run(
        run(" ".join(args), user_id=user_id, quiet="--quiet" in flags)
    )


if __name__ == "__main__":
    sys.exit(main())
