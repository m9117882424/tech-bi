# Tech BI Dashboard MVP

## Запуск Windows

```bat
cd /d "C:\Users\Maksim\Desktop\tech_bi_project\tech_bi_project"
copy .env.example .env
python -m venv venv
call venv\Scripts\activate.bat
pip install -r requirements.txt
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Открыть:

- http://127.0.0.1:8000/docs
- http://127.0.0.1:8000/dashboard
- http://127.0.0.1:8000/admin

## Важно по логике Wialon

Wialon запрашивается **не за весь месяц по технике**, а по каждой строке разнарядки из 1С:

```text
work_shifts.id -> plate -> wialon_unit_id -> departure_at/return_at -> report/exec_report -> wialon_metrics.shift_id
```

Если в дашборде выбран месяц, система не делает один месячный запрос. Она суммирует сменные результаты из `wialon_metrics` за даты выбранного периода.

## Настройка Wialon отчёта

В Swagger вызвать:

```text
POST /admin/wialon/settings
```

Для текущего отчёта `api_biai`:

```text
code: gps
resource_id: 600695669
template_id: 3
template_name: api_biai
report_object_type: avl_unit
table_index: 0
plate_col: 1
engine_hours_col: 2
useful_work_col: 3
engine_percent_col: 4
mechanism_percent_col: 5
```

Ожидаемая структура строки Wialon:

```text
0: имя объекта
1: госномер
2: моточасы HH:MM:SS
3: полезная работа HH:MM:SS
4: двигатель %
5: механизмы %
6: подразделение
7: тип техники
```

## Проверка

1. Загрузить 1С:

```text
POST /imports/1c
```

2. Проверить загруженные смены и интервалы:

```text
GET /imports/1c?limit=20
```

3. Запустить синхронизацию:

```text
POST /admin/wialon/sync?limit=10&only_missing=false&setting_code=gps
```

4. Открыть дашборд:

```text
GET /dashboard
```

## Если обновляешь старую сборку

Для SQLite на MVP проще удалить старую базу:

```text
test.db
```

Потом перезапустить проект. Таблицы создадутся заново.

## Боевой дашборд

Открыть:

```text
http://127.0.0.1:8000/dashboard
```

Витрина использует только строки разнарядки 1С. Для каждой смены Wialon запрашивается отдельно по интервалу `departure_at → return_at`.

Добавлены API-ручки:

```text
GET /dashboard/filters
GET /dashboard/summary
GET /dashboard/by-owner
GET /dashboard/by-department
GET /dashboard/by-type
GET /dashboard/useful-work
GET /dashboard/details
```

В дашборде есть фильтры:

```text
Период
Смена: Все / День / Ночь / Не определено
Владелец
Подразделение
Тип техники
```

Исключённая техника не попадает в синхронизацию и витрину.

## Wialon sync stability update

Добавлено:

- кеш связок `Госномер 1С -> Wialon unit_id` в таблице `vehicle_wialon_links`;
- безопасный upsert связок: повторный запуск больше не падает на `UNIQUE constraint failed: vehicle_wialon_links.plate_1c`;
- повторная синхронизация только ошибочных смен:
  - `POST /admin/wialon/sync/errors-only?limit=100&setting_code=gps`
  - или `POST /admin/wialon/sync?retry_errors_only=true`
- журнал ошибок по технике:
  - `GET /admin/wialon/sync/errors`
  - `GET /admin/wialon/sync/errors/by-plate`
  - `POST /admin/wialon/sync/errors/{error_id}/resolve`
- статус синхронизации:
  - `GET /admin/wialon/sync/status`

Логика работы:

1. Если связка `plate_1c -> wialon_unit_id` уже есть, Wialon поиск объекта не вызывается.
2. Если связки нет, объект ищется в Wialon один раз и сохраняется в БД.
3. В рамках одного запуска все связки дополнительно держатся в оперативном кеше.
4. Ошибки синхронизации пишутся в `wialon_sync_errors`.
5. При успешной синхронизации смены старые ошибки по этой смене автоматически помечаются как resolved.

## Обновление: загрузка 1С из дашборда

На странице `/dashboard` добавлена кнопка **Загрузить данные 1С**.
Сценарий:
1. Пользователь выбирает Excel-файл разнарядки/путевых листов 1С.
2. Файл отправляется в `POST /imports/1c`.
3. Новые смены попадают в БД, дубли по `Госномер + Путевой лист` пропускаются/обновляются.
4. После успешной загрузки автоматически запускается синхронизация Wialon по недостающим сменам.
5. Прогресс отображается в Jenkins-style статусбаре и журнале.

## Ускоренная синхронизация Wialon через постоянную группу BI_SYNC_TEMP

`POST /admin/wialon/sync` работает в групповом режиме без создания и удаления групп:

1. Берёт путевые из 1С.
2. Группирует их по одинаковому интервалу `Дата выезда` / `Дата возвращения` / смена.
3. Для каждой группы берёт `unit_id` из кеша `vehicle_wialon_links`.
4. Обновляет состав уже созданной в Wialon группы `BI_SYNC_TEMP`.
5. Запускает один отчёт по `WIALON_TEMP_GROUP_ID`.
6. Раскладывает строки отчёта обратно по госномерам и путевым листам.
7. В `finally` очищает `BI_SYNC_TEMP`, чтобы после сбоя группа не оставалась заполненной.

В `.env` укажи:

```env
WIALON_RESOURCE_ID=600695669
WIALON_GROUP_TEMPLATE_ID=1
WIALON_TEMP_GROUP_ID=ID_ГРУППЫ_BI_SYNC_TEMP
WIALON_GROUP_MIN_UNITS=1
WIALON_ENABLE_INDIVIDUAL_FALLBACK=0
```

`WIALON_CREATOR_ID` больше не нужен, потому что проект не создаёт группы через API.

Важно: текущие отчёты `api_biai` и `api_drive` имеют `ct=avl_unit_group`, поэтому рекомендуется `WIALON_GROUP_MIN_UNITS=1`, чтобы даже одиночная техника считалась через постоянную группу, а не через индивидуальный `avl_unit` отчёт.

Диагностика старого режима доступна через:

```text
POST /admin/wialon/sync/individual
```
