import os
from secrets import compare_digest

from fastapi import APIRouter, Depends, HTTPException, Request, Form
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from ..db import get_db
from ..models import WialonReportSetting
from ..services.wialon import WialonClient

router = APIRouter(prefix="/admin", tags=["admin"])
security = HTTPBasic()
templates = Jinja2Templates(directory="app/templates")


def require_admin(credentials: HTTPBasicCredentials = Depends(security)):
    expected_user = os.environ.get("ADMIN_USERNAME", "")
    expected_password = os.environ.get("ADMIN_PASSWORD", "")
    configured = bool(expected_user.strip() and expected_password.strip())
    user_ok = compare_digest(credentials.username.encode(), expected_user.encode())
    password_ok = compare_digest(credentials.password.encode(), expected_password.encode())
    if not (configured and user_ok and password_ok):
        raise HTTPException(
            status_code=401,
            detail="Invalid admin credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return True


@router.get("")
def admin_home(request: Request, _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    settings = db.query(WialonReportSetting).order_by(WialonReportSetting.code).all()
    return templates.TemplateResponse("admin.html", {"request": request, "settings": settings})

@router.get("/wialon/reports")
def wialon_reports(_: bool = Depends(require_admin)):
    client = WialonClient(os.getenv("WIALON_BASE_URL"), os.getenv("WIALON_TOKEN"))
    resources = client.search_resources_with_reports()
    return {"resources": resources}


@router.get("/wialon/unit-groups")
def wialon_unit_groups(_: bool = Depends(require_admin)):
    base_url = os.getenv("WIALON_BASE_URL")
    token = os.getenv("WIALON_TOKEN")
    if not base_url or not token:
        raise HTTPException(status_code=400, detail="Set WIALON_BASE_URL and WIALON_TOKEN in .env")
    client = WialonClient(base_url, token)
    groups = client.search_unit_groups()
    return {"count": len(groups), "groups": groups}

@router.post("/wialon/settings")
def save_wialon_setting(
    code: str = Form(...),
    resource_id: str = Form(...),
    template_id: str = Form(...),
    template_name: str = Form(""),
    report_object_type: str = Form("avl_unit"),
    table_index: int = Form(0),
    # Индексы колонок в таблице Wialon. Для текущего api_biai: 1,2,3,4,5
    plate_col: str = Form("1"),
    engine_hours_col: str = Form("2"),
    useful_work_col: str = Form("3"),
    engine_percent_col: str = Form("4"),
    mechanism_percent_col: str = Form("5"),
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    item = db.query(WialonReportSetting).filter(WialonReportSetting.code == code).first()
    if not item:
        item = WialonReportSetting(code=code)
        db.add(item)
    item.resource_id = resource_id
    item.template_id = template_id
    item.template_name = template_name
    item.report_object_type = report_object_type
    item.table_index = table_index
    item.plate_col = plate_col
    item.engine_hours_col = engine_hours_col
    item.useful_work_col = useful_work_col
    item.engine_percent_col = engine_percent_col
    item.mechanism_percent_col = mechanism_percent_col
    db.commit()
    return {
        "status": "saved",
        "code": code,
        "mapping": {
            "plate_col": plate_col,
            "engine_hours_col": engine_hours_col,
            "useful_work_col": useful_work_col,
            "engine_percent_col": engine_percent_col,
            "mechanism_percent_col": mechanism_percent_col,
        },
    }

from datetime import datetime
from ..models import ExcludedVehicle

@router.get("/excluded-vehicles")
def list_excluded_vehicles(db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    items = db.query(ExcludedVehicle).order_by(ExcludedVehicle.plate).all()
    return {
        "count": len(items),
        "items": [
            {
                "id": i.id,
                "plate": i.plate,
                "reason": i.reason,
                "is_active": i.is_active,
                "created_at": i.created_at,
            }
            for i in items
        ],
    }

@router.post("/excluded-vehicles")
def add_excluded_vehicle(
    plate: str = Form(...),
    reason: str = Form("Исключено из расчёта"),
    db: Session = Depends(get_db),
    _: bool = Depends(require_admin),
):
    normalized = (plate or "").strip().upper().replace(" ", "")
    if not normalized:
        raise HTTPException(status_code=400, detail="plate is required")
    item = db.query(ExcludedVehicle).filter(ExcludedVehicle.plate == normalized).first()
    if not item:
        item = ExcludedVehicle(plate=normalized, created_at=datetime.now())
        db.add(item)
    item.reason = reason
    item.is_active = True
    db.commit()
    return {"status": "saved", "plate": item.plate, "reason": item.reason, "is_active": item.is_active}

@router.delete("/excluded-vehicles/{plate}")
def remove_excluded_vehicle(plate: str, db: Session = Depends(get_db), _: bool = Depends(require_admin)):
    normalized = (plate or "").strip().upper().replace(" ", "")
    item = db.query(ExcludedVehicle).filter(ExcludedVehicle.plate == normalized).first()
    if not item:
        raise HTTPException(status_code=404, detail="excluded plate not found")
    item.is_active = False
    db.commit()
    return {"status": "disabled", "plate": normalized}
