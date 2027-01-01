# API и интеграции · Tech BI · Аналитика парка

[Все разделы](../README.md)

Сверьте фильтры и сводку главной панели в сетевых запросах браузера. Используйте одинаковый период и отбор по владельцам. Административная настройка отчётов вынесена в отдельный модуль.

## Проверить по исходникам

- [app/templates/dashboard.html](../../app/templates/dashboard.html)
- [app/routers/dashboard.py](../../app/routers/dashboard.py)
- [app/routers/admin.py](../../app/routers/admin.py)

<!-- tsm:facts:start -->
Основная панель использует `GET /dashboard/filters` и `GET /dashboard/summary-simple`. В сводке учитываются строки с положительными моточасами. Доли за день, ночь и весь период — `day_percent`, `night_percent` и `total_percent`.
<!-- tsm:facts:end -->
