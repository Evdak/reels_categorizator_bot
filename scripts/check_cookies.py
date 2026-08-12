"""Проверяет secrets/cookies.txt до того, как на нём споткнётся загрузчик.

Ловит частые промахи: выгружен не тот сайт, нажали «Export All», сессия
истекла, файл сохранён в неверном формате.

    docker compose run --rm worker python scripts/check_cookies.py
    # или локально:
    PYTHONPATH=src .venv/bin/python scripts/check_cookies.py secrets/cookies.txt
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

OK = "\033[32m✓\033[0m"
WARN = "\033[33m!\033[0m"
FAIL = "\033[31m✗\033[0m"

# Без sessionid Instagram считает запрос анонимным и отдаёт логин-волл.
REQUIRED = {"sessionid"}
# Полезные, но не критичные.
EXPECTED = {"ds_user_id", "csrftoken", "mid", "ig_did"}


def parse(path: Path) -> tuple[list[dict], list[str]]:
    """Разбирает формат Netscape. Возвращает куки и список проблем формата."""
    cookies: list[dict] = []
    problems: list[str] = []

    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # domain, include_subdomains, path, secure, expiry, name, value
        parts = line.split("\t")
        if len(parts) != 7:
            problems.append(f"строка {lineno}: {len(parts)} полей вместо 7")
            continue
        domain, _subdomains, _path, _secure, expiry, name, value = parts
        cookies.append(
            {
                "domain": domain.lstrip("."),
                "expiry": int(expiry) if expiry.isdigit() else 0,
                "name": name,
                "value": value,
            }
        )
    return cookies, problems


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "/secrets/cookies.txt")

    if not path.exists():
        print(f"{FAIL} Файла нет: {path}")
        print("   Экспортируйте куки Instagram и положите его туда (см. README).")
        return 1

    if path.stat().st_size == 0:
        print(f"{FAIL} Файл пустой: {path}")
        return 1

    cookies, problems = parse(path)

    if problems:
        print(f"{FAIL} Формат не Netscape — так его загрузчик не прочитает:")
        for problem in problems[:5]:
            print(f"   {problem}")
        print("   Экспортируйте расширением «Get cookies.txt LOCALLY», а не копипастой.")
        return 1

    if not cookies:
        print(f"{FAIL} Куки не найдены — в файле только комментарии.")
        return 1

    print(f"{OK} Формат Netscape, куки прочитаны: {len(cookies)}")

    instagram = [c for c in cookies if "instagram.com" in c["domain"]]
    others = sorted({c["domain"] for c in cookies if "instagram.com" not in c["domain"]})

    if not instagram:
        print(f"{FAIL} Ни одной куки instagram.com — выгружен не тот сайт.")
        if others:
            print(f"   В файле домены: {', '.join(others[:5])}")
        return 1
    print(f"{OK} Куки instagram.com: {len(instagram)}")

    # Лишние домены — это утечка: файл монтируется в контейнер, который тянет
    # недоверенный контент из интернета.
    if others:
        print(f"{WARN} В файле куки посторонних сайтов ({len(others)} доменов):")
        print(f"   {', '.join(others[:8])}{' …' if len(others) > 8 else ''}")
        print("   Похоже на «Export All». Переэкспортируйте только instagram.com —")
        print("   этот файл монтируется в контейнер, лишние сессии там не нужны.")

    names = {c["name"] for c in instagram}

    missing_required = REQUIRED - names
    if missing_required:
        print(f"{FAIL} Нет обязательных куки: {', '.join(sorted(missing_required))}")
        print("   Скорее всего вы не залогинены в Instagram в этом браузере.")
        return 1
    print(f"{OK} sessionid на месте — сессия залогинена")

    missing_expected = EXPECTED - names
    if missing_expected:
        print(f"{WARN} Нет желательных куки: {', '.join(sorted(missing_expected))}")
        print("   Обычно работает и так, но при ошибках начните с переэкспорта.")

    # Истёкшие куки — вторая по частоте причина логин-волла после «не тот сайт».
    now = int(time.time())
    session_cookie = next(c for c in instagram if c["name"] == "sessionid")
    if session_cookie["expiry"] == 0:
        print(f"{WARN} У sessionid не указан срок — это сессионная кука, "
              "она умрёт вместе с браузером.")
    elif session_cookie["expiry"] < now:
        days = (now - session_cookie["expiry"]) // 86400
        print(f"{FAIL} sessionid истёк {days} дн. назад — нужен свежий экспорт.")
        return 1
    else:
        days = (session_cookie["expiry"] - now) // 86400
        print(f"{OK} sessionid действителен ещё ~{days} дн.")
        if days < 7:
            print(f"{WARN} Меньше недели — скоро понадобится переэкспорт.")

    print()
    print(f"{OK} Файл годен. Не выходите из Instagram в том браузере —")
    print("   logout аннулирует sessionid на сервере, и файл станет бесполезным.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
