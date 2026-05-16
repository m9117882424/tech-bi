from __future__ import annotations

import os
from collections import defaultdict
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import WialonMetric
from .dashboard import (
    _advanced_rows,
    _base_rows,
    _flt,
    _planned_hours,
    _pct,
    _row_percent,
)

router = APIRouter(prefix="/dashboard/ops", tags=["ops-dashboard"])
templates = Jinja2Templates(directory="app/templates")


def _avg_or_none(values: list[float | None]) -> float | None:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 2)


def _safe_pct(part: float, total: float) -> float | None:
    if total <= 0:
        return None
    return _pct(part, total)


def _waybill_key(ws) -> str:
    ref = str(ws.waybill_ref or "").strip()
    return ref or f"shift:{ws.id}"


def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").strip().upper().split())


def _sensorless_type_names() -> set[str]:
    """Vehicle types that must never appear in the equipment-work tab.

    Optional .env override, comma-separated:
        OPS_NO_USEFUL_WORK_TYPES=ARAZÖZ/ABTOЦИСТЕРНА,VİDANJÖR/АССЕНИЗАТОР
    """
    raw = os.getenv("OPS_NO_USEFUL_WORK_TYPES", "")
    return {_norm_text(x) for x in raw.split(",") if _norm_text(x)}


def _is_sensorless_type(vehicle) -> bool:
    blocked = _sensorless_type_names()
    return bool(blocked and _norm_text(getattr(vehicle, "vehicle_type", "")) in blocked)


def _count_bucket(rows):
    data = {
        "units": set(),
        "waybills": set(),
        "day_waybills": set(),
        "night_waybills": set(),
    }
    for vehicle, ws, _metric in rows:
        key = _waybill_key(ws)
        data["units"].add(vehicle.id)
        data["waybills"].add(key)
        if ws.shift_type == "day":
            data["day_waybills"].add(key)
        elif ws.shift_type == "night":
            data["night_waybills"].add(key)
    return data


def _positive_percent_or_none(value: Any) -> float | None:
    """Return a displayable percent or None.

    Zero/empty percent values are treated as no data for this operational
    dashboard: rows without a real Wialon metric must not create 0%/phantom
    aggregates on collapsed levels.
    """
    if value is None:
        return None
    v = min(_flt(value), 100.0)
    return round(v, 2) if v > 0 else None


def _has_effective_engine_metric(metric: WialonMetric | None) -> bool:
    if not metric:
        return False
    return _flt(metric.engine_hours) > 0


def _engine_percent(vehicle, ws, metric: WialonMetric | None) -> float | None:
    if not _has_effective_engine_metric(metric):
        return None
    value = _row_percent(vehicle, ws, metric)
    return _positive_percent_or_none(value)


def _has_useful_work_data(vehicle, metric: WialonMetric | None) -> bool:
    """Return True only when useful-work data should be shown.

    Equipment mode must contain only vehicles that can physically produce useful
    work KPI. Vehicles without useful-work sensors are excluded from the entire
    equipment tab, even if they have valid engine/DVS data.

    Primary rule: Vehicle.has_useful_work_sensor means the vehicle is eligible for
    useful-work KPI, including a real 0% value. Fallback rule: if the flag has not
    been filled yet, positive Wialon useful-work values are still shown. Optional
    OPS_NO_USEFUL_WORK_TYPES in .env can hard-exclude whole sensorless types.
    """
    if _is_sensorless_type(vehicle):
        return False
    if not metric:
        return False
    if bool(getattr(vehicle, "has_useful_work_sensor", False)):
        return True
    if _flt(metric.useful_work_hours) > 0:
        return True
    return False


def _equipment_rows(rows):
    """Rows allowed in the equipment/useful-work dashboard mode.

    This intentionally filters the whole row, not only useful-work columns: when
    the user opens "Работа оборудования", sensorless equipment should not appear
    just because it has DVS metrics.
    """
    return [r for r in rows if _has_useful_work_data(r[0], r[2])]


def _mechanism_percent(vehicle, ws, metric: WialonMetric | None) -> float | None:
    """Useful/equipment-work percent.

    Vehicles without a useful-work sensor and without useful-work data return None,
    not 0. This keeps the report from drawing artificial zeros.
    """
    if not _has_useful_work_data(vehicle, metric):
        return None
    planned = _planned_hours(ws)
    return _positive_percent_or_none(_safe_pct(_flt(metric.useful_work_hours), planned))


def _base_filtered_rows(db: Session, date_from, date_to, shift, owner, department, vehicle_type):
    return _base_rows(db, date_from, date_to, shift, owner, department, vehicle_type)


def _percent_rows(db: Session, date_from, date_to, shift, owner, department, vehicle_type):
    # Same policy as the main dashboard: rows with fully zero/missing engine time
    # are not part of efficiency averages. Useful-work zeros are shown only for
    # vehicles marked as having useful-work sensors.
    return _advanced_rows(db, date_from, date_to, shift, owner, department, vehicle_type, useful_only=False)


def _metric_bucket() -> dict[str, list[float]]:
    return {
        "engine_day_values": [],
        "engine_night_values": [],
        "engine_total_values": [],
        "mechanism_day_values": [],
        "mechanism_night_values": [],
        "mechanism_total_values": [],
    }


def _push_metric_values(bucket: dict[str, Any], shift_type: str | None, engine_pct: float | None, mechanism_pct: float | None) -> None:
    if engine_pct is not None:
        bucket["engine_total_values"].append(engine_pct)
        if shift_type == "day":
            bucket["engine_day_values"].append(engine_pct)
        elif shift_type == "night":
            bucket["engine_night_values"].append(engine_pct)
    if mechanism_pct is not None:
        bucket["mechanism_total_values"].append(mechanism_pct)
        if shift_type == "day":
            bucket["mechanism_day_values"].append(mechanism_pct)
        elif shift_type == "night":
            bucket["mechanism_night_values"].append(mechanism_pct)


def _metric_payload(bucket: dict[str, Any]) -> dict[str, float | None]:
    return {
        "engine_day_percent": _avg_or_none(bucket.get("engine_day_values", [])),
        "engine_night_percent": _avg_or_none(bucket.get("engine_night_values", [])),
        "engine_total_percent": _avg_or_none(bucket.get("engine_total_values", [])),
        "mechanism_day_percent": _avg_or_none(bucket.get("mechanism_day_values", [])),
        "mechanism_night_percent": _avg_or_none(bucket.get("mechanism_night_values", [])),
        "mechanism_total_percent": _avg_or_none(bucket.get("mechanism_total_values", [])),
    }


def _split_shift_values(percent_rows, count_rows):
    count_data = _count_bucket(count_rows)
    data = _metric_bucket()
    data.update({
        "units": count_data["units"],
        "waybills": count_data["waybills"],
        "day_waybills": count_data["day_waybills"],
        "night_waybills": count_data["night_waybills"],
    })
    for vehicle, ws, metric in percent_rows:
        _push_metric_values(data, ws.shift_type, _engine_percent(vehicle, ws, metric), _mechanism_percent(vehicle, ws, metric))
    return data


@router.get("")
def ops_dashboard_page(request: Request):
    return templates.TemplateResponse("dashboard_ops.html", {"request": request})


@router.get("/")
def ops_dashboard_page_slash(request: Request):
    return templates.TemplateResponse("dashboard_ops.html", {"request": request})


@router.get("/summary")
def ops_summary(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    department: str | None = None,
    vehicle_type: str | None = None,
    mode: str = Query("motohours"),
    db: Session = Depends(get_db),
):
    count_rows = _base_filtered_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    percent_rows = _percent_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    if mode == "equipment":
        count_rows = _equipment_rows(count_rows)
        percent_rows = _equipment_rows(percent_rows)
    d = _split_shift_values(percent_rows, count_rows)
    payload = _metric_payload(d)
    engine = {
        "day_percent": payload["engine_day_percent"],
        "night_percent": payload["engine_night_percent"],
        "total_percent": payload["engine_total_percent"],
    }
    mechanism = {
        "day_percent": payload["mechanism_day_percent"],
        "night_percent": payload["mechanism_night_percent"],
        "total_percent": payload["mechanism_total_percent"],
    }
    active = mechanism if mode == "equipment" else engine
    return {
        "mode": mode,
        "units": len(d["units"]),
        "shifts": len(d["waybills"]),
        "day_shifts": len(d["day_waybills"]),
        "night_shifts": len(d["night_waybills"]),
        "engine_work": engine,
        "mechanism_work": mechanism,
        "active": active,
    }


@router.get("/charts")
def ops_charts(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    department: str | None = None,
    vehicle_type: str | None = None,
    mode: str = Query("motohours"),
    db: Session = Depends(get_db),
):
    count_rows = _base_filtered_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    percent_rows = _percent_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    if mode == "equipment":
        count_rows = _equipment_rows(count_rows)
        percent_rows = _equipment_rows(percent_rows)
    groups: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "date": "",
        **_metric_bucket(),
        "day_units": set(), "night_units": set(), "total_units": set(),
        "waybills": set(), "day_waybills": set(), "night_waybills": set(),
    })

    for vehicle, ws, _metric in count_rows:
        key = str(ws.shift_date) if ws.shift_date else "—"
        g = groups[key]
        g["date"] = key
        wb = _waybill_key(ws)
        g["total_units"].add(vehicle.id)
        g["waybills"].add(wb)
        if ws.shift_type == "day":
            g["day_units"].add(vehicle.id)
            g["day_waybills"].add(wb)
        elif ws.shift_type == "night":
            g["night_units"].add(vehicle.id)
            g["night_waybills"].add(wb)

    for vehicle, ws, metric in percent_rows:
        key = str(ws.shift_date) if ws.shift_date else "—"
        g = groups[key]
        g["date"] = key
        _push_metric_values(g, ws.shift_type, _engine_percent(vehicle, ws, metric), _mechanism_percent(vehicle, ws, metric))

    result = []
    for g in groups.values():
        payload = _metric_payload(g)
        active_day = payload["mechanism_day_percent"] if mode == "equipment" else payload["engine_day_percent"]
        active_night = payload["mechanism_night_percent"] if mode == "equipment" else payload["engine_night_percent"]
        active_total = payload["mechanism_total_percent"] if mode == "equipment" else payload["engine_total_percent"]
        result.append({
            "date": g["date"],
            **payload,
            "day_percent": active_day,
            "night_percent": active_night,
            "total_percent": active_total,
            "day_units": len(g["day_units"]),
            "night_units": len(g["night_units"]),
            "total_units": len(g["total_units"]),
            "day_shifts": len(g["day_waybills"]),
            "night_shifts": len(g["night_waybills"]),
            "total_shifts": len(g["waybills"]),
        })
    return sorted(result, key=lambda x: x["date"])


@router.get("/tree")
def ops_tree(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    department: str | None = None,
    vehicle_type: str | None = None,
    mode: str = Query("motohours"),
    db: Session = Depends(get_db),
):
    rows = _base_filtered_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    if mode == "equipment":
        rows = _equipment_rows(rows)
    dates: dict[str, Any] = {}
    for vehicle, ws, metric in rows:
        date_key = str(ws.shift_date) if ws.shift_date else "—"
        dep = ws.contractor_department or "—"
        vt = vehicle.vehicle_type or "—"
        plate = vehicle.plate or "—"
        wb = _waybill_key(ws)
        engine_pct = _engine_percent(vehicle, ws, metric)
        mechanism_pct = _mechanism_percent(vehicle, ws, metric)

        d = dates.setdefault(date_key, {
            "date": date_key,
            "day_units": set(), "night_units": set(), "total_units": set(),
            "waybills": set(), "day_waybills": set(), "night_waybills": set(),
            **_metric_bucket(),
            "departments": {},
        })
        d["total_units"].add(vehicle.id)
        d["waybills"].add(wb)
        if ws.shift_type == "day":
            d["day_units"].add(vehicle.id)
            d["day_waybills"].add(wb)
        elif ws.shift_type == "night":
            d["night_units"].add(vehicle.id)
            d["night_waybills"].add(wb)
        _push_metric_values(d, ws.shift_type, engine_pct, mechanism_pct)

        dep_obj = d["departments"].setdefault(dep, {
            "department": dep,
            "units": set(), "waybills": set(),
            **_metric_bucket(),
            "types": {},
        })
        dep_obj["units"].add(vehicle.id)
        dep_obj["waybills"].add(wb)
        _push_metric_values(dep_obj, ws.shift_type, engine_pct, mechanism_pct)

        type_obj = dep_obj["types"].setdefault(vt, {
            "vehicle_type": vt,
            "units": set(), "waybills": set(),
            **_metric_bucket(),
            "plates": {},
        })
        type_obj["units"].add(vehicle.id)
        type_obj["waybills"].add(wb)
        _push_metric_values(type_obj, ws.shift_type, engine_pct, mechanism_pct)

        plate_obj = type_obj["plates"].setdefault(plate, {
            "plate": plate,
            **_metric_bucket(),
            "waybills": set(),
            "shift_types": set(),
            "has_useful_work_sensor": bool(getattr(vehicle, "has_useful_work_sensor", False)),
        })
        _push_metric_values(plate_obj, ws.shift_type, engine_pct, mechanism_pct)
        plate_obj["waybills"].add(wb)
        plate_obj["shift_types"].add(ws.shift_type or "—")
        if _has_useful_work_data(vehicle, metric):
            plate_obj["has_useful_work_sensor"] = True

    result = []
    for d in dates.values():
        departments = []
        for dep in d["departments"].values():
            types = []
            for typ in dep["types"].values():
                plates = []
                for plate in typ["plates"].values():
                    payload = _metric_payload(plate)
                    plates.append({
                        "plate": plate["plate"],
                        **payload,
                        "engine_percent": payload["engine_total_percent"],
                        "mechanism_percent": payload["mechanism_total_percent"],
                        "percent": payload["mechanism_total_percent"] if mode == "equipment" else payload["engine_total_percent"],
                        "shifts": len(plate["waybills"]),
                        "shift_types": sorted(list(plate["shift_types"])),
                        "has_useful_work_sensor": plate["has_useful_work_sensor"],
                    })
                typ_payload = _metric_payload(typ)
                types.append({
                    "vehicle_type": typ["vehicle_type"],
                    "units": len(typ["units"]),
                    "shifts": len(typ["waybills"]),
                    **typ_payload,
                    "engine_percent": typ_payload["engine_total_percent"],
                    "mechanism_percent": typ_payload["mechanism_total_percent"],
                    "percent": typ_payload["mechanism_total_percent"] if mode == "equipment" else typ_payload["engine_total_percent"],
                    "plates": sorted(plates, key=lambda x: x["plate"]),
                })
            dep_payload = _metric_payload(dep)
            departments.append({
                "department": dep["department"],
                "units": len(dep["units"]),
                "shifts": len(dep["waybills"]),
                **dep_payload,
                "engine_percent": dep_payload["engine_total_percent"],
                "mechanism_percent": dep_payload["mechanism_total_percent"],
                "percent": dep_payload["mechanism_total_percent"] if mode == "equipment" else dep_payload["engine_total_percent"],
                "types": sorted(types, key=lambda x: x["vehicle_type"]),
            })
        d_payload = _metric_payload(d)
        result.append({
            "date": d["date"],
            "day_units": len(d["day_units"]),
            "night_units": len(d["night_units"]),
            "total_units": len(d["total_units"]),
            "day_shifts": len(d["day_waybills"]),
            "night_shifts": len(d["night_waybills"]),
            "shifts": len(d["waybills"]),
            **d_payload,
            "engine_percent": d_payload["engine_total_percent"],
            "mechanism_percent": d_payload["mechanism_total_percent"],
            "percent": d_payload["mechanism_total_percent"] if mode == "equipment" else d_payload["engine_total_percent"],
            "departments": sorted(departments, key=lambda x: x["department"]),
        })
    return sorted(result, key=lambda x: x["date"])
