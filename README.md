# Tech BI — Fleet Operations Analytics Platform

Industrial analytics platform for monitoring fleet performance, equipment utilization, fuel operations and operational KPIs.

The project is designed around real-world fleet operations where data comes from telematics systems, shift reports and business sources, then becomes dashboards for managers and dispatchers.

---

## Business Problem

Fleet and heavy equipment operations generate fragmented operational data:

- vehicle telemetry
- engine hours
- useful work sensors
- fuel transactions
- shift reports
- geofence events
- operational violations

Without automation, teams spend time manually preparing reports instead of analyzing performance.

## Solution

Tech BI collects and normalizes operational data, stores it in PostgreSQL, calculates business metrics and provides dashboard-ready datasets for BI systems such as Metabase or Power BI.

## Key Capabilities

- Wialon API integration
- Shift-based equipment analytics
- Engine work and useful work percentage calculation
- Fuel monitoring and limit control
- Geofence-based event classification
- Dashboard-ready SQL views
- Daily and monthly KPI aggregation
- Error tracking for failed sync operations
- VPS-ready FastAPI backend architecture

## Tech Stack

- Python 3.11+
- FastAPI
- PostgreSQL
- SQLAlchemy / Alembic
- Pandas
- Wialon API
- Metabase / Power BI
- Linux VPS
- systemd / Nginx deployment

## High-Level Architecture

```text
Wialon API / External Reports / Fuel Sources
                  ↓
            Data Sync Layer
                  ↓
         Validation & Normalization
                  ↓
              PostgreSQL
                  ↓
       Metrics / SQL Views / Aggregates
                  ↓
        FastAPI API + BI Dashboards
```

---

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

## Wialon sync stability update

Добавлено:

- кеш связок `Госномер 1С -> Wialon unit_id`;
- безопасный upsert связок;
- повторная синхронизация только ошибочных смен;
- журнал ошибок синхронизации;
- API мониторинга статуса.

## Ускоренная синхронизация Wialon через постоянную группу BI_SYNC_TEMP

`POST /admin/wialon/sync` работает в групповом режиме без создания и удаления групп.

Сценарий:

1. Берёт путевые из 1С.
2. Группирует их по одинаковому интервалу.
3. Формирует временную группу техники.
4. Выполняет единый отчёт Wialon.
5. Раскладывает результаты обратно по сменам.

## Security Notes

- Secrets must be stored only in `.env`
- Real customer data should never be committed
- Sample datasets must be anonymized
- API tokens and database credentials must not appear in screenshots or commits

## Roadmap

- Add dashboard screenshots
- Add Docker Compose
- Add CI pipeline
- Add architecture diagrams
- Add anonymized demo dataset

## Author

Maksim Anisimov — Python automation, fleet analytics, FastAPI backend and operational BI systems.

[Документация проекта · 10 разделов](docs/README.md)
