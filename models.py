"""SQLAlchemy ORM models for Landlord, Tenants, Rent Records, Electricity Bills, Payments, and Complaints."""

from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


def utcnow() -> datetime:
    """Return timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class AppMeta(Base):
    """Key-value application metadata (tracks one-time initial seeding)."""

    __tablename__ = "app_meta"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255), nullable=False)


class Landlord(Base):
    """Landlord / Admin account and UPI payment collection details."""

    __tablename__ = "landlords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    upi_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    upi_account_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    upi_qr_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Tenant(Base):
    """Tenant (renter) profile and authentication credentials."""

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str] = mapped_column(String(25), nullable=False)
    room_number: Mapped[str] = mapped_column(String(50), nullable=False)
    monthly_base_rent: Mapped[float] = mapped_column(Float, nullable=False)
    security_deposit: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    join_date: Mapped[date] = mapped_column(Date, nullable=False)
    login_id: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    advance_balance: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    rent_records: Mapped[list["RentRecord"]] = relationship(
        back_populates="tenant",
        cascade="all, delete-orphan",
        order_by="desc(RentRecord.billing_month)",
    )
    electricity_bills: Mapped[list["ElectricityBill"]] = relationship(
        back_populates="tenant",
        cascade="all, delete-orphan",
        order_by="desc(ElectricityBill.billing_month)",
    )
    payments: Mapped[list["PaymentRecord"]] = relationship(
        back_populates="tenant",
        cascade="all, delete-orphan",
        order_by="desc(PaymentRecord.created_at)",
    )
    transactions: Mapped[list["Transaction"]] = relationship(
        back_populates="tenant",
        cascade="all, delete-orphan",
        order_by="desc(Transaction.payment_timestamp)",
    )
    complaints: Mapped[list["Complaint"]] = relationship(
        back_populates="tenant",
        cascade="all, delete-orphan",
        order_by="desc(Complaint.created_at)",
    )


class RentRecord(Base):
    """Monthly rent ledger record per tenant and billing month (YYYY-MM)."""

    __tablename__ = "rent_records"
    __table_args__ = (
        UniqueConstraint("tenant_id", "billing_month", name="uq_rent_tenant_month"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    billing_month: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    base_rent: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    electricity_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_due: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    amount_paid: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    pending_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="Pending")
    last_payment_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    tenant: Mapped["Tenant"] = relationship(back_populates="rent_records")
    payments: Mapped[list["PaymentRecord"]] = relationship(
        back_populates="rent_record",
        cascade="all, delete-orphan",
        order_by="desc(PaymentRecord.created_at)",
    )

    def recalculate(self) -> None:
        """Recompute total_due, pending_amount, and Paid/Pending status cleanly."""
        self.base_rent = round(max(0.0, float(self.base_rent or 0.0)), 2)
        self.electricity_amount = round(max(0.0, float(self.electricity_amount or 0.0)), 2)
        self.total_due = round(self.base_rent + self.electricity_amount, 2)
        self.amount_paid = round(max(0.0, float(self.amount_paid or 0.0)), 2)
        self.pending_amount = round(max(0.0, self.total_due - self.amount_paid), 2)
        self.status = "Paid" if self.pending_amount <= 0.0 else "Pending"


class ElectricityBill(Base):
    """Manual electricity meter reading and calculated bill for a tenant & month."""

    __tablename__ = "electricity_bills"
    __table_args__ = (
        UniqueConstraint("tenant_id", "billing_month", name="uq_elec_tenant_month"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    billing_month: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    previous_reading: Mapped[float] = mapped_column(Float, nullable=False)
    current_reading: Mapped[float] = mapped_column(Float, nullable=False)
    units_used: Mapped[float] = mapped_column(Float, nullable=False)
    rate_per_unit: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    total_amount: Mapped[float] = mapped_column(Float, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    tenant: Mapped["Tenant"] = relationship(back_populates="electricity_bills")


class PaymentRecord(Base):
    """Individual payment or adjustment entry for transparent rent history."""

    __tablename__ = "payment_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rent_record_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("rent_records.id", ondelete="CASCADE"), nullable=False, index=True
    )
    billing_month: Mapped[str] = mapped_column(String(7), nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    payment_mode: Mapped[str] = mapped_column(String(30), nullable=False, default="UPI")
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    tenant: Mapped["Tenant"] = relationship(back_populates="payments")
    rent_record: Mapped["RentRecord"] = relationship(back_populates="payments")


class Transaction(Base):
    """Complete payment transaction ledger with UTR verification, screenshots, and approval status."""

    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    transaction_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False, index=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rent_record_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("rent_records.id", ondelete="SET NULL"), nullable=True, index=True
    )
    billing_month: Mapped[str] = mapped_column(String(7), nullable=False, index=True)
    base_rent_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    electricity_bill_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    amount_paid: Mapped[float] = mapped_column(Float, nullable=False)
    utr_number: Mapped[Optional[str]] = mapped_column(String(30), nullable=True, index=True)
    screenshot_path: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    payment_mode: Mapped[str] = mapped_column(String(30), nullable=False, default="UPI")
    payment_type: Mapped[str] = mapped_column(String(30), nullable=False, default="Monthly Rent")
    advance_credited_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    payment_date: Mapped[date] = mapped_column(Date, nullable=False)
    payment_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="Pending Verification", index=True
    )
    review_note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    tenant: Mapped["Tenant"] = relationship(back_populates="transactions")


class Complaint(Base):
    """Maintenance issue or complaint submitted by a tenant with optional video."""

    __tablename__ = "complaints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(150), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    urgency: Mapped[str] = mapped_column(String(20), nullable=False, default="Medium")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="Open")
    video_filename: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    video_original_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    video_mime_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    video_size_bytes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    landlord_note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    tenant: Mapped["Tenant"] = relationship(back_populates="complaints")
