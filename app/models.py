from sqlalchemy import Column, Integer, String, DateTime, Date, Numeric, Boolean, ForeignKey, UniqueConstraint, Text
from sqlalchemy.orm import relationship
from .db import Base

class Vehicle(Base):
    __tablename__ = "vehicles"
    id = Column(Integer, primary_key=True)
    plate = Column(String(64), unique=True, index=True, nullable=False)
    model = Column(String(255))
    vehicle_type = Column(String(255))
    owner = Column(String(255))
    department = Column(String(255))
    has_useful_work_sensor = Column(Boolean, default=False)
    useful_work_sensor_name = Column(String(255))


class ExcludedVehicle(Base):
    __tablename__ = "excluded_vehicles"
    id = Column(Integer, primary_key=True)
    plate = Column(String(64), unique=True, index=True, nullable=False)
    reason = Column(String(255))
    is_active = Column(Boolean, default=True, index=True)
    created_at = Column(DateTime)

class VehicleWialonLink(Base):
    __tablename__ = "vehicle_wialon_links"
    id = Column(Integer, primary_key=True)
    plate_1c = Column(String(64), unique=True, index=True, nullable=False)
    wialon_unit_id = Column(Integer, nullable=False, index=True)
    wialon_unit_name = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True, index=True)
    last_checked_at = Column(DateTime)
    created_at = Column(DateTime)

class WorkShift(Base):
    __tablename__ = "work_shifts"
    id = Column(Integer, primary_key=True)
    vehicle_id = Column(Integer, ForeignKey("vehicles.id"), nullable=False)
    source_file = Column(String(255))
    shift_date = Column(Date, index=True)
    shift_type = Column(String(16), index=True)  # day / night / unknown
    departure_at = Column(DateTime, index=True)
    return_at = Column(DateTime, index=True)
    special_work_hours = Column(Numeric(10, 2), default=0)  # 1C: Путевой лист.Задание.Время спец работы до контроля (СБ)
    contractor_department = Column(String(255))
    waybill_ref = Column(String(255), index=True)  # Путевой лист: уникальный номер + дата из 1С
    # Synchronization queue state. Normal sync processes only pending rows.
    # failed rows are retried only by the dedicated "Повторить сбойные" action.
    sync_state = Column(String(32), default="pending", index=True)  # pending / synced / failed / skipped
    sync_attempts = Column(Integer, default=0)
    last_sync_at = Column(DateTime)
    last_sync_error = Column(Text)
    vehicle = relationship("Vehicle")
    metrics = relationship("WialonMetric", back_populates="shift", uselist=False)
    __table_args__ = (UniqueConstraint("vehicle_id", "waybill_ref", name="uq_vehicle_waybill"),)

class WialonMetric(Base):
    __tablename__ = "wialon_metrics"
    id = Column(Integer, primary_key=True)
    shift_id = Column(Integer, ForeignKey("work_shifts.id"), unique=True, nullable=False)
    engine_hours = Column(Numeric(10, 2), default=0)
    useful_work_hours = Column(Numeric(10, 2), default=0)
    engine_work_percent = Column(Numeric(10, 2))
    mechanism_work_percent = Column(Numeric(10, 2))
    raw_json = Column(Text)
    shift = relationship("WorkShift", back_populates="metrics")

class WialonReportSetting(Base):
    __tablename__ = "wialon_report_settings"
    id = Column(Integer, primary_key=True)
    code = Column(String(64), unique=True, nullable=False)  # gps / useful_work
    resource_id = Column(String(64))
    template_id = Column(String(64))
    template_name = Column(String(255))
    report_object_type = Column(String(64), default="avl_unit")  # avl_unit for our current logic
    table_index = Column(Integer, default=0)
    unit_group_id = Column(String(64))  # legacy/debug only
    plate_col = Column(String(255), default="1")
    engine_hours_col = Column(String(255), default="2")
    useful_work_col = Column(String(255), default="3")
    engine_percent_col = Column(String(255), default="4")
    mechanism_percent_col = Column(String(255), default="5")


class WialonSyncError(Base):
    __tablename__ = "wialon_sync_errors"
    id = Column(Integer, primary_key=True)
    shift_id = Column(Integer, ForeignKey("work_shifts.id"), index=True, nullable=True)
    plate = Column(String(64), index=True, nullable=False)
    error_type = Column(String(64), index=True)
    error_message = Column(Text)
    is_resolved = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime, index=True)
    resolved_at = Column(DateTime)
    shift = relationship("WorkShift")
