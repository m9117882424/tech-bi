import os
from fastapi import APIRouter, Depends, HTTPException, Query
from datetime import datetime
from sqlalchemy.orm import Session
from sqlalchemy import func, select
from ..db import get_db
from ..models import VehicleWialonLink, WorkShift, WialonMetric, WialonSyncError, Vehicle, ExcludedVehicle
from ..routers.admin import require_admin
from ..services.wialon import WialonClient
from ..services.sync_wialon import sync_wialon_metrics, sync_wialon_metrics_grouped, get_or_create_link, get_client, request_sync_stop, reset_sync_stop, get_sync_control_state, get_sync_queue_counts

router = APIRouter(prefix="/admin/wialon", tags=["wialon"])




@router.post("/dispatch/latest-day")
def update_dispatch_latest_day(
    source_file: str | None = Query(None, description="Optional exact source_file from imported 1C Excel"),
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    """Manually update Wialon from the latest DAY dispatch.

    Updates the configured Wialon unit department field and rebuilds group РАЗНАРЯДКА.
    """
    from ..services.dispatch_wialon import sync_latest_day_dispatch_to_wialon
    try:
        return sync_latest_day_dispatch_to_wialon(db, source_file=source_file)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/dispatch/latest-day/preview")
def preview_dispatch_latest_day(
    source_file: str | None = Query(None),
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    """Preview which 1C day-shift rows will update Wialon and group РАЗНАРЯДКА."""
    from ..services.dispatch_wialon import get_latest_day_dispatch_rows
    rows = get_latest_day_dispatch_rows(db, source_file=source_file)
    return {
        "count": len(rows),
        "source_file": source_file,
        "latest_day_shift_date": rows[0].shift_date if rows else None,
        "items": [
            {
                "shift_id": r.id,
                "plate": r.vehicle.plate if r.vehicle else None,
                "shift_date": r.shift_date,
                "departure_at": r.departure_at,
                "return_at": r.return_at,
                "department_from_1c": r.contractor_department,
                "waybill_ref": r.waybill_ref,
            }
            for r in rows[:500]
        ],
    }

@router.get("/unit-groups")
def unit_groups(_: bool = Depends(require_admin)):
    client = WialonClient(os.getenv("WIALON_BASE_URL"), os.getenv("WIALON_TOKEN"))
    data = client.search_unit_groups()
    return {"count": len(data), "groups": data}

@router.post("/temp-group/clear")
def clear_temp_group(_: bool = Depends(require_admin)):
    group_id = os.getenv("WIALON_TEMP_GROUP_ID")
    if not group_id:
        raise HTTPException(status_code=400, detail="WIALON_TEMP_GROUP_ID is not set")
    client = get_client()
    result = client.clear_unit_group(int(group_id))
    return {"status": "ok", "group_id": int(group_id), "wialon_result": result}


@router.post("/temp-group/test-update")
def test_update_temp_group(unit_ids: str = Query(..., description="Comma-separated Wialon unit IDs, e.g. 601471212,601470851"), _: bool = Depends(require_admin)):
    """Diagnostic: replace BI_SYNC_TEMP content with the provided unit IDs.
    Use this to prove that token permissions and WIALON_TEMP_GROUP_ID are correct.
    """
    group_id = os.getenv("WIALON_TEMP_GROUP_ID")
    if not group_id:
        raise HTTPException(status_code=400, detail="WIALON_TEMP_GROUP_ID is not set")
    ids = [int(x.strip()) for x in unit_ids.split(",") if x.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="unit_ids is empty")
    client = get_client()
    try:
        result = client.update_unit_group_units(int(group_id), ids)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "ok", "group_id": int(group_id), "unit_ids": ids, "wialon_result": result}

@router.post("/temp-group/test-report")
def test_temp_group_report(
    unit_ids: str = Query(..., description="Comma-separated Wialon unit IDs"),
    date_from: str = Query(..., description="YYYY-MM-DDTHH:MM:SS"),
    date_to: str = Query(..., description="YYYY-MM-DDTHH:MM:SS"),
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    """Diagnostic: fill BI_SYNC_TEMP, run group report, return raw rows, then clear the group.
    This isolates Wialon group update/report issues from the dashboard pipeline.
    """
    group_id = os.getenv("WIALON_TEMP_GROUP_ID")
    template_id = os.getenv("WIALON_GROUP_TEMPLATE_ID")
    resource_id = os.getenv("WIALON_RESOURCE_ID")
    if not group_id or not template_id or not resource_id:
        raise HTTPException(status_code=400, detail="Set WIALON_TEMP_GROUP_ID, WIALON_GROUP_TEMPLATE_ID, WIALON_RESOURCE_ID")
    ids = [int(x.strip()) for x in unit_ids.split(",") if x.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="unit_ids is empty")
    start = datetime.fromisoformat(date_from)
    end = datetime.fromisoformat(date_to)
    client = get_client()
    try:
        try:
            update_result = client.update_unit_group_units(int(group_id), ids)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"temp group update failed: {e}")
        try:
            exec_payload = client.exec_report(resource_id, template_id, group_id, start, end, object_id_list=ids)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"group report failed after successful update: {e}")
        rows = client.get_result_rows(0, 0, 20)
        return {
            "status": "ok",
            "group_id": int(group_id),
            "template_id": int(template_id),
            "resource_id": int(resource_id),
            "unit_ids": ids,
            "update_result": update_result,
            "report_tables": (exec_payload.get("reportResult") or {}).get("tables", []),
            "rows_sample": rows,
        }
    finally:
        try:
            client.clear_unit_group(int(group_id))
        except Exception:
            pass

@router.get("/units")
def units(mask: str = Query("*"), _: bool = Depends(require_admin)):
    client = WialonClient(os.getenv("WIALON_BASE_URL"), os.getenv("WIALON_TOKEN"))
    data = client.search_units(mask)
    return {"count": len(data), "units": data}

@router.get("/units/search")
def unit_search(plate: str, _: bool = Depends(require_admin)):
    client = WialonClient(os.getenv("WIALON_BASE_URL"), os.getenv("WIALON_TOKEN"))
    unit = client.search_unit_by_plate(plate)
    return {"plate": plate, "found": bool(unit), "unit": unit}

@router.get("/links")
def links(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    items = db.query(VehicleWialonLink).order_by(VehicleWialonLink.plate_1c).all()
    return {"count": len(items), "links": [
        {"id": i.id, "plate_1c": i.plate_1c, "wialon_unit_id": i.wialon_unit_id, "wialon_unit_name": i.wialon_unit_name, "is_active": i.is_active, "last_checked_at": i.last_checked_at}
        for i in items
    ]}

@router.post("/links/auto-create")
def auto_create_link(plate: str, db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    client = get_client()
    link, err = get_or_create_link(db, client, plate)
    if err:
        raise HTTPException(status_code=404, detail=err)
    return {"status": "ok", "link": {"plate_1c": link.plate_1c, "wialon_unit_id": link.wialon_unit_id, "wialon_unit_name": link.wialon_unit_name}}

@router.post("/sync")
def sync(
    limit: int = 100,
    only_missing: bool = True,
    setting_code: str = "gps",
    retry_errors_only: bool = False,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    return sync_wialon_metrics_grouped(
        db,
        limit=limit,
        only_missing=only_missing,
        setting_code=setting_code,
        retry_errors_only=retry_errors_only,
    )


@router.post("/sync/individual")
def sync_individual(
    limit: int = 100,
    only_missing: bool = True,
    setting_code: str = "gps",
    retry_errors_only: bool = False,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    """Legacy individual mode: one Wialon report per unit/waybill. Useful for diagnostics."""
    return sync_wialon_metrics(
        db,
        limit=limit,
        only_missing=only_missing,
        setting_code=setting_code,
        retry_errors_only=retry_errors_only,
    )

@router.post("/sync/errors-only")
def sync_errors_only(
    limit: int = 100,
    setting_code: str = "gps",
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    return sync_wialon_metrics_grouped(
        db,
        limit=limit,
        only_missing=False,
        setting_code=setting_code,
        retry_errors_only=True,
    )

@router.get("/sync/errors")
def sync_errors(
    unresolved_only: bool = True,
    plate: str | None = None,
    limit: int = Query(200, ge=1, le=2000),
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    q = db.query(WialonSyncError)
    if unresolved_only:
        q = q.filter(WialonSyncError.is_resolved == False)
    if plate:
        q = q.filter(WialonSyncError.plate == plate.strip().upper().replace(" ", ""))
    items = q.order_by(WialonSyncError.created_at.desc()).limit(limit).all()
    return {
        "count": len(items),
        "errors": [
            {
                "id": i.id,
                "shift_id": i.shift_id,
                "plate": i.plate,
                "error_type": i.error_type,
                "error_message": i.error_message,
                "is_resolved": i.is_resolved,
                "created_at": i.created_at,
                "resolved_at": i.resolved_at,
            }
            for i in items
        ],
    }

@router.get("/sync/errors/by-plate")
def sync_errors_by_plate(
    unresolved_only: bool = True,
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    q = db.query(
        WialonSyncError.plate,
        WialonSyncError.error_type,
        func.count(WialonSyncError.id).label("count"),
        func.max(WialonSyncError.created_at).label("last_error_at"),
    )
    if unresolved_only:
        q = q.filter(WialonSyncError.is_resolved == False)
    rows = q.group_by(WialonSyncError.plate, WialonSyncError.error_type).order_by(func.count(WialonSyncError.id).desc()).all()
    return {
        "count": len(rows),
        "items": [
            {"plate": r.plate, "error_type": r.error_type, "count": r.count, "last_error_at": r.last_error_at}
            for r in rows
        ],
    }

@router.post("/sync/errors/{error_id}/resolve")
def resolve_error(error_id: int, db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    item = db.query(WialonSyncError).filter(WialonSyncError.id == error_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="error not found")
    from datetime import datetime
    item.is_resolved = True
    item.resolved_at = datetime.now()
    db.commit()
    return {"status": "resolved", "id": error_id}



@router.post("/sync/failed/{shift_id}/reset")
def reset_failed_shift(shift_id: int, db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    shift = db.query(WorkShift).filter(WorkShift.id == shift_id).first()
    if not shift:
        raise HTTPException(status_code=404, detail="shift not found")
    shift.sync_state = "pending"
    shift.last_sync_error = None
    db.query(WialonSyncError).filter(WialonSyncError.shift_id == shift_id, WialonSyncError.is_resolved == False).update({"is_resolved": True, "resolved_at": datetime.now()})
    db.commit()
    return {"status": "reset_to_pending", "shift_id": shift_id}

@router.post("/sync/failed/reset-all")
def reset_all_failed(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    from datetime import datetime
    count = db.query(WorkShift).filter(WorkShift.sync_state == "failed").update({"sync_state": "pending", "last_sync_error": None})
    db.query(WialonSyncError).filter(WialonSyncError.is_resolved == False).update({"is_resolved": True, "resolved_at": datetime.now()})
    db.commit()
    return {"status": "ok", "reset_count": count}

@router.post("/sync/stop")
def stop_sync(_: bool = Depends(require_admin)):
    request_sync_stop()
    return {"status": "stop_requested", "message": "Синхронизация будет остановлена после завершения текущей пачки"}


@router.post("/sync/reset-stop")
def reset_stop_sync(_: bool = Depends(require_admin)):
    reset_sync_stop()
    return {"status": "ok", "message": "Флаг остановки сброшен"}

@router.get("/sync/status")
def sync_status(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    excluded_select = select(ExcludedVehicle.plate).where(ExcludedVehicle.is_active == True)
    base_q = (
        db.query(WorkShift)
        .join(Vehicle, WorkShift.vehicle_id == Vehicle.id)
        .filter(~Vehicle.plate.in_(excluded_select))
    )
    total = base_q.count()
    with_metrics = (
        db.query(WialonMetric)
        .join(WorkShift, WialonMetric.shift_id == WorkShift.id)
        .join(Vehicle, WorkShift.vehicle_id == Vehicle.id)
        .filter(~Vehicle.plate.in_(excluded_select))
        .count()
    )
    queue = get_sync_queue_counts(db)
    # This is the remaining normal sync queue. Failed rows are NOT counted here,
    # otherwise the UI will loop forever on stable Wialon errors.
    missing = int(queue.get("without_metrics_pending") or 0)
    unresolved_errors = db.query(WialonSyncError).filter(WialonSyncError.is_resolved == False).count()
    links = db.query(VehicleWialonLink).filter(VehicleWialonLink.is_active == True).count()
    percent = round((with_metrics / total * 100), 2) if total else 100.0
    batch_size_hint = 10
    batches_left_hint = (missing + batch_size_hint - 1) // batch_size_hint if missing else 0
    control = get_sync_control_state()
    return {
        "sync_control": control,
        "queue": queue,
        "stop_requested": bool(control.get("stop_requested")),
        "work_shifts": total,
        "with_wialon_metrics": with_metrics,
        "missing_metrics": missing,
        "progress_percent": percent,
        "active_wialon_links_cache": links,
        "unresolved_errors": unresolved_errors,
        "batch_size_hint": batch_size_hint,
        "batches_left_hint": batches_left_hint,
    }
