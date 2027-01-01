"""Handbook assertions extracted from project sources."""
from freshness import read, require

RULES = {'api': ('app/routers/dashboard.py',
         ['prefix="/dashboard"', '@router.get("/summary")', '@router.get("/filters")'],
         'Основная панель использует `GET /dashboard/filters` и `GET /dashboard/summary`.',
         ['app/main.py', 'app/routers/*.py']),
 'guides': ('app/templates/dashboard.html',
            ['>Обновить</button>', '>Выгрузить Excel</button>', '>Сбросить</button>'],
            'После выбора фильтров нажмите «Обновить». Для сохранения результата выберите «Выгрузить '
            'Excel». Для нового отбора нажмите «Сбросить».',
            ['app/templates/dashboard_ops.html']),
 'ops': ('app/services/sync_wialon.py',
         ['BI_SYNC_TEMP', 'def request_sync_stop(', 'def is_sync_stop_requested('],
         'При разборе остановки синхронизации проверьте запрос остановки и состояние временной группы '
         '`BI_SYNC_TEMP`.',
         ['app/services/wialon.py', 'app/services/import_1c.py'])}


WATCH = {area: [item[0], *item[3]] for area, item in RULES.items()}


def facts():
    blocks = {}
    for area, (path, fragments, paragraph, _) in RULES.items():
        source = read(path)
        for fragment in fragments:
            require(fragment in source, f"{area}: {path} no longer matches {fragment!r}")
        blocks[area] = paragraph
    return blocks
