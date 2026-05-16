import json
import re
from datetime import datetime
from decimal import Decimal
import requests

class WialonClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url
        self.token = token
        self.sid = None

    def call(self, svc: str, params: dict) -> dict:
        data = {"svc": svc, "params": json.dumps(params, ensure_ascii=False)}
        if self.sid:
            data["sid"] = self.sid
        r = requests.post(self.base_url, data=data, timeout=90)
        r.raise_for_status()
        payload = r.json()
        if isinstance(payload, dict) and payload.get("error"):
            raise RuntimeError(f"Wialon error {payload['error']}: {payload}")
        return payload

    def login(self) -> str:
        result = self.call("token/login", {"token": self.token})
        self.sid = result["eid"]
        return self.sid

    def ensure_login(self):
        if not self.sid:
            self.login()

    def search_resources_with_reports(self) -> list[dict]:
        self.ensure_login()
        spec = {"itemsType": "avl_resource", "propName": "sys_name", "propValueMask": "*", "sortType": "sys_name"}
        result = self.call("core/search_items", {"spec": spec, "force": 1, "flags": 8193, "from": 0, "to": 0})
        return result.get("items", [])

    def search_unit_groups(self) -> list[dict]:
        self.ensure_login()
        spec = {"itemsType": "avl_unit_group", "propName": "sys_name", "propValueMask": "*", "sortType": "sys_name"}
        result = self.call("core/search_items", {"spec": spec, "force": 1, "flags": 1, "from": 0, "to": 0})
        return [{"id": i.get("id"), "name": i.get("nm"), "class": i.get("cls")} for i in result.get("items", [])]

    def search_units(self, mask: str = "*") -> list[dict]:
        self.ensure_login()
        spec = {"itemsType": "avl_unit", "propName": "sys_name", "propValueMask": mask or "*", "sortType": "sys_name"}
        result = self.call("core/search_items", {"spec": spec, "force": 1, "flags": 1, "from": 0, "to": 0})
        return [{"id": i.get("id"), "name": i.get("nm"), "class": i.get("cls")} for i in result.get("items", [])]

    def search_unit_by_plate(self, plate: str) -> dict | None:
        plate = normalize_plate(plate)
        if not plate:
            return None
        variants = [plate, plate.replace(" ", ""), plate.replace("-", ""), plate.replace(" ", "").replace("-", "")]
        seen = set()
        candidates = []
        for v in variants:
            if not v or v in seen:
                continue
            seen.add(v)
            candidates.extend(self.search_units(f"*{v}*"))
        uniq = {c["id"]: c for c in candidates if c.get("id")}.values()
        for item in uniq:
            if normalize_plate(item.get("name")) == plate:
                return item
        for item in uniq:
            if plate in normalize_plate(item.get("name")):
                return item
        return next(iter(uniq), None)

    def create_temp_unit_group(self, creator_id: int, unit_ids: list[int], name: str | None = None) -> dict:
        """Create temporary Wialon unit group and fill it with units.
        Requires rights to create/delete groups and edit group units.
        Wialon docs: core/create_unit_group + unit_group/update_units.
        """
        self.ensure_login()
        if not creator_id:
            raise ValueError("Не задан WIALON_CREATOR_ID для создания временной группы")
        clean_units = [int(x) for x in dict.fromkeys(unit_ids) if x]
        if not clean_units:
            raise ValueError("Нет unit_id для временной группы Wialon")
        if not name:
            name = "BI_SYNC_TMP"
        if len(name) < 4:
            name = "BI_" + name
        created = self.call("core/create_unit_group", {"creatorId": int(creator_id), "name": name, "dataFlags": 1})
        item = created.get("item") or created
        group_id = item.get("id")
        if not group_id:
            raise RuntimeError(f"Wialon не вернул id временной группы: {created}")
        self.update_unit_group_units(int(group_id), clean_units)
        return {"id": int(group_id), "name": item.get("nm") or name, "units": clean_units}


    def update_unit_group_units(self, group_id: int, unit_ids: list[int]) -> dict:
        """Replace units in an existing Wialon unit group.

        Wialon's documented format for unit_group/update_units is:
            {"itemId": <group_id>, "units": [<unit_id>, ...]}

        Some installations/wrappers have historically returned confusing error 7 responses,
        so this method returns detailed diagnostics if the official format fails.
        """
        self.ensure_login()
        clean_units = [int(x) for x in dict.fromkeys(unit_ids) if x]
        params_ids = {"itemId": int(group_id), "units": clean_units}

        try:
            result = self.call("unit_group/update_units", params_ids)
            return {
                "mode": "official_ids_array",
                "itemId": int(group_id),
                "units": clean_units,
                "wialon_result": result,
            }
        except Exception as first_error:
            # Diagnostic fallback. If Wialon still rejects the request, the returned
            # error tells us both attempted payloads instead of hiding behind HTTP 500.
            params_objects = {"itemId": int(group_id), "units": [{"id": int(u)} for u in clean_units]}
            try:
                result = self.call("unit_group/update_units", params_objects)
                return {
                    "mode": "fallback_object_array",
                    "itemId": int(group_id),
                    "units": clean_units,
                    "fallback_payload": params_objects,
                    "official_error": str(first_error),
                    "wialon_result": result,
                }
            except Exception as second_error:
                raise RuntimeError(
                    "unit_group/update_units failed. "
                    f"group_id={int(group_id)}, unit_ids={clean_units}, "
                    f"official_payload={params_ids}, official_error={first_error}, "
                    f"fallback_payload={params_objects}, fallback_error={second_error}"
                )

    def clear_unit_group(self, group_id: int) -> dict:
        self.ensure_login()
        # Empty list means: leave no units in the group.
        return self.call("unit_group/update_units", {"itemId": int(group_id), "units": []})

    def delete_item(self, item_id: int) -> dict:
        self.ensure_login()
        return self.call("item/delete_item", {"itemId": int(item_id)})

    def cleanup_report_result(self) -> None:
        """Clear current report result in session.
        Wialon allows only one report result in a session. Cleanup is safe before every exec_report.
        """
        self.ensure_login()
        try:
            self.call("report/cleanup_result", {})
        except Exception:
            # No active report / cleanup failure should not block the next exec_report.
            pass

    def exec_report(self, resource_id: str, template_id: str, object_id: str, start: datetime, end: datetime, object_id_list: list[int] | None = None) -> dict:
        """Run Wialon report for a unit or unit group and a concrete 1C shift interval.

        For avl_unit_group reports Wialon documentation supports reportObjectIdList: extra item IDs
        for unit group reports. We pass the exact unit IDs currently placed in BI_SYNC_TEMP.
        """
        self.ensure_login()
        if not start or not end:
            raise ValueError("У смены нет корректного интервала departure_at/return_at")
        if end <= start:
            raise ValueError(f"Некорректный интервал смены: {start} — {end}")

        self.cleanup_report_result()

        params = {
            "reportResourceId": int(resource_id),
            "reportTemplateId": int(template_id),
            "reportObjectId": int(object_id),
            "reportObjectSecId": 0,
            "interval": {"from": int(start.timestamp()), "to": int(end.timestamp()), "flags": 0}
        }
        if object_id_list:
            params["reportObjectIdList"] = [int(x) for x in dict.fromkeys(object_id_list) if x]
        return self.call("report/exec_report", params)

    def get_result_rows(self, table_index: int = 0, frm: int = 0, to: int = 9999) -> dict:
        self.ensure_login()
        return self.call("report/get_result_rows", {"tableIndex": table_index, "indexFrom": frm, "indexTo": to})


    def update_profile_field(self, item_id: int, name: str, value: str) -> dict:
        """Create/update Wialon item profile field by name.
        Wialon API: item/update_profile_field, params {itemId, n, v}.
        """
        self.ensure_login()
        return self.call("item/update_profile_field", {"itemId": int(item_id), "n": str(name), "v": str(value or "")})

    def update_custom_property(self, item_id: int, name: str, value: str) -> dict:
        """Create/update Wialon custom property by name.
        Wialon API: item/update_custom_property, params {itemId, name, value}.
        """
        self.ensure_login()
        return self.call("item/update_custom_property", {"itemId": int(item_id), "name": str(name), "value": str(value or "")})

    def update_custom_field(self, item_id: int, field_id: int, call_mode: str, name: str, value: str) -> dict:
        """Create/update/delete Wialon custom field.
        For create, Wialon ignores id and generates field id itself.
        """
        self.ensure_login()
        return self.call("item/update_custom_field", {
            "itemId": int(item_id),
            "id": int(field_id or 0),
            "callMode": str(call_mode),
            "n": str(name),
            "v": str(value or ""),
        })

def normalize_plate(value: str | None) -> str:
    return re.sub(r"[^0-9A-ZА-Я]", "", str(value or "").upper())


def _cell_value(cell):
    if isinstance(cell, dict):
        return cell.get("t") or cell.get("v") or cell.get("value") or ""
    return cell


def parse_duration_hours(value):
    """Parse Wialon duration values to hours. Examples: 8:08:06 -> 8.135, 0:00:00 -> 0."""
    if value is None:
        return 0.0
    if isinstance(value, dict):
        value = _cell_value(value)
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    s = str(value).strip()
    if not s:
        return 0.0
    if re.match(r"^\d{1,6}:\d{2}(:\d{2})?$", s):
        parts = [int(p) for p in s.split(":")]
        if len(parts) == 3:
            h, m, sec = parts
            return h + m / 60 + sec / 3600
        if len(parts) == 2:
            h, m = parts
            return h + m / 60
    h = re.search(r"(\d+(?:[\.,]\d+)?)\s*(?:ч|h|saat)", s, flags=re.I)
    m = re.search(r"(\d+(?:[\.,]\d+)?)\s*(?:м|min|dk)", s, flags=re.I)
    if h or m:
        return (float(h.group(1).replace(",", ".")) if h else 0) + (float(m.group(1).replace(",", ".")) / 60 if m else 0)
    return parse_float(s) or 0.0


def parse_float(value):
    if value is None:
        return None
    if isinstance(value, dict):
        value = _cell_value(value)
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    s = str(value).strip().replace("%", "").replace(" ", "").replace(",", ".")
    if not s:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def parse_percent(value):
    v = parse_float(value)
    if v is None:
        return None
    # Wialon may return >100 for shifts if report divides by planned duration differently.
    # Keep it, but ignore obviously broken values from wrong columns.
    if abs(v) > 500:
        return None
    return v


def _extract_columns(exec_payload: dict, table_index: int) -> list[str]:
    rr = exec_payload.get("reportResult") or exec_payload
    tables = rr.get("tables") or []
    if table_index >= len(tables):
        return []
    table = tables[table_index]
    cols = table.get("columns") or table.get("cols") or []
    if isinstance(cols, str):
        return [c.strip() for c in cols.split(",")]
    if isinstance(cols, list):
        out = []
        for c in cols:
            if isinstance(c, dict):
                out.append(str(c.get("label") or c.get("name") or c.get("n") or ""))
            else:
                out.append(str(c))
        return out
    return []


def flatten_rows(rows_payload: dict | list) -> list[list]:
    rows = rows_payload if isinstance(rows_payload, list) else rows_payload.get("rows", [])
    if not isinstance(rows, list):
        return []
    out = []
    def walk(items):
        for row in items:
            if isinstance(row, dict):
                if "c" in row and isinstance(row.get("c"), list):
                    out.append([_cell_value(c) for c in row.get("c", [])])
                if isinstance(row.get("r"), list):
                    walk(row["r"])
            elif isinstance(row, list):
                out.append([_cell_value(c) for c in row])
    walk(rows)
    return out


def col_index(value, default: int | None = None) -> int | None:
    """Settings can be numeric index as text/int. Non-numeric admin values fall back to defaults."""
    if value is None:
        return default
    try:
        return int(value)
    except Exception:
        return default


def cell(row: list, idx: int | None):
    if idx is None or idx < 0 or idx >= len(row):
        return None
    return row[idx]


def parse_report_metrics(exec_payload: dict, rows_payload: dict, table_index: int = 0, mapping: dict | None = None, max_shift_hours: float | None = None) -> dict:
    """Parse one-row Wialon report result using explicit column indexes.
    Expected Wialon table from your sample:
      0 object name, 1 plate, 2 engine hours HH:MM:SS, 3 useful work HH:MM:SS,
      4 engine %, 5 mechanism %, 6 department, 7 type.
    """
    columns = _extract_columns(exec_payload, table_index)
    rows = flatten_rows(rows_payload)
    sample_rows = rows[:3]

    # Explicit defaults for the current api_biai report.
    mapping = mapping or {}
    plate_i = col_index(mapping.get("plate_col"), 1)
    engine_i = col_index(mapping.get("engine_hours_col"), 2)
    useful_i = col_index(mapping.get("useful_work_col"), 3)
    engine_pct_i = col_index(mapping.get("engine_percent_col"), 4)
    mech_pct_i = col_index(mapping.get("mechanism_percent_col"), 5)
    vehicle_type_i = 7  # Wialon api_biai column: vehicle type / тип техники

    engine_hours = 0.0
    useful_work_hours = 0.0
    engine_percent = None
    mechanism_percent = None
    matched_plate = None
    vehicle_type = None

    for row in rows:
        if not row:
            continue
        matched_plate = cell(row, plate_i) or cell(row, 0)
        if not vehicle_type:
            vehicle_type = cell(row, vehicle_type_i)
        engine_hours += parse_duration_hours(cell(row, engine_i))
        useful_work_hours += parse_duration_hours(cell(row, useful_i))
        # For percent-like columns, if report has multiple rows, average only non-null values.
        ep = parse_percent(cell(row, engine_pct_i))
        mp = parse_percent(cell(row, mech_pct_i))
        if ep is not None:
            engine_percent = ep if engine_percent is None else (engine_percent + ep) / 2
        if mp is not None:
            mechanism_percent = mp if mechanism_percent is None else (mechanism_percent + mp) / 2

    warning = None
    if max_shift_hours and engine_hours > max_shift_hours + 0.25:
        warning = f"Моточасы {engine_hours:.2f} больше длительности смены {max_shift_hours:.2f}. Проверь интервал 1С или шаблон Wialon."

    return {
        "engine_hours": round(engine_hours, 4),
        "useful_work_hours": round(useful_work_hours, 4),
        "engine_work_percent": engine_percent,
        "mechanism_work_percent": mechanism_percent,
        "matched_plate": matched_plate,
        "vehicle_type": str(vehicle_type).strip() if vehicle_type else None,
        "columns": columns,
        "row_count": len(rows),
        "sample_rows": sample_rows,
        "mapping": {"plate_col": plate_i, "engine_hours_col": engine_i, "useful_work_col": useful_i, "engine_percent_col": engine_pct_i, "mechanism_percent_col": mech_pct_i},
        "warning": warning,
    }


def parse_report_rows_by_plate(exec_payload: dict, rows_payload: dict, table_index: int = 0, mapping: dict | None = None, max_shift_hours: float | None = None) -> dict[str, dict]:
    """Parse a group report result into {plate: metrics}.
    Expected api_biai table: 0 object name, 1 plate, 2 engine hours, 3 useful work, 4 engine %, 5 mechanism %.
    If plate column is empty, fallback to object name and extract normalized plate from it.
    """
    columns = _extract_columns(exec_payload, table_index)
    rows = flatten_rows(rows_payload)
    mapping = mapping or {}
    plate_i = col_index(mapping.get("plate_col"), 1)
    engine_i = col_index(mapping.get("engine_hours_col"), 2)
    useful_i = col_index(mapping.get("useful_work_col"), 3)
    engine_pct_i = col_index(mapping.get("engine_percent_col"), 4)
    mech_pct_i = col_index(mapping.get("mechanism_percent_col"), 5)
    vehicle_type_i = 7  # Wialon api_biai column: vehicle type / тип техники

    by_plate: dict[str, dict] = {}
    for row in rows:
        if not row:
            continue
        raw_plate = cell(row, plate_i) or cell(row, 0)
        plate = normalize_plate(raw_plate)
        if not plate:
            continue
        engine_hours = parse_duration_hours(cell(row, engine_i))
        useful_work_hours = parse_duration_hours(cell(row, useful_i))
        ep = parse_percent(cell(row, engine_pct_i))
        mp = parse_percent(cell(row, mech_pct_i))
        item = by_plate.setdefault(plate, {
            "engine_hours": 0.0,
            "useful_work_hours": 0.0,
            "engine_percent_values": [],
            "mechanism_percent_values": [],
            "vehicle_type": None,
            "rows": [],
        })
        item["engine_hours"] += engine_hours
        item["useful_work_hours"] += useful_work_hours
        vt = cell(row, vehicle_type_i)
        if vt and not item.get("vehicle_type"):
            item["vehicle_type"] = str(vt).strip()
        if ep is not None:
            item["engine_percent_values"].append(ep)
        if mp is not None:
            item["mechanism_percent_values"].append(mp)
        item["rows"].append(row)

    out = {}
    for plate, item in by_plate.items():
        engine_hours = item["engine_hours"]
        warning = None
        if max_shift_hours and engine_hours > max_shift_hours + 0.25:
            warning = f"Моточасы {engine_hours:.2f} больше длительности смены {max_shift_hours:.2f}. Проверь интервал 1С или шаблон Wialon."
        eps = item["engine_percent_values"]
        mps = item["mechanism_percent_values"]
        out[plate] = {
            "engine_hours": round(engine_hours, 4),
            "useful_work_hours": round(item["useful_work_hours"], 4),
            "engine_work_percent": round(sum(eps) / len(eps), 4) if eps else None,
            "mechanism_work_percent": round(sum(mps) / len(mps), 4) if mps else None,
            "vehicle_type": item.get("vehicle_type"),
            "columns": columns,
            "row_count": len(item["rows"]),
            "sample_rows": item["rows"][:3],
            "mapping": {"plate_col": plate_i, "engine_hours_col": engine_i, "useful_work_col": useful_i, "engine_percent_col": engine_pct_i, "mechanism_percent_col": mech_pct_i},
            "warning": warning,
        }
    return out
