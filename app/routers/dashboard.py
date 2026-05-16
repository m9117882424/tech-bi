from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Vehicle, WorkShift, WialonMetric, ExcludedVehicle

router = APIRouter(prefix="/dashboard", tags=["dashboard"])
templates = Jinja2Templates(directory="app/templates")

LUNCH_BREAK_HOURS = 1.0


def _hours_between(start: datetime | None, end: datetime | None) -> float:
    if not start or not end:
        return 0.0
    seconds = (end - start).total_seconds()
    if seconds <= 0:
        return 0.0
    return round(seconds / 3600, 2)



def _special_work_hours(ws: WorkShift | None) -> float:
    if not ws:
        return 0.0
    return max(_flt(getattr(ws, "special_work_hours", 0)), 0.0)


def _lunch_break_hours(ws: WorkShift | None) -> float:
    """Fixed lunch break excluded from KPI denominator."""
    if not ws:
        return 0.0
    base_plus_special = _hours_between(ws.departure_at, ws.return_at) + _special_work_hours(ws)
    return LUNCH_BREAK_HOURS if base_plus_special > LUNCH_BREAK_HOURS else 0.0


def _planned_hours(ws: WorkShift | None) -> float:
    """1C effective shift duration for KPI denominators.

    Formula: return_at - departure_at + special_work_hours from the 1C column
    "Путевой лист.Задание.Время спец работы до контроля (СБ)" - 1 hour lunch break.
    """
    if not ws:
        return 0.0
    value = _hours_between(ws.departure_at, ws.return_at) + _special_work_hours(ws) - _lunch_break_hours(ws)
    return round(max(value, 0.0), 2)

def _flt(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except Exception:
        return 0.0


def _pct(part: float, total: float, cap: float | None = 100.0) -> float:
    if not total:
        return 0.0
    value = part / total * 100
    if cap is not None:
        value = min(value, cap)
    return round(value, 2)


def _avg(values: list[float]) -> float:
    clean = [v for v in values if v is not None]
    if not clean:
        return 0.0
    return round(sum(clean) / len(clean), 2)


def _base_rows(
    db: Session,
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    department: str | None = None,
    vehicle_type: str | None = None,
):
    excluded_subq = db.query(ExcludedVehicle.plate).filter(ExcludedVehicle.is_active == True).subquery()
    q = (
        db.query(Vehicle, WorkShift, WialonMetric)
        .join(WorkShift, WorkShift.vehicle_id == Vehicle.id)
        .outerjoin(WialonMetric, WialonMetric.shift_id == WorkShift.id)
        .filter(~Vehicle.plate.in_(excluded_subq))
    )

    if date_from:
        q = q.filter(WorkShift.shift_date >= date_from)
    if date_to:
        q = q.filter(WorkShift.shift_date <= date_to)
    if shift and shift != "all":
        q = q.filter(WorkShift.shift_type == shift)
    if owner:
        q = q.filter(Vehicle.owner == owner)
    if department:
        q = q.filter(WorkShift.contractor_department == department)
    if vehicle_type:
        q = q.filter(Vehicle.vehicle_type == vehicle_type)

    return q.order_by(WorkShift.shift_date.desc(), Vehicle.plate.asc()).all()


def _nonzero_engine_rows(rows):
    """Rows used for management dashboard/export.
    Fully zero engine-hour rows are excluded from KPI and Excel.
    Missing Wialon metrics are also excluded because engine_hours is effectively zero/unknown.
    """
    return [r for r in rows if r[2] is not None and _flt(r[2].engine_hours) > 0]


def _aggregate(rows, group_getter=None):
    groups: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "key": "—",
        "units_set": set(),
        "shifts": 0,
        "synced_shifts": 0,
        "planned_hours": 0.0,
        "engine_hours": 0.0,
        "useful_work_hours": 0.0,
        "engine_percents": [],
        "mechanism_percents": [],
        "missing_wialon": 0,
    })

    for vehicle, shift, metric in rows:
        key = group_getter(vehicle, shift, metric) if group_getter else "total"
        key = key or "—"
        g = groups[str(key)]
        g["key"] = str(key)
        g["units_set"].add(vehicle.id)
        g["shifts"] += 1
        g["planned_hours"] += _planned_hours(shift)
        if metric:
            g["synced_shifts"] += 1
            g["engine_hours"] += _flt(metric.engine_hours)
            g["useful_work_hours"] += _flt(metric.useful_work_hours)
            engine_pct = _row_percent(vehicle, shift, metric)
            mechanism_pct = _mechanism_row_percent(vehicle, shift, metric)
            if engine_pct is not None:
                g["engine_percents"].append(engine_pct)
            if mechanism_pct is not None:
                g["mechanism_percents"].append(mechanism_pct)
        else:
            g["missing_wialon"] += 1

    result = []
    for g in groups.values():
        planned = round(g["planned_hours"], 2)
        engine = round(g["engine_hours"], 2)
        useful = round(g["useful_work_hours"], 2)
        result.append({
            "key": g["key"],
            "units": len(g["units_set"]),
            "shifts": g["shifts"],
            "synced_shifts": g["synced_shifts"],
            "missing_wialon": g["missing_wialon"],
            "planned_hours": planned,
            "engine_hours": engine,
            "useful_work_hours": useful,
            "productivity_percent": _pct(engine, planned),
            "useful_productivity_percent": _pct(useful, planned),
            "engine_percent_avg": _avg(g["engine_percents"]),
            "mechanism_percent_avg": _avg(g["mechanism_percents"]),
        })
    return sorted(result, key=lambda x: x["engine_hours"], reverse=True)


@router.get("")
def dashboard_page(request: Request):
    return templates.TemplateResponse("dashboard.html", {"request": request})


@router.get("/filters")
def filters(db: Session = Depends(get_db)):
    excluded_subq = db.query(ExcludedVehicle.plate).filter(ExcludedVehicle.is_active == True).subquery()
    base = db.query(Vehicle).filter(~Vehicle.plate.in_(excluded_subq))
    owners = [x[0] for x in base.with_entities(Vehicle.owner).distinct().order_by(Vehicle.owner).all() if x[0]]
    departments = [x[0] for x in db.query(WorkShift.contractor_department).distinct().order_by(WorkShift.contractor_department).all() if x[0]]
    vehicle_types = [x[0] for x in base.with_entities(Vehicle.vehicle_type).distinct().order_by(Vehicle.vehicle_type).all() if x[0]]
    min_date = db.query(func.min(WorkShift.shift_date)).scalar()
    max_date = db.query(func.max(WorkShift.shift_date)).scalar()
    excluded_count = db.query(ExcludedVehicle).filter(ExcludedVehicle.is_active == True).count()
    return {
        "owners": owners,
        "departments": departments,
        "vehicle_types": vehicle_types,
        "min_date": str(min_date) if min_date else None,
        "max_date": str(max_date) if max_date else None,
        "excluded_count": excluded_count,
    }


@router.get("/summary")
def summary(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = Query("all"),
    owner: str | None = None,
    department: str | None = None,
    vehicle_type: str | None = None,
    db: Session = Depends(get_db),
):
    rows = _base_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    agg = _aggregate(rows)[0] if rows else {
        "units": 0, "shifts": 0, "synced_shifts": 0, "missing_wialon": 0,
        "planned_hours": 0, "engine_hours": 0, "useful_work_hours": 0,
        "productivity_percent": 0, "useful_productivity_percent": 0,
        "engine_percent_avg": 0, "mechanism_percent_avg": 0,
    }
    agg["rows"] = len(rows)
    return agg


@router.get("/by-owner")
def by_owner(date_from: date | None = None, date_to: date | None = None, shift: str = "all", owner: str | None = None, department: str | None = None, vehicle_type: str | None = None, db: Session = Depends(get_db)):
    rows = _base_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    return _aggregate(rows, lambda v, s, m: v.owner)


@router.get("/by-department")
def by_department(date_from: date | None = None, date_to: date | None = None, shift: str = "all", owner: str | None = None, department: str | None = None, vehicle_type: str | None = None, db: Session = Depends(get_db)):
    rows = _base_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    return _aggregate(rows, lambda v, s, m: s.contractor_department)


@router.get("/by-type")
def by_type(date_from: date | None = None, date_to: date | None = None, shift: str = "all", owner: str | None = None, department: str | None = None, vehicle_type: str | None = None, db: Session = Depends(get_db)):
    rows = _base_rows(db, date_from, date_to, shift, owner, department, vehicle_type)
    return _aggregate(rows, lambda v, s, m: v.vehicle_type)


@router.get("/useful-work")
def useful_work(date_from: date | None = None, date_to: date | None = None, shift: str = "all", owner: str | None = None, department: str | None = None, vehicle_type: str | None = None, db: Session = Depends(get_db)):
    rows = [r for r in _base_rows(db, date_from, date_to, shift, owner, department, vehicle_type) if r[2] and _flt(r[2].useful_work_hours) > 0]
    return _aggregate(rows, lambda v, s, m: v.vehicle_type)


@router.get("/details")
def details(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    department: str | None = None,
    vehicle_type: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    rows = _base_rows(db, date_from, date_to, shift, owner, department, vehicle_type)[:limit]
    result = []
    for vehicle, ws, metric in rows:
        planned = _planned_hours(ws)
        engine = _flt(metric.engine_hours) if metric else 0.0
        useful = _flt(metric.useful_work_hours) if metric else 0.0
        result.append({
            "shift_id": ws.id,
            "date": str(ws.shift_date) if ws.shift_date else None,
            "shift": ws.shift_type,
            "plate": vehicle.plate,
            "vehicle_type": vehicle.vehicle_type,
            "owner": vehicle.owner,
            "department": ws.contractor_department,
            "departure_at": ws.departure_at.isoformat() if ws.departure_at else None,
            "return_at": ws.return_at.isoformat() if ws.return_at else None,
            "base_interval_hours": _hours_between(ws.departure_at, ws.return_at),
            "special_work_hours": _special_work_hours(ws),
            "lunch_break_hours": _lunch_break_hours(ws),
            "planned_hours": planned,
            "engine_hours": round(engine, 2),
            "useful_work_hours": round(useful, 2),
            "productivity_percent": _pct(engine, planned),
            "useful_productivity_percent": _pct(useful, planned),
            "engine_percent": _row_percent(vehicle, ws, metric),
            "mechanism_percent": _mechanism_row_percent(vehicle, ws, metric),
            "has_wialon": bool(metric),
        })
    return result

# --- Simplified production dashboard endpoints ---
from io import BytesIO
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side


def _row_percent(vehicle: Vehicle, ws: WorkShift, metric: WialonMetric | None) -> float | None:
    """Primary production KPI for the simplified dashboard.

    Wialon provides factual engine hours only. Percent is always calculated
    from the effective 1C duration: return_at - departure_at + special_work_hours - 1 hour lunch break.
    Values are capped at 100 for management reporting.
    """
    if not metric:
        return None
    planned = _planned_hours(ws)
    if planned <= 0:
        return None
    return _pct(_flt(metric.engine_hours), planned)




def _mechanism_row_percent(vehicle: Vehicle, ws: WorkShift, metric: WialonMetric | None) -> float | None:
    if not metric:
        return None
    planned = _planned_hours(ws)
    if planned <= 0:
        return None
    return _pct(_flt(metric.useful_work_hours), planned)


def _department_shift_rows(rows):
    groups: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "department": "—",
        "units_set": set(),
        "day_values": [],
        "night_values": [],
        "all_values": [],
        "shifts": 0,
        "synced_shifts": 0,
    })
    for vehicle, ws, metric in rows:
        dep = ws.contractor_department or "—"
        g = groups[str(dep)]
        g["department"] = str(dep)
        g["units_set"].add(vehicle.id)
        g["shifts"] += 1
        p = _row_percent(vehicle, ws, metric)
        if p is not None:
            g["synced_shifts"] += 1
            g["all_values"].append(p)
            if ws.shift_type == "day":
                g["day_values"].append(p)
            elif ws.shift_type == "night":
                g["night_values"].append(p)
    result = []
    for g in groups.values():
        result.append({
            "department": g["department"],
            "units": len(g["units_set"]),
            "shifts": g["shifts"],
            "synced_shifts": g["synced_shifts"],
            "day_percent": _avg(g["day_values"]),
            "night_percent": _avg(g["night_values"]),
            "total_percent": _avg(g["all_values"]),
        })
    return sorted(result, key=lambda x: x["total_percent"], reverse=True)


@router.get("/departments")
def departments_simple(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    vehicle_type: str | None = None,
    db: Session = Depends(get_db),
):
    rows = _nonzero_engine_rows(_base_rows(db, date_from, date_to, shift, owner, None, vehicle_type))
    return _department_shift_rows(rows)


@router.get("/summary-simple")
def summary_simple(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    vehicle_type: str | None = None,
    db: Session = Depends(get_db),
):
    rows = _nonzero_engine_rows(_base_rows(db, date_from, date_to, shift, owner, None, vehicle_type))
    values_day, values_night, values_all = [], [], []
    units = set()
    synced = 0
    for vehicle, ws, metric in rows:
        units.add(vehicle.id)
        p = _row_percent(vehicle, ws, metric)
        if p is not None:
            synced += 1
            values_all.append(p)
            if ws.shift_type == "day": values_day.append(p)
            if ws.shift_type == "night": values_night.append(p)
    # Dashboard intentionally excludes rows where Wialon engine_hours == 0.
    return {
        "units": len(units),
        "shifts": len(rows),
        "synced_shifts": synced,
        "zero_engine_excluded": True,
        "day_percent": _avg(values_day),
        "night_percent": _avg(values_night),
        "total_percent": _avg(values_all),
    }


@router.get("/daily-units")
def daily_units(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    vehicle_type: str | None = None,
    db: Session = Depends(get_db),
):
    """Count working vehicles by date and shift.
    Only rows with Wialon engine_hours > 0 are counted.
    Respects the same filters as the management dashboard.
    """
    rows = _nonzero_engine_rows(_base_rows(db, date_from, date_to, shift, owner, None, vehicle_type))
    groups: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "date": "",
        "day_set": set(),
        "night_set": set(),
        "all_set": set(),
        "day_shifts": 0,
        "night_shifts": 0,
    })
    for vehicle, ws, metric in rows:
        key = str(ws.shift_date) if ws.shift_date else "—"
        g = groups[key]
        g["date"] = key
        g["all_set"].add(vehicle.id)
        if ws.shift_type == "day":
            g["day_set"].add(vehicle.id)
            g["day_shifts"] += 1
        elif ws.shift_type == "night":
            g["night_set"].add(vehicle.id)
            g["night_shifts"] += 1
    result = []
    for g in groups.values():
        result.append({
            "date": g["date"],
            "day_units": len(g["day_set"]),
            "night_units": len(g["night_set"]),
            "total_units": len(g["all_set"]),
            "day_shifts": g["day_shifts"],
            "night_shifts": g["night_shifts"],
        })
    return sorted(result, key=lambda x: x["date"])




# --- Advanced operational dashboard: motohours + equipment work ---

def _avg_nonzero(values: list[float]) -> float:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return 0.0
    return round(sum(vals) / len(vals), 2)


def _advanced_rows(
    db: Session,
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    department: str | None = None,
    vehicle_type: str | None = None,
    useful_only: bool = False,
):
    rows = _nonzero_engine_rows(_base_rows(db, date_from, date_to, shift, owner, department, vehicle_type))
    if useful_only:
        rows = [r for r in rows if r[2] is not None and _flt(r[2].useful_work_hours) > 0]
    return rows


def _split_shift_values(rows):
    data = {
        "day_engine": [], "night_engine": [], "all_engine": [],
        "day_useful": [], "night_useful": [], "all_useful": [],
        "day_useful_percent": [], "night_useful_percent": [], "all_useful_percent": [],
        "units": set(), "shifts": 0,
    }
    for vehicle, ws, metric in rows:
        if not metric:
            continue
        data["units"].add(vehicle.id)
        data["shifts"] += 1
        engine = _flt(metric.engine_hours)
        useful = _flt(metric.useful_work_hours)
        planned = _planned_hours(ws)
        useful_pct = _pct(useful, planned, cap=None) if planned else 0.0
        data["all_engine"].append(engine)
        data["all_useful"].append(useful)
        data["all_useful_percent"].append(useful_pct)
        if ws.shift_type == "day":
            data["day_engine"].append(engine)
            data["day_useful"].append(useful)
            data["day_useful_percent"].append(useful_pct)
        elif ws.shift_type == "night":
            data["night_engine"].append(engine)
            data["night_useful"].append(useful)
            data["night_useful_percent"].append(useful_pct)
    return data


@router.get("/ops")
def advanced_dashboard_page(request: Request):
    return templates.TemplateResponse("dashboard_ops.html", {"request": request})


@router.get("/ops/summary")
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
    useful_only = mode == "equipment"
    rows = _advanced_rows(db, date_from, date_to, shift, owner, department, vehicle_type, useful_only=useful_only)
    d = _split_shift_values(rows)
    return {
        "mode": mode,
        "units": len(d["units"]),
        "shifts": d["shifts"],
        "motor_hours": {
            "day_avg": _avg_nonzero(d["day_engine"]),
            "night_avg": _avg_nonzero(d["night_engine"]),
            "total_avg": _avg_nonzero(d["all_engine"]),
            "day_sum": round(sum(d["day_engine"]), 2),
            "night_sum": round(sum(d["night_engine"]), 2),
            "total_sum": round(sum(d["all_engine"]), 2),
        },
        "effective_work": {
            "day_avg": _avg_nonzero(d["day_useful"]),
            "night_avg": _avg_nonzero(d["night_useful"]),
            "total_avg": _avg_nonzero(d["all_useful"]),
            "day_sum": round(sum(d["day_useful"]), 2),
            "night_sum": round(sum(d["night_useful"]), 2),
            "total_sum": round(sum(d["all_useful"]), 2),
            "day_percent_avg": _avg_nonzero(d["day_useful_percent"]),
            "night_percent_avg": _avg_nonzero(d["night_useful_percent"]),
            "total_percent_avg": _avg_nonzero(d["all_useful_percent"]),
        },
    }


@router.get("/ops/charts")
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
    rows = _advanced_rows(db, date_from, date_to, shift, owner, department, vehicle_type, useful_only=(mode == "equipment"))
    groups: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "date": "", "day_engine": 0.0, "night_engine": 0.0, "total_engine": 0.0,
        "day_useful": 0.0, "night_useful": 0.0, "total_useful": 0.0,
        "day_units": set(), "night_units": set(), "total_units": set(),
    })
    for vehicle, ws, metric in rows:
        if not metric:
            continue
        key = str(ws.shift_date) if ws.shift_date else "—"
        g = groups[key]
        g["date"] = key
        engine = _flt(metric.engine_hours)
        useful = _flt(metric.useful_work_hours)
        g["total_engine"] += engine
        g["total_useful"] += useful
        g["total_units"].add(vehicle.id)
        if ws.shift_type == "day":
            g["day_engine"] += engine
            g["day_useful"] += useful
            g["day_units"].add(vehicle.id)
        elif ws.shift_type == "night":
            g["night_engine"] += engine
            g["night_useful"] += useful
            g["night_units"].add(vehicle.id)
    result = []
    for g in groups.values():
        result.append({
            "date": g["date"],
            "day_engine": round(g["day_engine"], 2),
            "night_engine": round(g["night_engine"], 2),
            "total_engine": round(g["total_engine"], 2),
            "day_useful": round(g["day_useful"], 2),
            "night_useful": round(g["night_useful"], 2),
            "total_useful": round(g["total_useful"], 2),
            "day_units": len(g["day_units"]),
            "night_units": len(g["night_units"]),
            "total_units": len(g["total_units"]),
        })
    return sorted(result, key=lambda x: x["date"])


@router.get("/ops/tree")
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
    rows = _advanced_rows(db, date_from, date_to, shift, owner, department, vehicle_type, useful_only=(mode == "equipment"))
    dates: dict[str, Any] = {}
    for vehicle, ws, metric in rows:
        if not metric:
            continue
        date_key = str(ws.shift_date) if ws.shift_date else "—"
        dep = ws.contractor_department or "—"
        vt = vehicle.vehicle_type or "—"
        plate = vehicle.plate or "—"
        d = dates.setdefault(date_key, {"date": date_key, "day_units": set(), "night_units": set(), "total_units": set(), "engine_hours": 0.0, "useful_work_hours": 0.0, "departments": {}})
        engine = _flt(metric.engine_hours)
        useful = _flt(metric.useful_work_hours)
        d["engine_hours"] += engine
        d["useful_work_hours"] += useful
        d["total_units"].add(vehicle.id)
        if ws.shift_type == "day": d["day_units"].add(vehicle.id)
        if ws.shift_type == "night": d["night_units"].add(vehicle.id)
        dep_obj = d["departments"].setdefault(dep, {"department": dep, "units": set(), "engine_hours": 0.0, "useful_work_hours": 0.0, "types": {}})
        dep_obj["units"].add(vehicle.id)
        dep_obj["engine_hours"] += engine
        dep_obj["useful_work_hours"] += useful
        type_obj = dep_obj["types"].setdefault(vt, {"vehicle_type": vt, "units": set(), "engine_hours": 0.0, "useful_work_hours": 0.0, "plates": {}})
        type_obj["units"].add(vehicle.id)
        type_obj["engine_hours"] += engine
        type_obj["useful_work_hours"] += useful
        plate_obj = type_obj["plates"].setdefault(plate, {"plate": plate, "engine_hours": 0.0, "useful_work_hours": 0.0, "shifts": 0, "shift_types": set()})
        plate_obj["engine_hours"] += engine
        plate_obj["useful_work_hours"] += useful
        plate_obj["shifts"] += 1
        plate_obj["shift_types"].add(ws.shift_type or "—")
    result = []
    for d in dates.values():
        departments = []
        for dep in d["departments"].values():
            types = []
            for typ in dep["types"].values():
                plates = []
                for plate in typ["plates"].values():
                    plates.append({
                        "plate": plate["plate"],
                        "engine_hours": round(plate["engine_hours"], 2),
                        "useful_work_hours": round(plate["useful_work_hours"], 2),
                        "shifts": plate["shifts"],
                        "shift_types": sorted(list(plate["shift_types"])),
                    })
                types.append({
                    "vehicle_type": typ["vehicle_type"],
                    "units": len(typ["units"]),
                    "engine_hours": round(typ["engine_hours"], 2),
                    "useful_work_hours": round(typ["useful_work_hours"], 2),
                    "plates": sorted(plates, key=lambda x: x["plate"]),
                })
            departments.append({
                "department": dep["department"],
                "units": len(dep["units"]),
                "engine_hours": round(dep["engine_hours"], 2),
                "useful_work_hours": round(dep["useful_work_hours"], 2),
                "types": sorted(types, key=lambda x: x["vehicle_type"]),
            })
        result.append({
            "date": d["date"],
            "day_units": len(d["day_units"]),
            "night_units": len(d["night_units"]),
            "total_units": len(d["total_units"]),
            "engine_hours": round(d["engine_hours"], 2),
            "useful_work_hours": round(d["useful_work_hours"], 2),
            "departments": sorted(departments, key=lambda x: x["department"]),
        })
    return sorted(result, key=lambda x: x["date"])


@router.get("/export/excel")
def export_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    vehicle_type: str | None = None,
    db: Session = Depends(get_db),
):
    """Excel export in operational format.

    В отчёт выводится только исходный процент из Wialon/расчёта.
    Отдельный столбец с ограничением до 100% убран.
    """
    from ..models import VehicleWialonLink

    def hours_to_hms(value: Any) -> str:
        try:
            total = int(round(float(value or 0) * 3600))
        except Exception:
            total = 0
        if total < 0:
            total = 0
        h = total // 3600
        m = (total % 3600) // 60
        sec = total % 60
        return f"{h}:{m:02d}:{sec:02d}"

    def shift_ru(value: str | None) -> str:
        if value == "day":
            return "день"
        if value == "night":
            return "ночь"
        return value or ""

    rows = _nonzero_engine_rows(_base_rows(db, date_from, date_to, shift, owner, None, vehicle_type))

    # Кеш связок 1С ↔ Wialon для названия группировки без N+1 запросов
    plates = [v.plate for v, _, _ in rows]
    links = {}
    if plates:
        for link in db.query(VehicleWialonLink).filter(VehicleWialonLink.plate_1c.in_(plates)).all():
            links[link.plate_1c] = link

    wb = Workbook()
    ws = wb.active
    ws.title = "Выгрузка"

    headers = [
        "Date",
        "День/Ночь",
        "Группировка",
        "Гос.Номер",
        "Моточасы/Motosaaterli",
        "Исходник\nдля\nПрод-ть",
        "Подразделение",
        "Тип техники",
    ]
    ws.append(headers)

    for vehicle, ws_shift, metric in sorted(rows, key=lambda r: (r[1].shift_date or date.min, r[0].plate or "")):
        engine_hours = _flt(metric.engine_hours) if metric else 0.0
        source_percent = None
        planned = _planned_hours(ws_shift)
        source_percent = round(_pct(engine_hours, planned, cap=None)) if planned else 0

        link = links.get(vehicle.plate)
        grouping = link.wialon_unit_name if link else f"{vehicle.plate}_{vehicle.vehicle_type or ''}".strip("_")
        dep = ws_shift.contractor_department or ""
        vtype = vehicle.vehicle_type or ""

        ws.append([
            ws_shift.shift_date,
            shift_ru(ws_shift.shift_type),
            grouping,
            vehicle.plate,
            hours_to_hms(engine_hours),
            source_percent,
            dep,
            vtype,
        ])

    # Styling close to the provided sample
    grey = PatternFill("solid", fgColor="D9D9D9")
    yellow = PatternFill("solid", fgColor="FFFF00")
    white = PatternFill("solid", fgColor="FFFFFF")
    thin_side = Side(style="thin", color="000000")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_font = Font(bold=True, color="000000")
    body_font = Font(name="Arial", size=10)

    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, min_col=1, max_col=8):
        for cell in row:
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.font = body_font

    for col_idx in range(1, 9):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = grey

    # Body fills: date and shift grey like the sample; productivity column white/yellow header only
    for r in range(2, ws.max_row + 1):
        ws.cell(r, 1).fill = grey
        ws.cell(r, 2).fill = grey
        ws.cell(r, 1).number_format = "DD.MM.YYYY"
        ws.cell(r, 6).number_format = "0"

    widths = {
        "A": 12,
        "B": 12,
        "C": 46,
        "D": 15,
        "E": 20,
        "F": 12,
        "G": 24,
        "H": 32,
    }
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    ws.row_dimensions[1].height = 44
    for r in range(2, ws.max_row + 1):
        ws.row_dimensions[r].height = 42

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:H{ws.max_row}"

    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    filename = "tech_productivity_export.xlsx"
    return StreamingResponse(
        bio,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

@router.get("/export/useful-excel")
def export_useful_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    shift: str = "all",
    owner: str | None = None,
    vehicle_type: str | None = None,
    db: Session = Depends(get_db),
):
    """Excel export for vehicles with useful-work sensor data.

    Rows are included only when:
    - Wialon metric exists;
    - engine_hours > 0;
    - useful_work_hours > 0.

    Format follows the provided sample, но без итоговых столбцов,
    где проценты ограничивались значением 100. В отчёте остаются
    только исходные проценты Wialon.
    """
    from ..models import VehicleWialonLink

    def hours_to_hms(value: Any) -> str:
        try:
            total = int(round(float(value or 0) * 3600))
        except Exception:
            total = 0
        if total < 0:
            total = 0
        h = total // 3600
        m = (total % 3600) // 60
        sec = total % 60
        return f"{h}:{m:02d}:{sec:02d}"

    def shift_ru(value: str | None) -> str:
        if value == "day":
            return "день"
        if value == "night":
            return "ночь"
        return value or ""

    def raw_percent(value: Any) -> int:
        try:
            return int(round(float(value or 0)))
        except Exception:
            return 0

    all_rows = _base_rows(db, date_from, date_to, shift, owner, None, vehicle_type)
    rows = [
        r for r in all_rows
        if r[2] is not None
        and _flt(r[2].engine_hours) > 0
        and _flt(r[2].useful_work_hours) > 0
    ]

    plates = [v.plate for v, _, _ in rows]
    links = {}
    if plates:
        for link in db.query(VehicleWialonLink).filter(VehicleWialonLink.plate_1c.in_(plates)).all():
            links[link.plate_1c] = link

    wb = Workbook()
    ws = wb.active
    ws.title = "Техника с ДУН"

    headers = [
        "Date",
        "День/Ночь",
        "Группировка",
        "Гос.Номер",
        "Моточасы/Motosaaterli",
        "Длительность полезной работы",
        "Расчёт ДВС от 1С+СБ,%",
        "Расчёт механизмов от 1С+СБ,%",
        "Подразделение",
        "Тип техники",
    ]
    ws.append(headers)

    for vehicle, ws_shift, metric in sorted(rows, key=lambda r: (r[1].shift_date or date.min, r[0].plate or "")):
        link = links.get(vehicle.plate)
        grouping = link.wialon_unit_name if link else f"{vehicle.plate}_{vehicle.vehicle_type or ''}".strip("_")
        dep = ws_shift.contractor_department or ""
        vtype = vehicle.vehicle_type or ""
        engine_src = round(_row_percent(vehicle, ws_shift, metric) or 0)
        mechanism_src = round(_mechanism_row_percent(vehicle, ws_shift, metric) or 0)

        ws.append([
            ws_shift.shift_date,
            shift_ru(ws_shift.shift_type),
            grouping,
            vehicle.plate,
            hours_to_hms(metric.engine_hours),
            hours_to_hms(metric.useful_work_hours),
            engine_src,
            mechanism_src,
            dep,
            vtype,
        ])

    grey = PatternFill("solid", fgColor="D9D9D9")
    yellow = PatternFill("solid", fgColor="FFFF00")
    thin_side = Side(style="thin", color="000000")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_font = Font(bold=True, color="000000")
    body_font = Font(name="Arial", size=10)

    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, min_col=1, max_col=10):
        for cell in row:
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.font = body_font

    for col_idx in range(1, 11):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = grey

    for r in range(2, ws.max_row + 1):
        ws.cell(r, 1).fill = grey
        ws.cell(r, 2).fill = grey
        ws.cell(r, 1).number_format = "DD.MM.YYYY"
        for c in (7, 8):
            ws.cell(r, c).number_format = "0"

    widths = {
        "A": 12,
        "B": 12,
        "C": 46,
        "D": 15,
        "E": 20,
        "F": 24,
        "G": 18,
        "H": 18,
        "I": 28,
        "J": 34,
    }
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    ws.row_dimensions[1].height = 46
    for r in range(2, ws.max_row + 1):
        ws.row_dimensions[r].height = 42

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:J{ws.max_row}"

    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    filename = "tech_useful_work_export.xlsx"
    return StreamingResponse(
        bio,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

