from datetime import datetime, timedelta, time
import re
import pandas as pd
from sqlalchemy.orm import Session
from ..models import Vehicle, WorkShift, WialonMetric

COLS = {
    "waybill": [
        "Путевой лист",
        "Номер путевого листа",
        "ПЛ",
        "Путевой лист.Номер",
        "Документ",
    ],
    "plate": ["ТС.Государственный номер", "Госномер", "Государственный номер"],
    "model": ["ТС.Модель", "Модель"],
    "vehicle_type": ["ТС.Тип", "Тип техники", "Тип"],
    "owner": ["Владелец ТС", "Владелец"],
    "shift": ["Смена"],
    "departure": ["Дата выезда", "Выезд"],
    "return": ["Дата возвращения", "Возвращение"],
    "department": ["Подразделение контрагента", "Подразделение"],
    "special_work": [
        "Путевой лист.Задание.Время спец  работы до контроля (СБ)",
        "Путевой лист.Задание.Время спец работы до контроля (СБ)",
        "Время спец работы до контроля (СБ)",
        "Время спец  работы до контроля (СБ)",
        "Спец работа до контроля (СБ)",
        "Спецработа до контроля (СБ)",
    ],
}


def find_col(df, names):
    normalized = {str(c).strip(): c for c in df.columns}
    for n in names:
        if n in normalized:
            return normalized[n]
    return None


def norm_shift(value: str) -> str:
    s = str(value or "").lower()
    if "ноч" in s:
        return "night"
    if "днев" in s or "день" in s:
        return "day"
    return "unknown"


def clean_text(value) -> str:
    if value is None or pd.isna(value):
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_plate(value) -> str:
    return clean_text(value).upper().replace(" ", "")


def normalize_waybill(value) -> str:
    """Путевой лист в 1С содержит уникальный номер и дату. Храним как устойчивый ключ."""
    return clean_text(value)


def safe_datetime(value):
    if value is None or pd.isna(value):
        return None

    if isinstance(value, datetime):
        return value

    s = str(value).strip()

    formats = [
        "%d/%m/%Y %H:%M:%S",
        "%d.%m.%Y %H:%M:%S",
        "%m/%d/%Y %I:%M:%S %p",
        "%Y-%m-%d %H:%M:%S",
    ]

    for fmt in formats:
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            pass

    try:
        return pd.to_datetime(s, dayfirst=True).to_pydatetime()
    except Exception:
        return None



def safe_duration_hours(value) -> float:
    """Parse 1C duration into hours.

    Supports empty cells, Excel time fractions, numeric hours, HH:MM[:SS],
    and text values like "1,5" or "2 ч 30 мин". Empty value means 0 hours.
    """
    if value is None or pd.isna(value):
        return 0.0

    if isinstance(value, timedelta):
        return max(value.total_seconds() / 3600, 0.0)

    if isinstance(value, time):
        return value.hour + value.minute / 60 + value.second / 3600

    if isinstance(value, datetime):
        return value.hour + value.minute / 60 + value.second / 3600

    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0:
            return 0.0
        # Excel stores time durations as a fraction of a day: 0.25 = 6 hours.
        # Values >= 1 are treated as already-entered hours.
        return v * 24 if v < 1 else v

    s = clean_text(value).lower()
    if not s:
        return 0.0

    s = s.replace(',', '.')

    # HH:MM or HH:MM:SS
    m = re.match(r'^\s*(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?\s*$', s)
    if m:
        h = int(m.group(1))
        minutes = int(m.group(2))
        seconds = int(m.group(3) or 0)
        return max(h + minutes / 60 + seconds / 3600, 0.0)

    # "2 ч 30 мин", "2h 30m"
    h = re.search(r'(\d+(?:\.\d+)?)\s*(?:ч|час|h)', s)
    mnt = re.search(r'(\d+(?:\.\d+)?)\s*(?:м|мин|m)', s)
    if h or mnt:
        return max(float(h.group(1)) if h else 0.0, 0.0) + max(float(mnt.group(1)) if mnt else 0.0, 0.0) / 60

    # Plain numeric hours as text.
    try:
        v = float(re.sub(r'[^0-9.\-]', '', s))
        return max(v, 0.0)
    except Exception:
        return 0.0

def import_1c_excel(db: Session, path: str, source_file: str) -> dict:
    df = pd.read_excel(path)
    cols = {k: find_col(df, v) for k, v in COLS.items()}
    required = ["plate", "departure", "return"]
    missing = [k for k in required if not cols[k]]
    if missing:
        raise ValueError(
            f"Не найдены обязательные колонки: {missing}. Колонки файла: {list(df.columns)}"
        )

    created_shifts = 0
    skipped_duplicates = 0
    skipped_bad_rows = 0
    updated_vehicles = 0
    # key -> WorkShift object processed in this file. 1C exports can contain
    # several rows for one waybill; the special-work value is often present
    # only on a later duplicate row. We must not lose it during deduplication.
    seen_shifts = {}

    for _, row in df.iterrows():
        plate = normalize_plate(row[cols["plate"]]) if cols.get("plate") else ""
        if not plate:
            skipped_bad_rows += 1
            continue

        departure = safe_datetime(row[cols["departure"]])
        ret = safe_datetime(row[cols["return"]])
        if not departure or not ret:
            skipped_bad_rows += 1
            continue

        waybill_ref = (
            normalize_waybill(row[cols["waybill"]]) if cols.get("waybill") else ""
        )
        special_work_hours = round(
            safe_duration_hours(row[cols["special_work"]]) if cols.get("special_work") else 0.0,
            2,
        )

        # Главный бизнес-ключ: Путевой лист + ТС. В 1С поле "Путевой лист" уже содержит уникальный номер и дату.
        # Если колонки нет, используем старый fallback по интервалу.
        if waybill_ref:
            dedup_key = (plate, waybill_ref)
        else:
            dedup_key = (plate, departure.isoformat(), ret.isoformat())

        # Схлопываем дубли внутри самого Excel до записи в БД, но не теряем
        # "Время спец работы до контроля (СБ)", если оно заполнено не в первой строке дубля.
        seen_shift = seen_shifts.get(dedup_key)
        if seen_shift is not None:
            skipped_duplicates += 1
            current_special = round(float(seen_shift.special_work_hours or 0), 2)
            if special_work_hours > current_special:
                seen_shift.special_work_hours = special_work_hours
                # Если это уже существующая смена с Wialon-метриками, проценты и интервал
                # запроса стали неактуальными: сбрасываем синхронизацию.
                if getattr(seen_shift, "id", None):
                    db.query(WialonMetric).filter(WialonMetric.shift_id == seen_shift.id).delete()
                seen_shift.sync_state = "pending"
                seen_shift.sync_attempts = 0
                seen_shift.last_sync_at = None
                seen_shift.last_sync_error = None
            continue

        vehicle = db.query(Vehicle).filter(Vehicle.plate == plate).first()
        if not vehicle:
            vehicle = Vehicle(plate=plate)
            db.add(vehicle)
            db.flush()

        # 1C/dispatch file is NOT the source of truth for vehicle_type.
        # vehicle_type is filled/updated from Wialon during synchronization.
        for attr in ["model", "owner"]:
            c = cols.get(attr)
            if c and pd.notna(row[c]):
                setattr(vehicle, attr, clean_text(row[c]))
        updated_vehicles += 1

        exists_q = db.query(WorkShift).filter(WorkShift.vehicle_id == vehicle.id)
        if waybill_ref:
            exists = exists_q.filter(WorkShift.waybill_ref == waybill_ref).first()
        else:
            exists = exists_q.filter(
                WorkShift.departure_at == departure,
                WorkShift.return_at == ret,
            ).first()
        if exists:
            skipped_duplicates += 1
            # При повторной загрузке можно освежить справочные поля, не плодя смену.
            # Если поменялся интервал 1С или спецработа СБ, старые Wialon-метрики
            # становятся неактуальными: очищаем их и возвращаем смену в очередь синхронизации.
            interval_changed = (
                exists.departure_at != departure
                or exists.return_at != ret
                or round(float(exists.special_work_hours or 0), 2) != special_work_hours
            )
            exists.source_file = source_file
            exists.shift_date = departure.date()
            exists.shift_type = (
                norm_shift(row[cols["shift"]]) if cols.get("shift") else "unknown"
            )
            exists.departure_at = departure
            exists.return_at = ret
            exists.special_work_hours = special_work_hours
            exists.contractor_department = (
                clean_text(row[cols["department"]])
                if cols.get("department") and pd.notna(row[cols["department"]])
                else exists.contractor_department
            )
            if interval_changed:
                db.query(WialonMetric).filter(WialonMetric.shift_id == exists.id).delete()
                exists.sync_state = "pending"
                exists.sync_attempts = 0
                exists.last_sync_at = None
                exists.last_sync_error = None
            seen_shifts[dedup_key] = exists
            continue

        shift = WorkShift(
            vehicle_id=vehicle.id,
            source_file=source_file,
            waybill_ref=waybill_ref or None,
            shift_date=departure.date(),
            shift_type=(
                norm_shift(row[cols["shift"]]) if cols.get("shift") else "unknown"
            ),
            departure_at=departure,
            return_at=ret,
            special_work_hours=special_work_hours,
            contractor_department=(
                clean_text(row[cols["department"]])
                if cols.get("department") and pd.notna(row[cols["department"]])
                else None
            ),
        )
        db.add(shift)
        seen_shifts[dedup_key] = shift
        created_shifts += 1

    db.commit()

    dispatch_wialon_update = None
    try:
        # After every new dispatch upload, update Wialon with the latest DAY shift from this exact file:
        # - write 1C department to the configured Wialon unit field;
        # - rebuild the permanent Wialon group "РАЗНАРЯДКА".
        from .dispatch_wialon import sync_latest_day_dispatch_to_wialon

        dispatch_wialon_update = sync_latest_day_dispatch_to_wialon(
            db, source_file=source_file
        )
    except Exception as e:
        # Import must stay successful even if Wialon is temporarily unavailable.
        dispatch_wialon_update = {"status": "error", "error": str(e)}

    return {
        "vehicles_processed": updated_vehicles,
        "shifts_created": created_shifts,
        "duplicates_skipped_or_updated": skipped_duplicates,
        "bad_rows_skipped": skipped_bad_rows,
        "dedup_rule": "plate + waybill_ref when column 'Путевой лист' exists; otherwise plate + departure_at + return_at",
        "special_work_column": cols.get("special_work"),
        "special_work_rule": "effective_hours = return_at - departure_at + special_work_hours - 1 hour lunch break",
        "dispatch_wialon_update": dispatch_wialon_update,
    }
