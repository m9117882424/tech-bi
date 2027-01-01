# Разработка и тестирование · Tech BI · Аналитика парка

[Все разделы](../README.md)

На копии данных задайте две машины, исключите одну и проверьте согласованность сводки и детализации. Отдельно проверьте случай без привязки Wialon.

### Проверка в Woodpecker

Для проверки документации запустите из корня чистой копии с Git, Bash и Python 3.10+ команду `woodpecker-cli exec --local --backend-engine local --pipeline-event manual docs/05-development/woodpecker.yml`. При обновлении исходников сверяйте также профильные тесты проекта. Проверка документов не обращается к сервисам.

[Валидатор](../05-development/check_docs.py) · [Конфигурация Woodpecker](../05-development/woodpecker.yml)

## Проверить по исходникам

- [app/routers/ops_dashboard.py](../../app/routers/ops_dashboard.py)

### Сверка API, инструкций и регламентов

Из корня проекта запустите `python3 -B docs/05-development/freshness.py` и `python3 -B docs/05-development/test_freshness.py -v`.
Если правило в `project_docs.py` расходится с кодом, проверьте исходник, уточните правило и исправьте связанные инструкции. Команда `python3 -B docs/05-development/freshness.py --render` обновляет только отмеченные абзацы.

Проверьте изменения целиком. После содержательной сверки выполните `python3 -B docs/05-development/freshness.py --review "$area" --note "$reason"` для каждой затронутой области (`api`, `guides`, `ops`). Запишите, что проверили и почему текст верен. Сдайте запись сверки и документы в одном PR. Рецензент проверяет полное описание, источники и обоснования. Woodpecker только проверяет согласованность.
