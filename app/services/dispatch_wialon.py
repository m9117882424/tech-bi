"""Post-import Wialon updates for the latest day dispatch.

Business rules:
- 1C/dispatch is the source of truth for department by shift.
- After a new dispatch Excel is imported, take the latest DAY shift from that file.
- For each vehicle in that latest day shift:
    1) resolve plate -> Wialon unit_id using the cached links table;
    2) write the 1C department to a configurable Wialon unit field;
    3) rebuild the permanent Wialon group "РАЗНАРЯДКА" with all units from that shift.
"""
from __future__ import annotations

import os
from collections import OrderedDict
from datetime import datetime
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from ..models import WorkShift, Vehicle
from .sync_wialon import get_client, get_or_create_link, preload_link_cache, normalize_plate


def _env_bool(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "y", "on"}


def _clean_department(value: str | None) -> str:
    return " ".join(str(value or "").split()).strip()


def _field_name() -> str:
    return os.getenv("WIALON_DISPATCH_DEPARTMENT_FIELD_NAME", "Подразделение").strip() or "Подразделение"


def _field_mode() -> str:
    """How the department is written to Wialon.

    profile        -> item/update_profile_field (default; visible as a profile field)
    custom_property -> item/update_custom_property
    custom_field   -> item/update_custom_field with callMode=create
    """
    return os.getenv("WIALON_DISPATCH_DEPARTMENT_FIELD_MODE", "profile").strip().lower()


def _update_unit_department(client, unit_id: int, department: str) -> dict:
    """Update Wialon unit field with the 1C department.

    Default is profile field because it doesn't require knowing the existing field id.
    If your Wialon UI uses custom properties/custom fields instead, switch mode in .env.
    """
    name = _field_name()
    mode = _field_mode()
    department = _clean_department(department)

    if mode == "custom_property":
        return client.update_custom_property(int(unit_id), name, department)

    if mode == "custom_field":
        # id is ignored by Wialon during creation. Existing duplicate handling depends on Wialon;
        # profile mode is preferred when the field should be overwritten by name.
        return client.update_custom_field(int(unit_id), 0, "create", name, department)

    # Default: profile field.
    return client.update_profile_field(int(unit_id), name, department)


def get_latest_day_dispatch_rows(db: Session, source_file: Optional[str] = None) -> list[WorkShift]:
    """Return all shifts from the latest DAY dispatch date for the given imported file.

    If source_file is not passed, the newest source_file by max departure_at is used.
    """
    q = db.query(WorkShift).filter(WorkShift.shift_type == "day")
    if source_file:
        q = q.filter(WorkShift.source_file == source_file)
    else:
        latest_source = (
            db.query(WorkShift.source_file)
            .filter(WorkShift.shift_type == "day", WorkShift.source_file.isnot(None))
            .order_by(WorkShift.departure_at.desc())
            .limit(1)
            .scalar()
        )
        if latest_source:
            q = q.filter(WorkShift.source_file == latest_source)

    latest_date = q.with_entities(func.max(WorkShift.shift_date)).scalar()
    if not latest_date:
        return []

    return (
        q.filter(WorkShift.shift_date == latest_date)
        .options(selectinload(WorkShift.vehicle))
        .order_by(WorkShift.departure_at.asc(), WorkShift.id.asc())
        .all()
    )


def sync_latest_day_dispatch_to_wialon(db: Session, source_file: Optional[str] = None) -> dict:
    """Update Wialon according to the latest day dispatch from 1C.

    This function is intentionally best-effort: it returns errors per vehicle, but does not
    rollback imported 1C data if Wialon is unavailable or a specific unit cannot be updated.
    """
    if not _env_bool("WIALON_UPDATE_DISPATCH_ON_IMPORT", "1"):
        return {"enabled": False, "status": "skipped", "reason": "WIALON_UPDATE_DISPATCH_ON_IMPORT=0"}

    group_id_raw = os.getenv("WIALON_DISPATCH_GROUP_ID", "601100490").strip()
    if not group_id_raw:
        return {"enabled": True, "status": "skipped", "reason": "WIALON_DISPATCH_GROUP_ID is not set"}

    shifts = get_latest_day_dispatch_rows(db, source_file=source_file)
    if not shifts:
        return {"enabled": True, "status": "skipped", "reason": "latest day shift not found", "source_file": source_file}

    latest_date = shifts[0].shift_date.isoformat() if shifts[0].shift_date else None
    client = get_client()
    link_cache = preload_link_cache(db)

    # One Wialon unit can appear more than once in the same day dispatch. Keep the latest row per plate.
    by_plate: OrderedDict[str, WorkShift] = OrderedDict()
    for shift in shifts:
        plate = normalize_plate(shift.vehicle.plate if shift.vehicle else "")
        if not plate:
            continue
        by_plate[plate] = shift

    unit_ids: list[int] = []
    updated_units = []
    errors = []

    for plate, shift in by_plate.items():
        department = _clean_department(shift.contractor_department)
        if not department:
            errors.append({
                "plate": plate,
                "shift_id": shift.id,
                "status": "skipped",
                "reason": "empty_department",
            })
            continue

        link, err = get_or_create_link(db, client, plate, link_cache=link_cache)
        if err or not link:
            errors.append({
                "plate": plate,
                "shift_id": shift.id,
                "status": "error",
                "error": err or "unit_link_not_found",
            })
            continue

        unit_id = int(link.wialon_unit_id)
        unit_ids.append(unit_id)

        try:
            field_result = _update_unit_department(client, unit_id, department)
            updated_units.append({
                "plate": plate,
                "shift_id": shift.id,
                "unit_id": unit_id,
                "unit_name": link.wialon_unit_name,
                "department": department,
                "field_name": _field_name(),
                "field_mode": _field_mode(),
                "wialon_result": field_result,
            })
        except Exception as e:
            errors.append({
                "plate": plate,
                "shift_id": shift.id,
                "unit_id": unit_id,
                "department": department,
                "status": "error",
                "error": str(e),
                "action": "update_department_field",
            })

    unique_unit_ids = [int(x) for x in OrderedDict((x, None) for x in unit_ids).keys()]
    group_result = None
    group_error = None
    try:
        group_result = client.update_unit_group_units(int(group_id_raw), unique_unit_ids)
    except Exception as e:
        group_error = str(e)
        errors.append({
            "status": "error",
            "action": "update_dispatch_group",
            "group_id": int(group_id_raw),
            "unit_count": len(unique_unit_ids),
            "error": group_error,
        })

    return {
        "enabled": True,
        "status": "ok" if not errors else "partial" if updated_units or unique_unit_ids else "error",
        "source_file": source_file,
        "latest_day_shift_date": latest_date,
        "latest_day_shift_rows": len(shifts),
        "unique_plates": len(by_plate),
        "updated_unit_fields": len(updated_units),
        "dispatch_group_id": int(group_id_raw),
        "dispatch_group_units": len(unique_unit_ids),
        "field_name": _field_name(),
        "field_mode": _field_mode(),
        "group_result": group_result,
        "group_error": group_error,
        "updated_units_sample": updated_units[:10],
        "errors_count": len(errors),
        "errors_sample": errors[:30],
    }
