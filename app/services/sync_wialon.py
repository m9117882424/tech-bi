import json
import os
from datetime import datetime, timedelta
from collections import defaultdict
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.exc import IntegrityError

from ..models import (
    Vehicle,
    VehicleWialonLink,
    WorkShift,
    WialonMetric,
    WialonReportSetting,
    ExcludedVehicle,
    WialonSyncError,
)
from .wialon import WialonClient, parse_report_metrics, parse_report_rows_by_plate


SYNC_CONTROL = {
    "stop_requested": False,
    "last_action": "idle",
    "last_updated_at": None,
}

LUNCH_BREAK_HOURS = 1.0


def request_sync_stop() -> None:
    SYNC_CONTROL["stop_requested"] = True
    SYNC_CONTROL["last_action"] = "stop_requested"
    SYNC_CONTROL["last_updated_at"] = datetime.now().isoformat(timespec="seconds")


def reset_sync_stop() -> None:
    SYNC_CONTROL["stop_requested"] = False
    SYNC_CONTROL["last_action"] = "running"
    SYNC_CONTROL["last_updated_at"] = datetime.now().isoformat(timespec="seconds")


def is_sync_stop_requested() -> bool:
    return bool(SYNC_CONTROL.get("stop_requested"))


def get_sync_control_state() -> dict:
    return dict(SYNC_CONTROL)


def normalize_plate(plate: str | None) -> str:
    return (plate or "").strip().upper().replace(" ", "")


def is_plate_excluded(db: Session, plate: str) -> bool:
    normalized = normalize_plate(plate)
    if not normalized:
        return False
    return db.query(ExcludedVehicle).filter(
        ExcludedVehicle.plate == normalized,
        ExcludedVehicle.is_active == True,
    ).first() is not None


def get_client() -> WialonClient:
    base_url = os.getenv("WIALON_BASE_URL")
    token = os.getenv("WIALON_TOKEN")
    if not base_url or not token or token == "put_wialon_token_here":
        raise ValueError("Заполни WIALON_BASE_URL и WIALON_TOKEN в .env")
    return WialonClient(base_url, token)



def _flt(value) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except Exception:
        return 0.0


def _shift_special_work_hours(shift: WorkShift) -> float:
    return max(_flt(getattr(shift, "special_work_hours", 0)), 0.0)


def _shift_report_interval(shift: WorkShift) -> tuple[datetime | None, datetime | None, float, float, float, float, float]:
    """Return Wialon request window and effective 1C duration.

    Wialon is requested for the full observable interval:
        departure_at -> return_at + special_work_hours.

    KPI denominator excludes a fixed lunch break:
        base_interval + special_work_hours - 1 hour lunch break.
    """
    start = shift.departure_at
    end = shift.return_at
    base_hours = 0.0
    if start and end and end > start:
        base_hours = (end - start).total_seconds() / 3600
    special_hours = _shift_special_work_hours(shift)
    report_end = end + timedelta(hours=special_hours) if end and special_hours > 0 else end
    report_window_hours = 0.0
    if start and report_end and report_end > start:
        report_window_hours = (report_end - start).total_seconds() / 3600
    lunch_hours = LUNCH_BREAK_HOURS if report_window_hours > LUNCH_BREAK_HOURS else 0.0
    effective_hours = max(report_window_hours - lunch_hours, 0.0)
    return start, report_end, effective_hours, base_hours, special_hours, lunch_hours, report_window_hours


def _calc_percent_from_1c(hours, effective_hours: float) -> float | None:
    if hours is None or effective_hours <= 0:
        return None
    return round(min((_flt(hours) / effective_hours) * 100, 100.0), 4)


def _apply_1c_percentages(parsed: dict, effective_hours: float) -> dict:
    """Override Wialon percent columns with BI formula based on 1C+SB-lunch time."""
    out = dict(parsed or {})
    out["engine_work_percent_wialon"] = out.get("engine_work_percent")
    out["mechanism_work_percent_wialon"] = out.get("mechanism_work_percent")
    out["engine_work_percent"] = _calc_percent_from_1c(out.get("engine_hours"), effective_hours)
    out["mechanism_work_percent"] = _calc_percent_from_1c(out.get("useful_work_hours"), effective_hours)
    out["percent_formula"] = "hours_from_wialon / (return_at - departure_at + special_work_hours_1c - 1h_lunch_break) * 100"
    return out

def _classify_error(message: str) -> str:
    msg = (message or "").lower()
    if "не найден объект" in msg or "unit_not_found" in msg:
        return "unit_not_found"
    if "wialon error" in msg:
        return "wialon_error"
    if "интервал" in msg:
        return "bad_interval"
    if "отчёт" in msg or "report" in msg:
        return "report_error"
    return "unknown"




def mark_shift_state(db: Session, shift: Optional[WorkShift], state: str, error: str | None = None) -> None:
    """Persist queue state for a waybill/shift.
    Normal sync only picks pending rows; failed rows wait for manual retry.
    """
    if not shift:
        return
    try:
        shift.sync_state = state
        shift.last_sync_at = datetime.now()
        shift.sync_attempts = int(shift.sync_attempts or 0) + 1
        if state == "synced":
            shift.last_sync_error = None
        elif error:
            shift.last_sync_error = str(error)[:4000]
        db.commit()
    except Exception:
        db.rollback()


def log_sync_error(db: Session, shift: Optional[WorkShift], plate: str, error: str, error_type: str | None = None) -> None:
    """Append-only error log by shift/vehicle. Commit is intentionally local and safe."""
    try:
        if shift:
            shift.sync_state = "failed"
            shift.last_sync_at = datetime.now()
            shift.sync_attempts = int(shift.sync_attempts or 0) + 1
            shift.last_sync_error = str(error)[:4000]
        item = WialonSyncError(
            shift_id=shift.id if shift else None,
            plate=normalize_plate(plate),
            error_type=error_type or _classify_error(error),
            error_message=str(error),
            is_resolved=False,
            created_at=datetime.now(),
        )
        db.add(item)
        db.commit()
    except Exception:
        db.rollback()


def resolve_shift_errors(db: Session, shift_id: int) -> None:
    try:
        db.query(WialonSyncError).filter(
            WialonSyncError.shift_id == shift_id,
            WialonSyncError.is_resolved == False,
        ).update({"is_resolved": True, "resolved_at": datetime.now()})
        shift = db.query(WorkShift).filter(WorkShift.id == shift_id).first()
        if shift:
            shift.sync_state = "synced"
            shift.last_sync_at = datetime.now()
            shift.last_sync_error = None
        db.commit()
    except Exception:
        db.rollback()


def preload_link_cache(db: Session) -> dict[str, VehicleWialonLink]:
    """Cache 1C plate -> Wialon unit link for this sync run.
    This eliminates repeated Wialon object searches when the same vehicle appears in many shifts.
    """
    links = db.query(VehicleWialonLink).filter(VehicleWialonLink.is_active == True).all()
    return {normalize_plate(x.plate_1c): x for x in links if normalize_plate(x.plate_1c)}


def get_or_create_link(
    db: Session,
    client: WialonClient,
    plate: str,
    link_cache: dict[str, VehicleWialonLink] | None = None,
) -> tuple[VehicleWialonLink | None, str | None]:
    plate = normalize_plate(plate)
    if not plate:
        return None, "Пустой госномер"

    if link_cache is not None and plate in link_cache:
        return link_cache[plate], None

    # Important: query by plate without is_active first. The unique constraint is on plate_1c,
    # so an inactive row must be reused/reactivated instead of inserted again.
    link = db.query(VehicleWialonLink).filter(VehicleWialonLink.plate_1c == plate).first()
    if link:
        link.is_active = True
        link.last_checked_at = datetime.now()
        db.commit()
        if link_cache is not None:
            link_cache[plate] = link
        return link, None

    unit = client.search_unit_by_plate(plate)
    if not unit:
        return None, f"Не найден объект Wialon по госномеру: {plate}"

    link = VehicleWialonLink(
        plate_1c=plate,
        wialon_unit_id=int(unit["id"]),
        wialon_unit_name=unit["name"],
        is_active=True,
        created_at=datetime.now(),
        last_checked_at=datetime.now(),
    )

    try:
        db.add(link)
        db.commit()
        db.refresh(link)
    except IntegrityError:
        # Race/retry-safe upsert behavior for SQLite/PostgreSQL-lite MVP.
        db.rollback()
        existing = db.query(VehicleWialonLink).filter(VehicleWialonLink.plate_1c == plate).first()
        if existing:
            existing.wialon_unit_id = int(unit["id"])
            existing.wialon_unit_name = unit["name"]
            existing.is_active = True
            existing.last_checked_at = datetime.now()
            db.commit()
            link = existing
        else:
            return None, f"Не удалось создать связку Wialon для {plate}"
    except Exception as e:
        db.rollback()
        return None, str(e)

    if link_cache is not None:
        link_cache[plate] = link
    return link, None


def sync_shift(
    db: Session,
    client: WialonClient,
    setting: WialonReportSetting,
    shift: WorkShift,
    link_cache: dict[str, VehicleWialonLink] | None = None,
) -> dict:
    plate = normalize_plate(shift.vehicle.plate)
    if is_plate_excluded(db, plate):
        mark_shift_state(db, shift, "skipped", "excluded_plate")
        return {"shift_id": shift.id, "plate": plate, "status": "skipped", "reason": "excluded_plate"}

    link, err = get_or_create_link(db, client, plate, link_cache=link_cache)
    if err:
        log_sync_error(db, shift, plate, err)
        return {"shift_id": shift.id, "plate": plate, "status": "error", "error": err}

    report_start, report_end, interval_hours, base_interval_hours, special_work_hours, lunch_break_hours, report_window_hours = _shift_report_interval(shift)
    if not interval_hours or interval_hours <= 0:
        err = f"Некорректный интервал смены: {shift.departure_at} — {shift.return_at}, спецработа СБ {special_work_hours:.2f} ч, обед {lunch_break_hours:.2f} ч"
        log_sync_error(db, shift, plate, err, "bad_interval")
        return {"shift_id": shift.id, "plate": plate, "status": "error", "error": err}
    if report_window_hours > 24:
        err = f"Слишком большой интервал запроса Wialon: {report_window_hours:.2f} часов. Проверь дату выезда/возврата и спецработу СБ в 1С."
        log_sync_error(db, shift, plate, err, "bad_interval")
        return {"shift_id": shift.id, "plate": plate, "status": "error", "error": err, "interval_hours": round(interval_hours, 2), "report_window_hours": round(report_window_hours, 2)}

    try:
        exec_payload = client.exec_report(
            setting.resource_id,
            setting.template_id,
            str(link.wialon_unit_id),
            report_start,
            report_end,
        )
        rows_payload = client.get_result_rows(setting.table_index or 0, 0, 9999)
        parsed = parse_report_metrics(
            exec_payload,
            rows_payload,
            setting.table_index or 0,
            mapping={
                "plate_col": setting.plate_col,
                "engine_hours_col": setting.engine_hours_col,
                "useful_work_col": setting.useful_work_col,
                "engine_percent_col": setting.engine_percent_col,
                "mechanism_percent_col": setting.mechanism_percent_col,
            },
            max_shift_hours=report_window_hours,
        )
        parsed = _apply_1c_percentages(parsed, interval_hours)

        metric = db.query(WialonMetric).filter(WialonMetric.shift_id == shift.id).first()
        if not metric:
            metric = WialonMetric(shift_id=shift.id)
            db.add(metric)

        metric.engine_hours = round(float(parsed.get("engine_hours") or 0), 2)
        metric.useful_work_hours = round(float(parsed.get("useful_work_hours") or 0), 2)
        metric.engine_work_percent = parsed.get("engine_work_percent")
        metric.mechanism_work_percent = parsed.get("mechanism_work_percent")
        # Source of truth for vehicle type is Wialon, not 1C.
        # 1C/dispatch file may contain outdated or generic type values.
        wialon_vehicle_type = (parsed.get("vehicle_type") or "").strip()
        if wialon_vehicle_type and shift.vehicle:
            shift.vehicle.vehicle_type = wialon_vehicle_type
        metric.raw_json = json.dumps(
            {
                "link": {"unit_id": link.wialon_unit_id, "unit_name": link.wialon_unit_name},
                "interval": {
                    "departure_at": shift.departure_at,
                    "return_at": shift.return_at,
                    "special_work_hours": special_work_hours,
                    "lunch_break_hours": lunch_break_hours,
                    "base_interval_hours": base_interval_hours,
                    "report_window_hours": report_window_hours,
                    "effective_interval_hours": interval_hours,
                    "wialon_report_from": report_start,
                    "wialon_report_to": report_end,
                },
                "parsed": parsed,
                "exec": exec_payload,
                "rows": rows_payload,
            },
            ensure_ascii=False,
            default=str,
        )
        db.commit()
        resolve_shift_errors(db, shift.id)

        return {
            "shift_id": shift.id,
            "plate": plate,
            "unit_id": link.wialon_unit_id,
            "unit_name": link.wialon_unit_name,
            "vehicle_type": shift.vehicle.vehicle_type if shift.vehicle else None,
            "status": "ok",
            "engine_hours": float(metric.engine_hours or 0),
            "useful_work_hours": float(metric.useful_work_hours or 0),
            "engine_percent": float(metric.engine_work_percent) if metric.engine_work_percent is not None else None,
            "mechanism_percent": float(metric.mechanism_work_percent) if metric.mechanism_work_percent is not None else None,
            "wialon_columns": parsed.get("columns"),
            "wialon_row_count": parsed.get("row_count"),
            "sample_rows": parsed.get("sample_rows"),
            "interval_from": report_start,
            "interval_to": report_end,
            "base_interval_hours": round(base_interval_hours or 0, 2),
            "special_work_hours": round(special_work_hours or 0, 2),
            "lunch_break_hours": round(lunch_break_hours or 0, 2),
            "report_window_hours": round(report_window_hours or 0, 2),
            "interval_hours": round(interval_hours or 0, 2),
            "mapping": parsed.get("mapping"),
            "warning": parsed.get("warning"),
            "from_cache": True if link_cache is not None and plate in link_cache else False,
        }
    except Exception as e:
        db.rollback()
        err = str(e)
        log_sync_error(db, shift, plate, err)
        return {"shift_id": shift.id, "plate": plate, "status": "error", "error": err}


def _query_shifts_for_sync(db: Session, only_missing: bool, retry_errors_only: bool):
    excluded_select = select(ExcludedVehicle.plate).where(ExcludedVehicle.is_active == True)
    q = (
        db.query(WorkShift)
        .join(Vehicle)
        .options(selectinload(WorkShift.vehicle))
        .filter(~Vehicle.plate.in_(excluded_select))
    )

    if retry_errors_only:
        failed_shift_ids = select(WialonSyncError.shift_id).where(
            WialonSyncError.is_resolved == False,
            WialonSyncError.shift_id.is_not(None),
        )
        q = q.filter((WorkShift.sync_state == "failed") | (WorkShift.id.in_(failed_shift_ids)))
    elif only_missing:
        # Normal sync must not loop forever on stable errors.
        # It only processes pending rows without metrics. Failed rows wait for /sync/errors-only.
        q = q.outerjoin(WialonMetric).filter(
            WialonMetric.id == None,
            ((WorkShift.sync_state == None) | (WorkShift.sync_state == "") | (WorkShift.sync_state == "pending")),
        )

    return q.order_by(WorkShift.departure_at.desc())




def get_sync_queue_counts(db: Session) -> dict:
    excluded_select = select(ExcludedVehicle.plate).where(ExcludedVehicle.is_active == True)
    base = db.query(WorkShift).join(Vehicle).filter(~Vehicle.plate.in_(excluded_select))
    return {
        "pending": base.filter((WorkShift.sync_state == None) | (WorkShift.sync_state == "") | (WorkShift.sync_state == "pending")).count(),
        "failed": base.filter(WorkShift.sync_state == "failed").count(),
        "synced": base.filter(WorkShift.sync_state == "synced").count(),
        "skipped": base.filter(WorkShift.sync_state == "skipped").count(),
        "without_metrics_pending": base.outerjoin(WialonMetric).filter(
            WialonMetric.id == None,
            ((WorkShift.sync_state == None) | (WorkShift.sync_state == "") | (WorkShift.sync_state == "pending")),
        ).count(),
    }


def sync_wialon_metrics(
    db: Session,
    limit: int = 10,
    only_missing: bool = True,
    setting_code: str = "gps",
    retry_errors_only: bool = False,
) -> dict:
    setting = db.query(WialonReportSetting).filter(WialonReportSetting.code == setting_code).first()
    if not setting or not setting.resource_id or not setting.template_id:
        raise ValueError("Сначала сохрани настройку отчёта Wialon: code=gps, resource_id, template_id")

    if is_sync_stop_requested():
        return {
            "processed": 0,
            "ok": 0,
            "skipped": 0,
            "errors": 0,
            "stopped": True,
            "message": "Синхронизация остановлена пользователем",
            "results": [],
        }

    shifts = _query_shifts_for_sync(db, only_missing=only_missing, retry_errors_only=retry_errors_only).limit(limit).all()
    client = get_client()
    link_cache = preload_link_cache(db)
    cache_hits_before = len(link_cache)

    results = []
    for shift in shifts:
        if is_sync_stop_requested():
            break
        plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
        try:
            results.append(sync_shift(db, client, setting, shift, link_cache=link_cache))
        except Exception as e:
            db.rollback()
            err = str(e)
            log_sync_error(db, shift, plate, err)
            results.append({"shift_id": shift.id, "plate": plate, "status": "error", "error": err})

    ok = sum(1 for r in results if r.get("status") == "ok")
    skipped = sum(1 for r in results if r.get("status") == "skipped")
    errors = sum(1 for r in results if r.get("status") == "error")
    return {
        "processed": len(results),
        "ok": ok,
        "skipped": skipped,
        "errors": errors,
        "mode": "retry_errors_only" if retry_errors_only else ("only_missing" if only_missing else "full_resync"),
        "link_cache_start_size": cache_hits_before,
        "link_cache_end_size": len(link_cache),
        "queue": get_sync_queue_counts(db),
        "results": results,
    }


def _interval_key(shift: WorkShift) -> tuple:
    start, end, _effective, _base, _special, _lunch, _report_window = _shift_report_interval(shift)
    return (start, end, shift.shift_type or "unknown")


def _setting_mapping(setting: WialonReportSetting) -> dict:
    return {
        "plate_col": setting.plate_col,
        "engine_hours_col": setting.engine_hours_col,
        "useful_work_col": setting.useful_work_col,
        "engine_percent_col": setting.engine_percent_col,
        "mechanism_percent_col": setting.mechanism_percent_col,
    }


def _save_metric_from_parsed(db: Session, shift: WorkShift, parsed: dict, raw_extra: dict | None = None) -> WialonMetric:
    metric = db.query(WialonMetric).filter(WialonMetric.shift_id == shift.id).first()
    if not metric:
        metric = WialonMetric(shift_id=shift.id)
        db.add(metric)
    metric.engine_hours = round(float(parsed.get("engine_hours") or 0), 2)
    metric.useful_work_hours = round(float(parsed.get("useful_work_hours") or 0), 2)
    metric.engine_work_percent = parsed.get("engine_work_percent")
    metric.mechanism_work_percent = parsed.get("mechanism_work_percent")
    # Source of truth for vehicle type is Wialon, not 1C.
    wialon_vehicle_type = (parsed.get("vehicle_type") or "").strip()
    if wialon_vehicle_type and shift.vehicle:
        shift.vehicle.vehicle_type = wialon_vehicle_type
    metric.raw_json = json.dumps({"parsed": parsed, "extra": raw_extra or {}}, ensure_ascii=False, default=str)
    db.commit()
    resolve_shift_errors(db, shift.id)
    return metric


def _get_group_setting(db: Session, setting: WialonReportSetting) -> WialonReportSetting:
    """Use gps_group if configured; otherwise use env WIALON_GROUP_TEMPLATE_ID; otherwise reuse current setting.
    Reusing the unit template may fail if Wialon template is ct=avl_unit; then grouped sync falls back to unit sync.
    """
    group_setting = db.query(WialonReportSetting).filter(WialonReportSetting.code == f"{setting.code}_group").first()
    if group_setting and group_setting.resource_id and group_setting.template_id:
        return group_setting
    env_tpl = os.getenv("WIALON_GROUP_TEMPLATE_ID")
    if env_tpl:
        class _S: pass
        gs = _S()
        for attr in ["code", "resource_id", "template_id", "template_name", "table_index", "plate_col", "engine_hours_col", "useful_work_col", "engine_percent_col", "mechanism_percent_col"]:
            setattr(gs, attr, getattr(setting, attr, None))
        gs.code = f"{setting.code}_group_env"
        gs.template_id = env_tpl
        gs.report_object_type = "avl_unit_group"
        return gs
    return setting


def sync_shift_group(
    db: Session,
    client: WialonClient,
    group_setting: WialonReportSetting,
    shifts: list[WorkShift],
    link_cache: dict[str, VehicleWialonLink],
    temp_group_id: int,
    unit_setting: WialonReportSetting | None = None,
) -> list[dict]:
    """Run one Wialon report through persistent BI_SYNC_TEMP group.

    Flow:
    1. Resolve 1C plates to cached Wialon unit_id.
    2. Replace units in the existing BI_SYNC_TEMP group.
    3. Run avl_unit_group report for the common interval.
    4. Map rows back to shifts by plate.
    5. Always clear BI_SYNC_TEMP in finally.
    
    No group create/delete is used here. This is faster and avoids Wialon rights issues
    around creating/deleting unit groups.
    """
    if not shifts:
        return []
    start, end, shift_type = _interval_key(shifts[0])
    interval_hours = max((end - start).total_seconds() / 3600, 0) if start and end else 0
    first_base_hours = max((shifts[0].return_at - shifts[0].departure_at).total_seconds() / 3600, 0) if shifts[0].departure_at and shifts[0].return_at else 0
    first_special_hours = _shift_special_work_hours(shifts[0])
    if not interval_hours or interval_hours <= 0 or interval_hours > 24:
        # bad interval: mark individually so the error is attached to every waybill
        out=[]
        for shift in shifts:
            plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
            err = f"Некорректный групповой интервал: {start} — {end} ({interval_hours:.2f} ч)"
            log_sync_error(db, shift, plate, err, "bad_interval")
            out.append({"shift_id": shift.id, "plate": plate, "status": "error", "error": err})
        return out

    # Resolve links from cache / Wialon once per plate
    active = []
    pre_errors = []
    unit_ids = []
    for shift in shifts:
        plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
        if is_plate_excluded(db, plate):
            mark_shift_state(db, shift, "skipped", "excluded_plate")
            pre_errors.append({"shift_id": shift.id, "plate": plate, "status": "skipped", "reason": "excluded_plate", "mode": "group_precheck"})
            continue
        link, err = get_or_create_link(db, client, plate, link_cache=link_cache)
        if err:
            log_sync_error(db, shift, plate, err)
            pre_errors.append({"shift_id": shift.id, "plate": plate, "status": "error", "error": err, "mode": "group_precheck"})
            continue
        active.append((shift, link))
        unit_ids.append(int(link.wialon_unit_id))

    if not active:
        return pre_errors

    if not temp_group_id:
        err = "Не задан WIALON_TEMP_GROUP_ID для постоянной группы BI_SYNC_TEMP"
        out = list(pre_errors)
        for shift, _link in active:
            plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
            log_sync_error(db, shift, plate, err, "group_config_error")
            out.append({"shift_id": shift.id, "plate": plate, "status": "error", "error": err, "mode": "persistent_group_config"})
        return out

    group = {"id": int(temp_group_id), "name": "BI_SYNC_TEMP", "units": [int(x) for x in dict.fromkeys(unit_ids) if x]}
    try:
        # Replace group composition. If the same unit appears twice in the batch, Wialon gets it once.
        clean_unit_ids = [int(x) for x in dict.fromkeys(unit_ids) if x]
        # Persistent group mode: replace BI_SYNC_TEMP content, then execute the avl_unit_group report
        # using both reportObjectId=group_id and reportObjectIdList=exact unit IDs.
        client.update_unit_group_units(int(temp_group_id), clean_unit_ids)
        exec_payload = client.exec_report(
            group_setting.resource_id,
            group_setting.template_id,
            str(temp_group_id),
            start,
            end,
            object_id_list=clean_unit_ids,
        )
        rows_payload = client.get_result_rows(group_setting.table_index or 0, 0, 9999)
        by_plate = parse_report_rows_by_plate(
            exec_payload,
            rows_payload,
            group_setting.table_index or 0,
            mapping=_setting_mapping(group_setting),
            max_shift_hours=interval_hours,
        )
        out = list(pre_errors)
        for shift, link in active:
            plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
            parsed = by_plate.get(plate)
            if not parsed:
                # fallback: sometimes group report plate comes from object name with prefixes; try contains match
                parsed = next((v for k, v in by_plate.items() if plate and plate in k), None)
            if not parsed:
                err = f"В групповом отчёте Wialon нет строки по госномеру {plate}"
                log_sync_error(db, shift, plate, err, "report_error")
                out.append({"shift_id": shift.id, "plate": plate, "status": "error", "error": err, "mode": "group_report", "group_id": group.get("id")})
                continue
            # Same grouped report interval for all shifts in this batch.
            # Percent values are recalculated from each shift effective 1C+SB-lunch duration.
            _s, _e, shift_effective_hours, shift_base_hours, shift_special_hours, shift_lunch_hours, shift_report_window_hours = _shift_report_interval(shift)
            parsed = _apply_1c_percentages(parsed, shift_effective_hours)
            metric = _save_metric_from_parsed(
                db,
                shift,
                parsed,
                raw_extra={
                    "mode": "group_report",
                    "group": group,
                    "interval_from": start,
                    "interval_to": end,
                    "base_interval_hours": shift_base_hours,
                    "special_work_hours": shift_special_hours,
                    "lunch_break_hours": shift_lunch_hours,
                    "report_window_hours": shift_report_window_hours,
                    "effective_interval_hours": shift_effective_hours,
                },
            )
            out.append({
                "shift_id": shift.id,
                "plate": plate,
                "unit_id": link.wialon_unit_id,
                "unit_name": link.wialon_unit_name,
                "vehicle_type": shift.vehicle.vehicle_type if shift.vehicle else None,
                "status": "ok",
                "engine_hours": float(metric.engine_hours or 0),
                "useful_work_hours": float(metric.useful_work_hours or 0),
                "engine_percent": float(metric.engine_work_percent) if metric.engine_work_percent is not None else None,
                "mechanism_percent": float(metric.mechanism_work_percent) if metric.mechanism_work_percent is not None else None,
                "mode": "group_report",
                "group_id": group.get("id"),
                "group_size": len(active),
                "report_object_id": int(temp_group_id),
                "report_object_id_list_count": len(group.get("units", [])),
                "interval_from": start,
                "interval_to": end,
                "base_interval_hours": round(shift_base_hours, 2),
                "special_work_hours": round(shift_special_hours, 2),
                "lunch_break_hours": round(shift_lunch_hours, 2),
                "report_window_hours": round(shift_report_window_hours, 2),
                "interval_hours": round(shift_effective_hours, 2),
                "warning": parsed.get("warning"),
                "from_cache": True,
            })
        return out
    except Exception as e:
        db.rollback()
        out = list(pre_errors)
        err = f"Persistent group report failed: {e}; group_id={temp_group_id}; template_id={getattr(group_setting, 'template_id', None)}; resource_id={getattr(group_setting, 'resource_id', None)}; units={group.get('units') if group else []}"

        enable_unit_fallback = os.getenv("WIALON_ENABLE_INDIVIDUAL_FALLBACK", "0").strip() in {"1", "true", "True", "yes"}
        for shift, _link in active:
            plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
            log_sync_error(db, shift, plate, err, "group_report_error")
            if enable_unit_fallback and unit_setting is not None:
                # Optional legacy fallback. Disabled by default because current templates are avl_unit_group.
                fallback = sync_shift(db, client, unit_setting, shift, link_cache=link_cache)
                fallback["fallback_reason"] = str(e)
                fallback["mode"] = "unit_fallback"
                out.append(fallback)
            else:
                out.append({"shift_id": shift.id, "plate": plate, "status": "error", "error": err, "mode": "persistent_group_report"})
        return out
    finally:
        if group and group.get("id"):
            try:
                # Keep BI_SYNC_TEMP empty after every batch, even if report failed.
                client.clear_unit_group(int(group["id"]))
            except Exception as clear_error:
                for shift, _link in active:
                    log_sync_error(db, shift, normalize_plate(shift.vehicle.plate if shift.vehicle else ""), f"Не удалось очистить группу BI_SYNC_TEMP {group.get('id')}: {clear_error}", "temp_group_clear_error")


def sync_wialon_metrics_grouped(
    db: Session,
    limit: int = 100,
    only_missing: bool = True,
    setting_code: str = "gps",
    retry_errors_only: bool = False,
    group_min_units: int | None = None,
) -> dict:
    """Hybrid sync: group equal intervals into temp Wialon unit groups.
    If a group is too small or group-report fails, fallback to individual report.
    """
    setting = db.query(WialonReportSetting).filter(WialonReportSetting.code == setting_code).first()
    if not setting or not setting.resource_id or not setting.template_id:
        raise ValueError("Сначала сохрани настройку отчёта Wialon: code=gps, resource_id, template_id")

    if is_sync_stop_requested():
        return {
            "processed": 0,
            "ok": 0,
            "skipped": 0,
            "errors": 0,
            "stopped": True,
            "message": "Синхронизация остановлена пользователем",
            "results": [],
        }

    group_setting = _get_group_setting(db, setting)
    group_min_units = int(group_min_units or os.getenv("WIALON_GROUP_MIN_UNITS", "1"))
    temp_group_id = int(os.getenv("WIALON_TEMP_GROUP_ID", "0") or "0")

    shifts = _query_shifts_for_sync(db, only_missing=only_missing, retry_errors_only=retry_errors_only).limit(limit).all()
    client = get_client()
    link_cache = preload_link_cache(db)
    cache_hits_before = len(link_cache)

    buckets: dict[tuple, list[WorkShift]] = defaultdict(list)
    for shift in shifts:
        buckets[_interval_key(shift)].append(shift)

    results = []
    groups_used = 0
    unit_fallback_groups = 0
    for _key, batch in buckets.items():
        if is_sync_stop_requested():
            results.append({"status": "skipped", "reason": "sync_stopped_by_user", "mode": "stop"})
            break
        if len(batch) >= group_min_units and temp_group_id:
            group_results = sync_shift_group(db, client, group_setting, batch, link_cache, temp_group_id=temp_group_id, unit_setting=setting)
            results.extend(group_results)
            if any(r.get("mode") == "group_report" for r in group_results):
                groups_used += 1
            if any(r.get("mode") == "unit_fallback" for r in group_results):
                unit_fallback_groups += 1
        else:
            for shift in batch:
                plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
                try:
                    r = sync_shift(db, client, setting, shift, link_cache=link_cache)
                    r["mode"] = "unit_report" if len(batch) < group_min_units else "unit_report_no_temp_group_id"
                    if len(batch) >= group_min_units and not temp_group_id:
                        r["warning"] = "Для групповой синхронизации задай WIALON_TEMP_GROUP_ID в .env"
                    results.append(r)
                except Exception as e:
                    db.rollback()
                    err = str(e)
                    log_sync_error(db, shift, plate, err)
                    results.append({"shift_id": shift.id, "plate": plate, "status": "error", "error": err, "mode": "unit_report"})

    ok = sum(1 for r in results if r.get("status") == "ok")
    skipped = sum(1 for r in results if r.get("status") == "skipped")
    errors = sum(1 for r in results if r.get("status") == "error")
    return {
        "processed": len(results),
        "ok": ok,
        "skipped": skipped,
        "errors": errors,
        "mode": "hybrid_grouped_retry_errors_only" if retry_errors_only else "hybrid_grouped",
        "groups_detected": len(buckets),
        "groups_used": groups_used,
        "unit_fallback_groups": unit_fallback_groups,
        "group_min_units": group_min_units,
        "temp_group_id_configured": bool(temp_group_id),
        "temp_group_id": temp_group_id or None,
        "group_template_id": getattr(group_setting, "template_id", None),
        "link_cache_start_size": cache_hits_before,
        "link_cache_end_size": len(link_cache),
        "queue": get_sync_queue_counts(db),
        "results": results,
    }
