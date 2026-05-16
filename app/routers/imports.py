import os, tempfile
from fastapi import APIRouter, UploadFile, File, Depends, Query
from sqlalchemy.orm import Session
from ..db import get_db
from ..models import WorkShift, Vehicle
from ..services.import_1c import import_1c_excel

router = APIRouter(prefix="/imports", tags=["imports"])

LUNCH_BREAK_HOURS = 1.0


@router.post("/1c")
def upload_1c(file: UploadFile = File(...), db: Session = Depends(get_db)):
    suffix = os.path.splitext(file.filename)[1]
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(file.file.read())
        tmp_path = tmp.name
    try:
        return import_1c_excel(db, tmp_path, file.filename)
    finally:
        os.remove(tmp_path)

@router.get("/1c")
def list_1c_shifts(limit: int = Query(20, ge=1, le=500), db: Session = Depends(get_db)):
    """Diagnostic endpoint: shows loaded 1C shifts and exact intervals used for Wialon requests."""
    rows = (
        db.query(WorkShift)
        .join(Vehicle)
        .order_by(WorkShift.departure_at.desc())
        .limit(limit)
        .all()
    )
    return {
        "count": len(rows),
        "items": [
            {
                "shift_id": s.id,
                "plate": s.vehicle.plate,
                "shift_date": s.shift_date,
                "shift_type": s.shift_type,
                "departure_at": s.departure_at,
                "return_at": s.return_at,
                "waybill_ref": s.waybill_ref,
                "base_interval_hours": round(((s.return_at - s.departure_at).total_seconds() / 3600), 2) if s.departure_at and s.return_at else None,
                "special_work_hours": float(s.special_work_hours or 0),
                "lunch_break_hours": LUNCH_BREAK_HOURS if s.departure_at and s.return_at and (((s.return_at - s.departure_at).total_seconds() / 3600) + float(s.special_work_hours or 0)) > LUNCH_BREAK_HOURS else 0.0,
                "interval_hours": round(max(((((s.return_at - s.departure_at).total_seconds() / 3600) if s.departure_at and s.return_at else 0) + float(s.special_work_hours or 0) - (LUNCH_BREAK_HOURS if s.departure_at and s.return_at and (((s.return_at - s.departure_at).total_seconds() / 3600) + float(s.special_work_hours or 0)) > LUNCH_BREAK_HOURS else 0.0)), 0.0), 2) if s.departure_at and s.return_at else None,
                "owner": s.vehicle.owner,
                "department": s.contractor_department,
                "source_file": s.source_file,
            }
            for s in rows
        ],
    }
