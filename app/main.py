from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from .db import Base, engine, SessionLocal
from sqlalchemy import text
from .routers import admin, imports, dashboard, wialon_admin, ops_dashboard
from .models import ExcludedVehicle
from datetime import datetime

Base.metadata.create_all(bind=engine)


def ensure_lightweight_migrations():
    """MVP-safe schema upgrades for existing SQLite/PostgreSQL-lite deployments.
    Keeps old test.db usable after adding WorkShift sync queue fields.
    """
    with engine.begin() as conn:
        dialect = engine.dialect.name
        if dialect == "sqlite":
            cols = {row[1] for row in conn.execute(text("PRAGMA table_info(work_shifts)")).fetchall()}
            def add_col(name: str, ddl: str):
                if name not in cols:
                    conn.execute(text(f"ALTER TABLE work_shifts ADD COLUMN {ddl}"))
            add_col("sync_state", "sync_state VARCHAR(32) DEFAULT 'pending'")
            add_col("sync_attempts", "sync_attempts INTEGER DEFAULT 0")
            add_col("last_sync_at", "last_sync_at DATETIME")
            add_col("last_sync_error", "last_sync_error TEXT")
            add_col("special_work_hours", "special_work_hours NUMERIC DEFAULT 0")
            conn.execute(text("UPDATE work_shifts SET sync_state='pending' WHERE sync_state IS NULL OR sync_state=''"))
            conn.execute(text("UPDATE work_shifts SET special_work_hours=0 WHERE special_work_hours IS NULL"))
        else:
            # PostgreSQL-friendly best effort for later production move.
            conn.execute(text("ALTER TABLE work_shifts ADD COLUMN IF NOT EXISTS sync_state VARCHAR(32) DEFAULT 'pending'"))
            conn.execute(text("ALTER TABLE work_shifts ADD COLUMN IF NOT EXISTS sync_attempts INTEGER DEFAULT 0"))
            conn.execute(text("ALTER TABLE work_shifts ADD COLUMN IF NOT EXISTS last_sync_at TIMESTAMP"))
            conn.execute(text("ALTER TABLE work_shifts ADD COLUMN IF NOT EXISTS last_sync_error TEXT"))
            conn.execute(text("ALTER TABLE work_shifts ADD COLUMN IF NOT EXISTS special_work_hours NUMERIC(10, 2) DEFAULT 0"))
            conn.execute(text("UPDATE work_shifts SET sync_state='pending' WHERE sync_state IS NULL OR sync_state=''"))
            conn.execute(text("UPDATE work_shifts SET special_work_hours=0 WHERE special_work_hours IS NULL"))


ensure_lightweight_migrations()


def seed_default_excluded_vehicles():
    default_plates = ["33AJF872", "33AHZ941", "33AHZ947", "33AHZ660"]
    db = SessionLocal()
    try:
        for plate in default_plates:
            item = db.query(ExcludedVehicle).filter(ExcludedVehicle.plate == plate).first()
            if not item:
                db.add(ExcludedVehicle(plate=plate, reason="Исключено из расчёта по умолчанию", is_active=True, created_at=datetime.now()))
            else:
                item.is_active = True
        db.commit()
    finally:
        db.close()

seed_default_excluded_vehicles()

app = FastAPI(title="Tech BI / Wialon Productivity")
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(admin.router)
app.include_router(imports.router)
app.include_router(ops_dashboard.router)
app.include_router(dashboard.router)
app.include_router(wialon_admin.router)

@app.get("/")
def root():
    return {"status": "ok", "service": "Tech BI"}
