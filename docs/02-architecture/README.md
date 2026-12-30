# Архитектура и данные · Tech BI · Аналитика парка

[Все разделы](../README.md)

Импорт 1С формирует данные смен. Связь VehicleWialonLink соединяет машину с объектом. WialonMetric хранит показатели, WialonSyncError помогает отделить ошибку получения от отсутствия движения.

## Проверить по исходникам

- [app/services/import_1c.py](../../app/services/import_1c.py)
- [app/services/sync_wialon.py](../../app/services/sync_wialon.py)
