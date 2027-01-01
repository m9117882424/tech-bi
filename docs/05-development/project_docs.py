"""Handbook assertions extracted from project sources."""
import ast
import re

from freshness import read, require

RULES = {'api': ('app/routers/dashboard.py',
         ['prefix="/dashboard"', '@router.get("/summary-simple")', '@router.get("/filters")'],
         'Основная панель использует `GET /dashboard/filters` и `GET /dashboard/summary-simple`. В сводке учитываются строки с положительными моточасами. Доли за день, ночь и весь период — `day_percent`, `night_percent` и `total_percent`.',
         ['app/main.py', 'app/routers/*.py', 'app/templates/dashboard.html']),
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


def check_summary():
    template = read("app/templates/dashboard.html")
    # Inspect the calls in the functions that populate the main dashboard.
    functions = dict(re.findall(r"^async function (init|loadDashboard)\(\)\{(.*)\}\s*$",
                                template, re.MULTILINE))
    require("const f=await api('/dashboard/filters')" in functions.get("init", ""),
            "Dashboard filters request changed")
    client = functions.get("loadDashboard", "")
    require("const s=await api('/dashboard/summary-simple?'+q)" in client,
            "Dashboard summary request changed")
    tree = ast.parse(read("app/routers/dashboard.py"))
    routes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
              and any(ast.unparse(d) == "router.get('/summary-simple')" for d in node.decorator_list)]
    require(len(routes) == 1, "Expected a single GET summary-simple handler")
    handler = routes[0]
    require("rows = _nonzero_engine_rows(_base_rows(" in ast.unparse(handler),
            "Dashboard summary filter changed")
    filters = [ast.unparse(node) for node in tree.body
               if isinstance(node, ast.FunctionDef) and node.name == "_nonzero_engine_rows"]
    require(len(filters) == 1 and "return [r for r in rows if r[2] is not None and _flt(r[2].engine_hours) > 0]" in filters[0],
            "Dashboard engine hours condition changed")
    result = handler.body[-1]
    require(isinstance(result, ast.Return) and isinstance(result.value, ast.Dict),
            "Dashboard response is no longer a dictionary")
    fields = {key.value: ast.unparse(value)
              for key, value in zip(result.value.keys, result.value.values)
              if isinstance(key, ast.Constant)}
    for period, group in (("day", "day"), ("night", "night"), ("total", "all")):
        field = period + "_percent"
        require(fields.get(field) == f"_avg(values_{group})" and f"fmt(s.{field}," in client,
                f"Dashboard percentage changed: {field}")


def facts():
    blocks = {}
    for area, (path, fragments, paragraph, _) in RULES.items():
        source = read(path)
        for fragment in fragments:
            require(fragment in source, f"{area}: {path} no longer matches {fragment!r}")
        blocks[area] = paragraph
    check_summary()
    return blocks
