# API и интеграции · Tech BI · Аналитика парка

[Все разделы](../README.md)

Проверьте /dashboard/filters и /dashboard/summary, затем сравните показатели по владельцам и подразделениям. Административная настройка отчётов вынесена в отдельный модуль.

## Проверить по исходникам

- [app/routers/dashboard.py](../../app/routers/dashboard.py)
- [app/routers/admin.py](../../app/routers/admin.py)

<!-- tsm:facts:start -->
Основная панель использует `GET /dashboard/filters` и `GET /dashboard/summary`.
<!-- tsm:facts:end -->
