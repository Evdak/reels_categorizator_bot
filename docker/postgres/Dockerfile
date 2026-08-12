FROM pgvector/pgvector:pg17

# Русский словарь hunspell для полнотекстового поиска.
#
# Зачем не хватает встроенной конфигурации 'russian': она использует snowball —
# алгоритмический стеммер, который срезает regular-окончания, но ломается на
# беглой гласной. Проверено на живой базе:
#     to_tsvector('russian', 'кошка') -> 'кошк'
#     to_tsvector('russian', 'кошек') -> 'кошек'   ← не совпадает
# То есть запрос «корм для кошек» не нашёл бы видео, описанное как «кошка».
# Словарный hunspell приводит все формы к лемме:
#     to_tsvector('russian_hs', 'кошка'|'кошек'|'кошками') -> 'кошка'
RUN apt-get update && apt-get install -y --no-install-recommends hunspell-ru \
    && rm -rf /var/lib/apt/lists/*

# Postgres ищет словари в $SHAREDIR/tsearch_data и требует расширений
# .affix/.dict. Пакет Debian кладёт файлы в /usr/share/hunspell и заводит
# симлинки — заменяем их настоящими файлами, чтобы образ не зависел от
# содержимого /var/cache.
RUN set -eux; \
    share="$(pg_config --sharedir)/tsearch_data"; \
    mkdir -p "$share"; \
    rm -f "$share/ru_ru.affix" "$share/ru_ru.dict"; \
    cp /usr/share/hunspell/ru_RU.aff "$share/ru_ru.affix"; \
    cp /usr/share/hunspell/ru_RU.dic "$share/ru_ru.dict"; \
    test -s "$share/ru_ru.affix" && test -s "$share/ru_ru.dict"
