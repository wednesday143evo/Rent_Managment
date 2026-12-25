"""FastAPI entrypoint and routes for the Rent Management Dashboard."""

import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import desc, or_
from sqlalchemy.orm import Session, joinedload
from starlette.middleware.sessions import SessionMiddleware

from auth import (
    format_inr,
    format_month_label,
    get_session_secret,
    get_session_user,
    hash_password,
    require_landlord,
    require_tenant,
    verify_password,
)
from database import Base, SessionLocal, engine, ensure_sqlite_schema_updates, get_db

try:
    import qrcode
except ImportError:  # pragma: no cover
    qrcode = None
from models import (
    AppMeta,
    Complaint,
    ElectricityBill,
    Landlord,
    PaymentRecord,
    RentRecord,
    Tenant,
    Transaction,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ["RENT_DATA_DIR"]) if os.environ.get("RENT_DATA_DIR") else BASE_DIR
UPLOAD_VIDEO_DIR = DATA_DIR / "uploads" / "videos"
UPLOAD_SCREENSHOT_DIR = DATA_DIR / "uploads" / "screenshots"
UPLOAD_QR_DIR = DATA_DIR / "uploads" / "qr"

for _dir in (TEMPLATES_DIR, STATIC_DIR, UPLOAD_VIDEO_DIR, UPLOAD_SCREENSHOT_DIR, UPLOAD_QR_DIR):
    _dir.mkdir(parents=True, exist_ok=True)

ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm"}
VIDEO_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}
ALLOWED_UPLOAD_CONTENT_TYPES = {
    "video/mp4",
    "video/quicktime",
    "video/webm",
    "application/octet-stream",
}
MAX_VIDEO_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB
ALLOWED_SCREENSHOT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
SCREENSHOT_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MAX_SCREENSHOT_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_QR_SIZE_BYTES = 15 * 1024 * 1024  # 15 MB (preserve high-res QR uploads losslessly)
ALLOWED_URGENCIES = {"Low", "Medium", "High", "Urgent"}
ALLOWED_COMPLAINT_STATUSES = {"Open", "In Progress", "Resolved"}
ALLOWED_PAYMENT_MODES = {"UPI", "Cash", "Bank Transfer", "Adjustment"}
ALLOWED_TRANSACTION_STATUSES = {"Pending Verification", "Approved/Paid", "Rejected"}
UTR_PATTERN = re.compile(r"^\d{12}$")
UPI_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{2,}@[a-zA-Z0-9._-]{2,}$")
MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def current_month_str() -> str:
    """Return current local calendar month formatted as YYYY-MM."""
    return date.today().strftime("%Y-%m")


def validate_month_str(month: Optional[str]) -> str:
    """Validate and return YYYY-MM string or default to current month."""
    if not month:
        return current_month_str()
    cleaned = month.strip()
    if not MONTH_PATTERN.match(cleaned):
        raise HTTPException(status_code=400, detail="Billing month must be in YYYY-MM format")
    return cleaned


def shift_month(month_str: str, offset: int) -> str:
    """Return YYYY-MM shifted by `offset` months."""
    year, month = map(int, month_str.split("-"))
    total_months = year * 12 + (month - 1) + offset
    new_year, new_month_zero = divmod(total_months, 12)
    return f"{new_year:04d}-{new_month_zero + 1:02d}"


def build_month_options(db: Session, selected_month: str, tenant_id: Optional[int] = None) -> list[dict]:
    """Generate sorted month selector options spanning DB history and nearby calendar months."""
    months = {selected_month, current_month_str()}
    for offset in range(-4, 2):
        months.add(shift_month(current_month_str(), offset))

    rent_query = db.query(RentRecord.billing_month)
    elec_query = db.query(ElectricityBill.billing_month)
    if tenant_id is not None:
        rent_query = rent_query.filter(RentRecord.tenant_id == tenant_id)
        elec_query = elec_query.filter(ElectricityBill.tenant_id == tenant_id)

    for (m,) in rent_query.distinct().all():
        months.add(m)
    for (m,) in elec_query.distinct().all():
        months.add(m)

    sorted_months = sorted(months, reverse=True)
    return [{"value": m, "label": format_month_label(m)} for m in sorted_months]


def normalize_indian_wa_phone(phone: str) -> str:
    """Normalize phone number into '91<10-digit-number>' format for WhatsApp wa.me links."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    if len(digits) == 11 and digits.startswith("0"):
        return f"91{digits[1:]}"
    if len(digits) == 10:
        return f"91{digits}"
    if digits.startswith("91"):
        return digits
    return f"91{digits}"


def build_whatsapp_reminder_url(
    tenant: Tenant,
    rent: RentRecord,
    electricity: Optional[ElectricityBill],
    billing_month: str,
) -> Optional[str]:
    """Generate a URL-encoded WhatsApp Click-to-Chat rent reminder link for pending tenants."""
    if rent.status != "Pending" or rent.pending_amount <= 0:
        return None

    wa_phone = normalize_indian_wa_phone(tenant.phone)
    month_label = format_month_label(billing_month)

    if electricity is not None:
        units_str = f"{electricity.units_used:g}"
        elec_line = (
            f"Electricity Bill: {format_inr(rent.electricity_amount)} "
            f"({units_str} units x {format_inr(electricity.rate_per_unit)}/unit)"
        )
    elif rent.electricity_amount > 0:
        elec_line = f"Electricity Bill: {format_inr(rent.electricity_amount)}"
    else:
        elec_line = "Electricity Bill: ₹0 (Not billed)"

    lines = [
        f"Hello {tenant.full_name},",
        f"Rent reminder for {month_label} ({tenant.room_number}):",
        "",
        f"Monthly Base Rent: {format_inr(rent.base_rent)}",
        elec_line,
        f"Total Monthly Due: {format_inr(rent.total_due)}",
    ]
    if rent.amount_paid > 0:
        lines.append(f"Paid So Far: {format_inr(rent.amount_paid)}")
    lines.extend(
        [
            f"Total Pending (Baki): {format_inr(rent.pending_amount)}",
            "",
            "Please pay the pending balance at your earliest convenience. Thank you!",
        ]
    )
    encoded_text = quote("\n".join(lines), safe="")
    return f"https://wa.me/{wa_phone}?text={encoded_text}"


def sanitize_upi_note(room_number: str) -> str:
    """Return a short alphanumeric UPI transaction note without spaces or special chars (e.g. RentRoom101)."""
    alnum_room = re.sub(r"[^A-Za-z0-9]", "", room_number or "")
    return f"Rent{alnum_room}"[:35] or "RentPayment"


def build_sanitized_upi_query(
    upi_id: str,
    account_name: str,
    amount: float,
    room_number: str,
) -> tuple[str, str, str, str, str]:
    """Sanitize and URL-encode all UPI intent parameters cleanly without ₹, commas, or raw spaces."""
    pa_clean = re.sub(r"\s+", "", (upi_id or "").strip())
    pn_clean = re.sub(r"\s+", " ", (account_name or "Landlord").strip())
    am_clean = f"{round(max(0.0, float(amount)), 2):.2f}"
    note_clean = sanitize_upi_note(room_number)
    query_params = (
        f"pa={quote(pa_clean, safe='@._-')}"
        f"&pn={quote(pn_clean, safe='')}"
        f"&am={am_clean}"
        f"&cu=INR"
        f"&tn={quote(note_clean, safe='')}"
    )
    return pa_clean, pn_clean, am_clean, note_clean, query_params


def render_qr_svg(data: str) -> Optional[str]:
    """Generate a high-contrast inline SVG QR code with a full 4-module white quiet zone."""
    if qrcode is None or not data:
        return None
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=1,
        border=4,
    )
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix)
    paths = []
    for y, row in enumerate(matrix):
        for x, cell in enumerate(row):
            if cell:
                paths.append(f"M{x},{y}h1v1h-1z")
    d_attr = "".join(paths)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
        f'style="width: 260px; height: 260px; object-fit: contain;" '
        f'class="mx-auto block" shape-rendering="crispEdges" role="img" '
        f'aria-label="Scan UPI QR Code">'
        f'<rect width="{size}" height="{size}" fill="#ffffff"/>'
        f'<path d="{d_attr}" fill="#000000"/>'
        f"</svg>"
    )


def build_upi_payment_data(
    landlord: Optional[Landlord],
    tenant: Tenant,
    rent: RentRecord,
) -> dict:
    """Build sanitized, URL-encoded UPI deep links (generic + GPay/PhonePe/Paytm) and QR fallback."""
    upi_id = re.sub(r"\s+", "", (landlord.upi_id or "").strip()) if landlord else ""
    account_name = (
        re.sub(r"\s+", " ", (landlord.upi_account_name or landlord.full_name or "Landlord").strip())
        if landlord
        else "Landlord"
    )
    static_qr_url = f"/{landlord.upi_qr_path}" if landlord and landlord.upi_qr_path else None
    payable_amount = round(rent.pending_amount if rent.pending_amount > 0 else rent.total_due, 2)
    note_str = sanitize_upi_note(tenant.room_number)

    if not upi_id:
        return {
            "configured": False,
            "upi_id": "",
            "account_name": account_name,
            "payable_amount": payable_amount,
            "payable_amount_inr": format_inr(payable_amount),
            "note": note_str,
            "generic_url": None,
            "gpay_url": None,
            "phonepe_url": None,
            "paytm_url": None,
            "static_qr_url": static_qr_url,
            "generated_qr_svg": None,
        }

    pa_clean, pn_clean, _, note_clean, query_params = build_sanitized_upi_query(
        upi_id, account_name, payable_amount, tenant.room_number
    )
    generic_url = f"upi://pay?{query_params}"
    return {
        "configured": True,
        "upi_id": pa_clean,
        "account_name": pn_clean,
        "payable_amount": payable_amount,
        "payable_amount_inr": format_inr(payable_amount),
        "note": note_clean,
        "generic_url": generic_url,
        "gpay_url": f"tez://upi/pay?{query_params}",
        "phonepe_url": f"phonepe://pay?{query_params}",
        "paytm_url": f"paytmmp://pay?{query_params}",
        "static_qr_url": static_qr_url,
        "generated_qr_svg": render_qr_svg(generic_url) if payable_amount > 0 else None,
    }


def auto_apply_advance_to_record(db: Session, tenant: Tenant, record: RentRecord) -> float:
    """Deduct from tenant's advance_balance toward record's pending_amount and log transaction."""
    record.recalculate()
    adv = round(max(0.0, float(tenant.advance_balance or 0.0)), 2)
    pending = record.pending_amount
    if adv <= 0.0 or pending <= 0.0:
        if record.status == "Pending" and record.notes == "Paid (From Advance)":
            record.notes = None
        return 0.0

    deducted = round(min(adv, pending), 2)
    tenant.advance_balance = round(adv - deducted, 2)
    record.amount_paid = round(record.amount_paid + deducted, 2)
    record.last_payment_date = date.today()
    record.recalculate()

    if record.status == "Paid":
        record.notes = "Paid (From Advance)"
        note = f"Paid (From Advance) — {format_inr(deducted)} auto-adjusted from Advance Balance"
    else:
        note = f"Auto-adjusted {format_inr(deducted)} from Advance Balance"
        record.notes = note

    db.add(
        PaymentRecord(
            tenant_id=tenant.id,
            rent_record_id=record.id,
            billing_month=record.billing_month,
            amount=deducted,
            payment_mode="Advance Wallet",
            payment_date=date.today(),
            note=note,
        )
    )
    now_utc = datetime.now(timezone.utc)
    db.add(
        Transaction(
            transaction_id=generate_transaction_id(),
            tenant_id=tenant.id,
            rent_record_id=record.id,
            billing_month=record.billing_month,
            base_rent_amount=record.base_rent,
            electricity_bill_amount=record.electricity_amount,
            amount_paid=deducted,
            utr_number=None,
            payment_mode="Advance Wallet",
            payment_type="Advance Adjustment",
            advance_credited_amount=0.0,
            payment_date=date.today(),
            payment_timestamp=now_utc,
            status="Approved/Paid",
            review_note=note,
            reviewed_at=now_utc,
        )
    )
    return deducted


def ensure_rent_record(
    db: Session,
    tenant: Tenant,
    billing_month: str,
    apply_advance: bool = True,
) -> RentRecord:
    """Fetch or create a RentRecord for (tenant, billing_month) synchronized with ElectricityBill & Advance."""
    record = (
        db.query(RentRecord)
        .filter(RentRecord.tenant_id == tenant.id, RentRecord.billing_month == billing_month)
        .first()
    )
    if record is None:
        elec = (
            db.query(ElectricityBill)
            .filter(
                ElectricityBill.tenant_id == tenant.id,
                ElectricityBill.billing_month == billing_month,
            )
            .first()
        )
        elec_amt = elec.total_amount if elec else 0.0
        record = RentRecord(
            tenant_id=tenant.id,
            billing_month=billing_month,
            base_rent=tenant.monthly_base_rent,
            electricity_amount=elec_amt,
            amount_paid=0.0,
        )
        record.recalculate()
        db.add(record)
        db.flush()
        if apply_advance:
            auto_apply_advance_to_record(db, tenant, record)
    return record


def ensure_month_ledgers(db: Session, billing_month: str) -> list[Tenant]:
    """Ensure all active tenants have a RentRecord for `billing_month` and apply advance wallet."""
    tenants = db.query(Tenant).order_by(Tenant.room_number.asc(), Tenant.full_name.asc()).all()
    curr_m = current_month_str()
    changed_any = False
    for tenant in tenants:
        existing = (
            db.query(RentRecord)
            .filter(RentRecord.tenant_id == tenant.id, RentRecord.billing_month == billing_month)
            .first()
        )
        if existing is None:
            join_month = tenant.join_date.strftime("%Y-%m")
            if billing_month >= join_month or billing_month == curr_m:
                ensure_rent_record(db, tenant, billing_month, apply_advance=True)
                changed_any = True
        elif billing_month >= curr_m and existing.pending_amount > 0 and (tenant.advance_balance or 0.0) > 0:
            if auto_apply_advance_to_record(db, tenant, existing) > 0:
                changed_any = True
    if changed_any:
        db.commit()
    return tenants


def safe_remove_upload(base_dir: Path, filename_or_path: Optional[str]) -> None:
    """Safely remove an uploaded file inside `base_dir` without traversing directories."""
    if not filename_or_path:
        return
    clean_name = Path(filename_or_path).name
    target = (base_dir / clean_name).resolve()
    try:
        if target.parent == base_dir.resolve() and target.is_file():
            target.unlink()
    except OSError:
        pass


def safe_remove_video(filename: Optional[str]) -> None:
    """Delete an uploaded video file inside UPLOAD_VIDEO_DIR safely."""
    safe_remove_upload(UPLOAD_VIDEO_DIR, filename)


def generate_transaction_id() -> str:
    """Generate a unique readable Transaction ID (e.g. TXN-20261225-A1B2C3)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"TXN-{stamp}-{uuid.uuid4().hex[:6].upper()}"


def validate_utr_number(raw: Optional[str], required: bool = True) -> Optional[str]:
    """Normalize and validate a 12-digit UTR / Reference number."""
    cleaned = re.sub(r"[\s-]+", "", raw or "")
    if not cleaned:
        if required:
            raise HTTPException(
                status_code=400,
                detail="12-digit UTR / Reference Number is required.",
            )
        return None
    if not UTR_PATTERN.match(cleaned):
        raise HTTPException(
            status_code=400,
            detail="UTR / Reference Number must be exactly 12 digits (e.g. 435912345678).",
        )
    return cleaned


def create_approved_transaction(
    db: Session,
    tenant: Tenant,
    record: RentRecord,
    amount_paid: float,
    payment_mode: str,
    payment_date: date,
    utr_number: Optional[str] = None,
    payment_type: str = "Monthly Rent",
    advance_credited_amount: float = 0.0,
    review_note: Optional[str] = None,
) -> Transaction:
    """Insert an Approved/Paid transaction snapshot synchronized with a rent record."""
    now_utc = datetime.now(timezone.utc)
    txn = Transaction(
        transaction_id=generate_transaction_id(),
        tenant_id=tenant.id,
        rent_record_id=record.id,
        billing_month=record.billing_month,
        base_rent_amount=record.base_rent,
        electricity_bill_amount=record.electricity_amount,
        amount_paid=round(amount_paid, 2),
        utr_number=utr_number,
        payment_mode=payment_mode,
        payment_type=payment_type,
        advance_credited_amount=round(advance_credited_amount, 2),
        payment_date=payment_date,
        payment_timestamp=now_utc,
        status="Approved/Paid",
        review_note=review_note,
        reviewed_at=now_utc,
    )
    db.add(txn)
    return txn


def serialize_rent_summary(db: Session, billing_month: str) -> dict:
    """Compute top summary metrics for the given billing month."""
    records = (
        db.query(RentRecord)
        .filter(RentRecord.billing_month == billing_month)
        .all()
    )
    total_collected = round(sum(r.amount_paid for r in records), 2)
    total_pending = round(sum(r.pending_amount for r in records), 2)
    total_expected = round(sum(r.total_due for r in records), 2)
    total_electricity = round(sum(r.electricity_amount for r in records), 2)
    paid_count = sum(1 for r in records if r.status == "Paid")
    pending_count = sum(1 for r in records if r.status == "Pending")
    open_complaints = (
        db.query(Complaint)
        .filter(Complaint.status.in_(["Open", "In Progress"]))
        .count()
    )
    return {
        "billing_month": billing_month,
        "month_label": format_month_label(billing_month),
        "total_collected": total_collected,
        "total_collected_inr": format_inr(total_collected),
        "total_pending": total_pending,
        "total_pending_inr": format_inr(total_pending),
        "total_expected": total_expected,
        "total_expected_inr": format_inr(total_expected),
        "total_electricity": total_electricity,
        "total_electricity_inr": format_inr(total_electricity),
        "paid_count": paid_count,
        "pending_count": pending_count,
        "total_tenants": db.query(Tenant).count(),
        "open_complaints": open_complaints,
    }


def seed_initial_data(db: Session) -> None:
    """Create default Landlord account and one-time sample Indian rental data on first launch."""
    admin_username = os.environ.get("RENT_ADMIN_USERNAME", "admin").strip() or "admin"
    admin_password = os.environ.get("RENT_ADMIN_PASSWORD", "admin123")

    landlord = db.query(Landlord).filter(Landlord.username == admin_username).first()
    if landlord is None:
        landlord = Landlord(
            username=admin_username,
            full_name="Rajesh Kumar",
            password_hash=hash_password(admin_password),
            upi_id="rajesh.rent@okicici",
            upi_account_name="Rajesh Kumar",
        )
        db.add(landlord)
        db.commit()

    seeded = db.query(AppMeta).filter(AppMeta.key == "initial_seed_done").first()
    if seeded is not None:
        return

    curr_month = current_month_str()
    today = date.today()

    sample_tenants = [
        Tenant(
            full_name="Aarav Sharma",
            phone="+91 98765 43210",
            room_number="Flat 101",
            monthly_base_rent=14000.0,
            security_deposit=28000.0,
            join_date=date(today.year, 3, 1) if today.month >= 3 else date(today.year - 1, 3, 1),
            login_id="flat101",
            password_hash=hash_password("tenant123"),
        ),
        Tenant(
            full_name="Priya Nair",
            phone="+91 98201 11223",
            room_number="Flat 102",
            monthly_base_rent=12500.0,
            security_deposit=25000.0,
            join_date=date(today.year, 6, 15) if today.month >= 6 else date(today.year - 1, 6, 15),
            login_id="flat102",
            password_hash=hash_password("tenant123"),
        ),
        Tenant(
            full_name="Rohan Verma",
            phone="+91 99112 33445",
            room_number="Room 204",
            monthly_base_rent=9500.0,
            security_deposit=19000.0,
            join_date=date(today.year, 9, 1) if today.month >= 9 else date(today.year - 1, 9, 1),
            login_id="room204",
            password_hash=hash_password("tenant123"),
        ),
    ]
    db.add_all(sample_tenants)
    db.flush()

    t1, t2, t3 = sample_tenants

    # Flat 101: Electricity billed & Paid in full
    elec1 = ElectricityBill(
        tenant_id=t1.id,
        billing_month=curr_month,
        previous_reading=1240.0,
        current_reading=1365.0,
        units_used=125.0,
        rate_per_unit=10.0,
        total_amount=1250.0,
    )
    rent1 = RentRecord(
        tenant_id=t1.id,
        billing_month=curr_month,
        base_rent=t1.monthly_base_rent,
        electricity_amount=1250.0,
        amount_paid=15250.0,
        last_payment_date=today,
        notes="Paid via UPI",
    )
    rent1.recalculate()
    db.add_all([elec1, rent1])
    db.flush()
    p1 = PaymentRecord(
        tenant_id=t1.id,
        rent_record_id=rent1.id,
        billing_month=curr_month,
        amount=15250.0,
        payment_mode="UPI",
        payment_date=today,
        note="Monthly rent + electricity clear",
    )
    db.add(p1)

    # Flat 102: Electricity billed & Partial payment made
    elec2 = ElectricityBill(
        tenant_id=t2.id,
        billing_month=curr_month,
        previous_reading=880.0,
        current_reading=975.0,
        units_used=95.0,
        rate_per_unit=10.0,
        total_amount=950.0,
    )
    rent2 = RentRecord(
        tenant_id=t2.id,
        billing_month=curr_month,
        base_rent=t2.monthly_base_rent,
        electricity_amount=950.0,
        amount_paid=7000.0,
        last_payment_date=today,
        notes="Part payment received; balance promised by 5th",
    )
    rent2.recalculate()
    db.add_all([elec2, rent2])
    db.flush()
    p2 = PaymentRecord(
        tenant_id=t2.id,
        rent_record_id=rent2.id,
        billing_month=curr_month,
        amount=7000.0,
        payment_mode="UPI",
        payment_date=today,
        note="Advance partial transfer",
    )
    db.add(p2)

    # Room 204: Pending full rent (with a sample Pending Verification UTR submitted by tenant)
    rent3 = RentRecord(
        tenant_id=t3.id,
        billing_month=curr_month,
        base_rent=t3.monthly_base_rent,
        electricity_amount=0.0,
        amount_paid=0.0,
    )
    rent3.recalculate()
    db.add(rent3)
    db.flush()

    now_utc = datetime.now(timezone.utc)
    db.add_all(
        [
            Transaction(
                transaction_id=generate_transaction_id(),
                tenant_id=t1.id,
                rent_record_id=rent1.id,
                billing_month=curr_month,
                base_rent_amount=t1.monthly_base_rent,
                electricity_bill_amount=1250.0,
                amount_paid=15250.0,
                utr_number="435910284712",
                payment_mode="UPI",
                payment_date=today,
                payment_timestamp=now_utc,
                status="Approved/Paid",
                review_note="Verified via GPay statement",
                reviewed_at=now_utc,
            ),
            Transaction(
                transaction_id=generate_transaction_id(),
                tenant_id=t2.id,
                rent_record_id=rent2.id,
                billing_month=curr_month,
                base_rent_amount=t2.monthly_base_rent,
                electricity_bill_amount=950.0,
                amount_paid=7000.0,
                utr_number="435918745201",
                payment_mode="UPI",
                payment_date=today,
                payment_timestamp=now_utc,
                status="Approved/Paid",
                review_note="Partial UPI installment verified",
                reviewed_at=now_utc,
            ),
            Transaction(
                transaction_id=generate_transaction_id(),
                tenant_id=t3.id,
                rent_record_id=rent3.id,
                billing_month=curr_month,
                base_rent_amount=t3.monthly_base_rent,
                electricity_bill_amount=0.0,
                amount_paid=9500.0,
                utr_number="608412398745",
                payment_mode="UPI",
                payment_date=today,
                payment_timestamp=now_utc,
                status="Pending Verification",
            ),
        ]
    )

    # Sample complaints
    db.add_all(
        [
            Complaint(
                tenant_id=t1.id,
                title="Kitchen sink pipe slow leakage",
                description="Water drips slowly from the U-bend under the kitchen sink whenever the tap runs for more than a minute.",
                urgency="High",
                status="In Progress",
                landlord_note="Plumber booked for tomorrow morning 10:30 AM.",
            ),
            Complaint(
                tenant_id=t2.id,
                title="Bedroom ceiling fan regulator flickering",
                description="The fan speed regulator makes a slight buzzing sound at speed 3 and occasionally drops speed.",
                urgency="Medium",
                status="Open",
            ),
        ]
    )

    db.add(AppMeta(key="initial_seed_done", value="1"))
    db.commit()


def backfill_existing_transactions(db: Session) -> None:
    """Backfill transactions table from legacy PaymentRecord entries on existing SQLite DBs."""
    if db.query(Transaction).count() > 0:
        return
    legacy_payments = (
        db.query(PaymentRecord)
        .options(joinedload(PaymentRecord.rent_record))
        .filter(PaymentRecord.amount > 0)
        .all()
    )
    if not legacy_payments:
        return
    for p in legacy_payments:
        rec = p.rent_record
        base_amt = rec.base_rent if rec else 0.0
        elec_amt = rec.electricity_amount if rec else 0.0
        db.add(
            Transaction(
                transaction_id=generate_transaction_id(),
                tenant_id=p.tenant_id,
                rent_record_id=p.rent_record_id,
                billing_month=p.billing_month,
                base_rent_amount=base_amt,
                electricity_bill_amount=elec_amt,
                amount_paid=round(p.amount, 2),
                payment_mode=p.payment_mode,
                payment_date=p.payment_date,
                payment_timestamp=p.created_at or datetime.now(timezone.utc),
                status="Approved/Paid",
                review_note=p.note,
                reviewed_at=p.created_at or datetime.now(timezone.utc),
            )
        )
    db.commit()


def ensure_default_landlord_upi(db: Session) -> None:
    """One-time backfill of demo UPI details on existing landlord rows after schema upgrade."""
    flag = db.query(AppMeta).filter(AppMeta.key == "default_upi_seeded").first()
    if flag is not None:
        return
    landlord = db.query(Landlord).first()
    if landlord is not None and not landlord.upi_id:
        landlord.upi_id = "rajesh.rent@okicici"
        landlord.upi_account_name = landlord.upi_account_name or landlord.full_name
    db.add(AppMeta(key="default_upi_seeded", value="1"))
    db.commit()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize SQLite tables and one-time sample data on startup."""
    Base.metadata.create_all(bind=engine)
    ensure_sqlite_schema_updates()
    db = SessionLocal()
    try:
        seed_initial_data(db)
        ensure_default_landlord_upi(db)
        backfill_existing_transactions(db)
    finally:
        db.close()
    yield


app = FastAPI(title="RentFlow India — Rent Management Dashboard", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=get_session_secret(),
    session_cookie="rentflow_session",
    max_age=60 * 60 * 24 * 7,
    same_site="lax",
    https_only=False,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["inr"] = format_inr
templates.env.filters["month_label"] = format_month_label


# ---------- Pydantic Request Schemas ----------


class TenantCreatePayload(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=5, max_length=25)
    room_number: str = Field(..., min_length=1, max_length=50)
    monthly_base_rent: float = Field(..., ge=0)
    security_deposit: float = Field(0.0, ge=0)
    join_date: date
    login_id: str = Field(..., min_length=2, max_length=80)
    password: str = Field(..., min_length=4, max_length=100)
    billing_month: Optional[str] = None


class TenantUpdatePayload(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=120)
    phone: str = Field(..., min_length=5, max_length=25)
    room_number: str = Field(..., min_length=1, max_length=50)
    monthly_base_rent: float = Field(..., ge=0)
    security_deposit: float = Field(0.0, ge=0)
    join_date: date
    login_id: str = Field(..., min_length=2, max_length=80)
    password: Optional[str] = Field(None, max_length=100)
    billing_month: Optional[str] = None


class PaymentUpdatePayload(BaseModel):
    billing_month: str
    action: str = Field(..., pattern="^(mark_paid|add_payment|set_paid)$")
    amount: Optional[float] = Field(None, ge=0)
    payment_mode: str = Field("UPI", max_length=30)
    payment_date: Optional[date] = None
    utr_number: Optional[str] = Field(None, max_length=30)
    note: Optional[str] = Field(None, max_length=255)


class TransactionStatusPayload(BaseModel):
    status: str
    review_note: Optional[str] = Field(None, max_length=255)


class ElectricityPayload(BaseModel):
    tenant_id: int
    billing_month: str
    previous_reading: float = Field(..., ge=0)
    current_reading: float = Field(..., ge=0)
    rate_per_unit: float = Field(10.0, ge=0)


class ComplaintStatusPayload(BaseModel):
    status: str
    landlord_note: Optional[str] = Field(None, max_length=500)


# ---------- HTML Page Routes ----------


@app.get("/health")
def health_check():
    """Lightweight health check endpoint for Render / load balancers."""
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def root_redirect(request: Request):
    """Redirect authenticated users to their dashboard, otherwise show login."""
    user = get_session_user(request)
    if user:
        if user["role"] == "landlord":
            return RedirectResponse(url="/landlord", status_code=status.HTTP_303_SEE_OTHER)
        return RedirectResponse(url="/tenant", status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, role: str = "landlord", error: Optional[str] = None):
    """Render login screen for Landlord and Tenant roles."""
    user = get_session_user(request)
    if user:
        target = "/landlord" if user["role"] == "landlord" else "/tenant"
        return RedirectResponse(url=target, status_code=status.HTTP_303_SEE_OTHER)
    selected_role = "tenant" if role == "tenant" else "landlord"
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "selected_role": selected_role,
            "error": error,
        },
    )


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    role: str = Form("landlord"),
    login_id: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    """Authenticate Landlord or Tenant credentials and initialize session."""
    cleaned_id = login_id.strip()
    selected_role = "tenant" if role == "tenant" else "landlord"

    if selected_role == "landlord":
        landlord = db.query(Landlord).filter(Landlord.username == cleaned_id).first()
        if not landlord or not verify_password(password, landlord.password_hash):
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "selected_role": "landlord",
                    "error": "Invalid Landlord Login ID or Password.",
                    "prefill_id": cleaned_id,
                },
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        request.session.clear()
        request.session["role"] = "landlord"
        request.session["user_id"] = landlord.id
        request.session["username"] = landlord.username
        request.session["full_name"] = landlord.full_name
        return RedirectResponse(url="/landlord", status_code=status.HTTP_303_SEE_OTHER)

    tenant = db.query(Tenant).filter(Tenant.login_id == cleaned_id).first()
    if not tenant or not verify_password(password, tenant.password_hash):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "selected_role": "tenant",
                "error": "Invalid Tenant Login ID or Password.",
                "prefill_id": cleaned_id,
            },
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    request.session.clear()
    request.session["role"] = "tenant"
    request.session["user_id"] = tenant.id
    request.session["username"] = tenant.login_id
    request.session["full_name"] = tenant.full_name
    return RedirectResponse(url="/tenant", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/logout")
@app.post("/logout")
def logout(request: Request):
    """Clear current user session and return to login page."""
    request.session.clear()
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/landlord", response_class=HTMLResponse)
def landlord_dashboard(
    request: Request,
    month: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Render the complete Landlord (Admin) Management Dashboard."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login?role=landlord", status_code=status.HTTP_303_SEE_OTHER)
    if user["role"] != "landlord":
        return RedirectResponse(url="/tenant", status_code=status.HTTP_303_SEE_OTHER)

    selected_month = validate_month_str(month)
    tenants = ensure_month_ledgers(db, selected_month)
    summary = serialize_rent_summary(db, selected_month)
    month_options = build_month_options(db, selected_month)

    rent_records = (
        db.query(RentRecord)
        .filter(RentRecord.billing_month == selected_month)
        .all()
    )
    rent_by_tenant = {r.tenant_id: r for r in rent_records}

    elec_bills = (
        db.query(ElectricityBill)
        .filter(ElectricityBill.billing_month == selected_month)
        .all()
    )
    elec_by_tenant = {b.tenant_id: b for b in elec_bills}

    # Latest meter readings per tenant to suggest Previous Reading in calculator
    latest_readings: dict[int, float] = {}
    for tenant in tenants:
        current_bill = elec_by_tenant.get(tenant.id)
        if current_bill is not None:
            latest_readings[tenant.id] = current_bill.previous_reading
        else:
            prior_bill = (
                db.query(ElectricityBill)
                .filter(
                    ElectricityBill.tenant_id == tenant.id,
                    ElectricityBill.billing_month < selected_month,
                )
                .order_by(desc(ElectricityBill.billing_month))
                .first()
            )
            latest_readings[tenant.id] = prior_bill.current_reading if prior_bill else 0.0

    tenant_rows = []
    for t in tenants:
        rec = rent_by_tenant.get(t.id) or ensure_rent_record(db, t, selected_month)
        bill = elec_by_tenant.get(t.id)
        tenant_rows.append(
            {
                "tenant": t,
                "rent": rec,
                "electricity": bill,
                "suggested_prev_reading": latest_readings.get(t.id, 0.0),
                "is_partial": rec.status == "Pending" and rec.amount_paid > 0,
                "whatsapp_url": build_whatsapp_reminder_url(t, rec, bill, selected_month),
            }
        )
    db.commit()

    recent_bills = (
        db.query(ElectricityBill)
        .options(joinedload(ElectricityBill.tenant))
        .filter(ElectricityBill.billing_month == selected_month)
        .order_by(desc(ElectricityBill.updated_at))
        .all()
    )

    complaints = (
        db.query(Complaint)
        .options(joinedload(Complaint.tenant))
        .order_by(desc(Complaint.created_at))
        .all()
    )

    pending_verification_count = (
        db.query(Transaction)
        .filter(Transaction.status == "Pending Verification")
        .count()
    )
    landlord_profile = db.query(Landlord).filter(Landlord.id == user["user_id"]).first()

    return templates.TemplateResponse(
        request,
        "landlord_dashboard.html",
        {
            "user": user,
            "landlord_profile": landlord_profile,
            "selected_month": selected_month,
            "month_options": month_options,
            "summary": summary,
            "tenant_rows": tenant_rows,
            "tenants": tenants,
            "recent_bills": recent_bills,
            "complaints": complaints,
            "pending_verification_count": pending_verification_count,
            "today_iso": date.today().isoformat(),
        },
    )


@app.get("/landlord/transactions", response_class=HTMLResponse)
def landlord_transactions_page(
    request: Request,
    q: Optional[str] = None,
    month: Optional[str] = None,
    status_filter: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Render the Landlord Transaction History page across all tenants with filters."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login?role=landlord", status_code=status.HTTP_303_SEE_OTHER)
    if user["role"] != "landlord":
        return RedirectResponse(url="/tenant", status_code=status.HTTP_303_SEE_OTHER)

    cleaned_q = (q or "").strip()
    cleaned_month = (month or "").strip()
    if cleaned_month:
        cleaned_month = validate_month_str(cleaned_month)

    raw_status = (status_filter or "").strip()
    normalized_status = "Approved/Paid" if raw_status == "Paid" else raw_status
    if normalized_status and normalized_status not in ALLOWED_TRANSACTION_STATUSES:
        normalized_status = ""

    query = (
        db.query(Transaction)
        .join(Tenant, Transaction.tenant_id == Tenant.id)
        .options(joinedload(Transaction.tenant))
    )
    if cleaned_q:
        like_term = f"%{cleaned_q}%"
        query = query.filter(
            or_(
                Tenant.full_name.ilike(like_term),
                Tenant.room_number.ilike(like_term),
                Transaction.utr_number.ilike(like_term),
                Transaction.transaction_id.ilike(like_term),
            )
        )
    if cleaned_month:
        query = query.filter(Transaction.billing_month == cleaned_month)
    if normalized_status:
        query = query.filter(Transaction.status == normalized_status)

    transactions = query.order_by(desc(Transaction.payment_timestamp), desc(Transaction.id)).all()

    approved_total = round(
        sum(
            t.amount_paid
            for t in transactions
            if t.status == "Approved/Paid" and t.payment_mode != "Advance Wallet"
        ),
        2,
    )
    approved_count = sum(1 for t in transactions if t.status == "Approved/Paid")
    wallet_adjusted_total = round(
        sum(
            t.amount_paid
            for t in transactions
            if t.status == "Approved/Paid" and t.payment_mode == "Advance Wallet"
        ),
        2,
    )
    pending_total = round(
        sum(t.amount_paid for t in transactions if t.status == "Pending Verification"), 2
    )
    pending_count = sum(1 for t in transactions if t.status == "Pending Verification")
    rejected_count = sum(1 for t in transactions if t.status == "Rejected")

    global_pending_verification = (
        db.query(Transaction)
        .filter(Transaction.status == "Pending Verification")
        .count()
    )
    month_options = build_month_options(db, current_month_str())

    return templates.TemplateResponse(
        request,
        "landlord_transactions.html",
        {
            "user": user,
            "transactions": transactions,
            "month_options": month_options,
            "filter_q": cleaned_q,
            "filter_month": cleaned_month,
            "filter_status": raw_status,
            "pending_verification_count": global_pending_verification,
            "txn_summary": {
                "total_count": len(transactions),
                "approved_total_inr": format_inr(approved_total),
                "approved_count": approved_count,
                "wallet_adjusted_total_inr": format_inr(wallet_adjusted_total),
                "pending_total_inr": format_inr(pending_total),
                "pending_count": pending_count,
                "rejected_count": rejected_count,
            },
        },
    )


@app.get("/tenant", response_class=HTMLResponse)
def tenant_portal(
    request: Request,
    month: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Render the Tenant (Renter) Self-Service Portal."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login?role=tenant", status_code=status.HTTP_303_SEE_OTHER)
    if user["role"] != "tenant":
        return RedirectResponse(url="/landlord", status_code=status.HTTP_303_SEE_OTHER)

    tenant = db.query(Tenant).filter(Tenant.id == user["user_id"]).first()
    if tenant is None:
        request.session.clear()
        return RedirectResponse(url="/login?role=tenant", status_code=status.HTTP_303_SEE_OTHER)

    selected_month = validate_month_str(month)
    current_rent = ensure_rent_record(
        db,
        tenant,
        selected_month,
        apply_advance=(selected_month <= current_month_str()),
    )
    db.commit()

    current_elec = (
        db.query(ElectricityBill)
        .filter(
            ElectricityBill.tenant_id == tenant.id,
            ElectricityBill.billing_month == selected_month,
        )
        .first()
    )

    month_options = build_month_options(db, selected_month, tenant_id=tenant.id)
    all_rents = (
        db.query(RentRecord)
        .filter(RentRecord.tenant_id == tenant.id)
        .order_by(desc(RentRecord.billing_month))
        .all()
    )
    all_elecs = {
        b.billing_month: b
        for b in db.query(ElectricityBill)
        .filter(ElectricityBill.tenant_id == tenant.id)
        .all()
    }
    payments = (
        db.query(PaymentRecord)
        .filter(PaymentRecord.tenant_id == tenant.id)
        .order_by(desc(PaymentRecord.created_at))
        .limit(20)
        .all()
    )
    complaints = (
        db.query(Complaint)
        .filter(Complaint.tenant_id == tenant.id)
        .order_by(desc(Complaint.created_at))
        .all()
    )

    total_outstanding_all_months = round(sum(r.pending_amount for r in all_rents), 2)
    pending_months = [r for r in all_rents if r.status == "Pending" and r.pending_amount > 0]
    transactions = (
        db.query(Transaction)
        .filter(Transaction.tenant_id == tenant.id)
        .order_by(desc(Transaction.payment_timestamp), desc(Transaction.id))
        .all()
    )
    landlord = db.query(Landlord).first()
    upi_data = build_upi_payment_data(landlord, tenant, current_rent)

    return templates.TemplateResponse(
        request,
        "tenant_portal.html",
        {
            "user": user,
            "tenant": tenant,
            "selected_month": selected_month,
            "month_options": month_options,
            "current_rent": current_rent,
            "current_elec": current_elec,
            "all_rents": all_rents,
            "all_elecs": all_elecs,
            "payments": payments,
            "transactions": transactions,
            "complaints": complaints,
            "total_outstanding_all_months": total_outstanding_all_months,
            "pending_months": pending_months,
            "upi_data": upi_data,
            "today_iso": date.today().isoformat(),
        },
    )


# ---------- Landlord API Routes ----------


@app.post("/api/tenants", status_code=status.HTTP_201_CREATED)
def create_tenant(
    payload: TenantCreatePayload,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Add a new tenant and initialize their rent ledger for the active billing month."""
    login_id = payload.login_id.strip()
    if db.query(Landlord).filter(Landlord.username == login_id).first():
        raise HTTPException(
            status_code=400, detail="Login ID conflicts with an administrator account"
        )
    if db.query(Tenant).filter(Tenant.login_id == login_id).first():
        raise HTTPException(status_code=400, detail="Login ID is already taken by another tenant")

    tenant = Tenant(
        full_name=payload.full_name.strip(),
        phone=payload.phone.strip(),
        room_number=payload.room_number.strip(),
        monthly_base_rent=round(payload.monthly_base_rent, 2),
        security_deposit=round(payload.security_deposit, 2),
        join_date=payload.join_date,
        login_id=login_id,
        password_hash=hash_password(payload.password),
    )
    db.add(tenant)
    db.flush()

    billing_month = validate_month_str(payload.billing_month)
    ensure_rent_record(db, tenant, billing_month)
    if billing_month != current_month_str():
        ensure_rent_record(db, tenant, current_month_str())

    db.commit()
    db.refresh(tenant)

    return {
        "message": f"Tenant {tenant.full_name} added successfully",
        "tenant": {
            "id": tenant.id,
            "full_name": tenant.full_name,
            "phone": tenant.phone,
            "room_number": tenant.room_number,
            "monthly_base_rent": tenant.monthly_base_rent,
            "security_deposit": tenant.security_deposit,
            "join_date": tenant.join_date.isoformat(),
            "login_id": tenant.login_id,
        },
    }


@app.put("/api/tenants/{tenant_id}")
def update_tenant(
    tenant_id: int,
    payload: TenantUpdatePayload,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Update an existing tenant's details and optionally reset their password."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    login_id = payload.login_id.strip()
    if db.query(Landlord).filter(Landlord.username == login_id).first():
        raise HTTPException(
            status_code=400, detail="Login ID conflicts with an administrator account"
        )
    duplicate = (
        db.query(Tenant)
        .filter(Tenant.login_id == login_id, Tenant.id != tenant_id)
        .first()
    )
    if duplicate:
        raise HTTPException(status_code=400, detail="Login ID is already used by another tenant")

    old_base_rent = tenant.monthly_base_rent
    tenant.full_name = payload.full_name.strip()
    tenant.phone = payload.phone.strip()
    tenant.room_number = payload.room_number.strip()
    tenant.monthly_base_rent = round(payload.monthly_base_rent, 2)
    tenant.security_deposit = round(payload.security_deposit, 2)
    tenant.join_date = payload.join_date
    tenant.login_id = login_id

    if payload.password and payload.password.strip():
        if len(payload.password.strip()) < 4:
            raise HTTPException(
                status_code=400, detail="New password must be at least 4 characters"
            )
        tenant.password_hash = hash_password(payload.password.strip())

    if payload.billing_month or old_base_rent != tenant.monthly_base_rent:
        target_month = validate_month_str(payload.billing_month)
        rent_rec = ensure_rent_record(db, tenant, target_month)
        rent_rec.base_rent = tenant.monthly_base_rent
        rent_rec.recalculate()
        auto_apply_advance_to_record(db, tenant, rent_rec)

    db.commit()
    return {"message": f"Updated tenant {tenant.full_name}"}


@app.delete("/api/tenants/{tenant_id}")
def delete_tenant(
    tenant_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Delete a tenant and clean up associated records and uploaded complaint videos."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    video_files = [c.video_filename for c in tenant.complaints if c.video_filename]
    screenshot_files = [t.screenshot_path for t in tenant.transactions if t.screenshot_path]
    name = tenant.full_name
    db.delete(tenant)
    db.commit()

    for vf in video_files:
        safe_remove_video(vf)
    for sf in screenshot_files:
        safe_remove_upload(UPLOAD_SCREENSHOT_DIR, sf)

    return {"message": f"Deleted tenant {name}"}


@app.post("/api/rent/{tenant_id}/payment")
def update_rent_payment(
    tenant_id: int,
    payload: PaymentUpdatePayload,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Mark a month's rent as Paid or update/add partial payments and recalculate balance."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    billing_month = validate_month_str(payload.billing_month)
    mode = payload.payment_mode.strip() or "UPI"
    if mode not in ALLOWED_PAYMENT_MODES:
        mode = "UPI"
    pay_date = payload.payment_date or date.today()
    utr_clean = validate_utr_number(payload.utr_number, required=False)

    record = ensure_rent_record(db, tenant, billing_month)
    old_paid = record.amount_paid

    if payload.action == "mark_paid":
        delta = round(max(0.0, record.total_due - old_paid), 2)
        record.amount_paid = record.total_due
        if delta > 0:
            db.add(
                PaymentRecord(
                    tenant_id=tenant.id,
                    rent_record_id=record.id,
                    billing_month=billing_month,
                    amount=delta,
                    payment_mode=mode,
                    payment_date=pay_date,
                    note=payload.note or "Marked as Paid (Clear)",
                )
            )
            create_approved_transaction(
                db,
                tenant=tenant,
                record=record,
                amount_paid=delta,
                payment_mode=mode,
                payment_date=pay_date,
                utr_number=utr_clean,
                review_note=payload.note or "Marked as Paid (Clear)",
            )
        record.last_payment_date = pay_date
    elif payload.action == "add_payment":
        if payload.amount is None or payload.amount <= 0:
            raise HTTPException(status_code=400, detail="Payment amount must be greater than ₹0")
        added = round(payload.amount, 2)
        pending_before = record.pending_amount
        if pending_before <= 0:
            applied_to_rent = 0.0
            extra_advance = added
            pay_type = "Advance Rent"
        elif added <= pending_before:
            applied_to_rent = added
            extra_advance = 0.0
            pay_type = "Monthly Rent"
        else:
            applied_to_rent = pending_before
            extra_advance = round(added - pending_before, 2)
            pay_type = "Combined"

        if applied_to_rent > 0:
            record.amount_paid = round(old_paid + applied_to_rent, 2)
            record.last_payment_date = pay_date
            db.add(
                PaymentRecord(
                    tenant_id=tenant.id,
                    rent_record_id=record.id,
                    billing_month=billing_month,
                    amount=applied_to_rent,
                    payment_mode=mode,
                    payment_date=pay_date,
                    note=payload.note or "Partial / installment payment",
                )
            )
        if extra_advance > 0:
            tenant.advance_balance = round((tenant.advance_balance or 0.0) + extra_advance, 2)

        txn_note = payload.note or (
            f"Advance wallet credit: {format_inr(extra_advance)}"
            if extra_advance > 0 and applied_to_rent == 0
            else (
                f"Cleared {format_inr(applied_to_rent)} due + Credited {format_inr(extra_advance)} to Advance Balance"
                if extra_advance > 0
                else "Partial / installment payment"
            )
        )
        create_approved_transaction(
            db,
            tenant=tenant,
            record=record,
            amount_paid=added,
            payment_mode=mode,
            payment_date=pay_date,
            utr_number=utr_clean,
            payment_type=pay_type,
            advance_credited_amount=extra_advance,
            review_note=txn_note,
        )
    elif payload.action == "set_paid":
        if payload.amount is None or payload.amount < 0:
            raise HTTPException(status_code=400, detail="Paid amount cannot be negative")
        new_paid = round(payload.amount, 2)
        delta = round(new_paid - old_paid, 2)
        record.amount_paid = new_paid
        record.last_payment_date = pay_date if new_paid > 0 else None
        if delta != 0:
            db.add(
                PaymentRecord(
                    tenant_id=tenant.id,
                    rent_record_id=record.id,
                    billing_month=billing_month,
                    amount=delta,
                    payment_mode="Adjustment" if delta < 0 else mode,
                    payment_date=pay_date,
                    note=payload.note or "Manual paid amount adjustment",
                )
            )
            if delta > 0:
                create_approved_transaction(
                    db,
                    tenant=tenant,
                    record=record,
                    amount_paid=delta,
                    payment_mode=mode,
                    payment_date=pay_date,
                    utr_number=utr_clean,
                    review_note=payload.note or "Manual paid amount update",
                )

    if payload.note:
        record.notes = payload.note.strip()

    record.recalculate()
    db.commit()
    db.refresh(record)

    elec_bill = (
        db.query(ElectricityBill)
        .filter(
            ElectricityBill.tenant_id == tenant.id,
            ElectricityBill.billing_month == billing_month,
        )
        .first()
    )

    return {
        "message": f"Updated rent status for {tenant.full_name} ({record.status})",
        "record": {
            "tenant_id": tenant.id,
            "billing_month": billing_month,
            "base_rent": record.base_rent,
            "electricity_amount": record.electricity_amount,
            "total_due": record.total_due,
            "amount_paid": record.amount_paid,
            "pending_amount": record.pending_amount,
            "status": record.status,
        },
        "whatsapp_url": build_whatsapp_reminder_url(tenant, record, elec_bill, billing_month),
        "summary": serialize_rent_summary(db, billing_month),
    }


@app.post("/api/electricity")
def calculate_and_save_electricity(
    payload: ElectricityPayload,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Calculate electricity bill from meter readings and add it to tenant's monthly rent due."""
    tenant = db.query(Tenant).filter(Tenant.id == payload.tenant_id).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    billing_month = validate_month_str(payload.billing_month)
    if payload.current_reading < payload.previous_reading:
        raise HTTPException(
            status_code=400,
            detail="Current meter reading cannot be less than previous meter reading",
        )

    units_used = round(payload.current_reading - payload.previous_reading, 2)
    rate = round(payload.rate_per_unit, 2)
    total_amount = round(units_used * rate, 2)

    bill = (
        db.query(ElectricityBill)
        .filter(
            ElectricityBill.tenant_id == tenant.id,
            ElectricityBill.billing_month == billing_month,
        )
        .first()
    )
    if bill is None:
        bill = ElectricityBill(
            tenant_id=tenant.id,
            billing_month=billing_month,
            previous_reading=round(payload.previous_reading, 2),
            current_reading=round(payload.current_reading, 2),
            units_used=units_used,
            rate_per_unit=rate,
            total_amount=total_amount,
        )
        db.add(bill)
    else:
        bill.previous_reading = round(payload.previous_reading, 2)
        bill.current_reading = round(payload.current_reading, 2)
        bill.units_used = units_used
        bill.rate_per_unit = rate
        bill.total_amount = total_amount

    rent_record = ensure_rent_record(db, tenant, billing_month)
    rent_record.electricity_amount = total_amount
    rent_record.recalculate()
    advance_deducted = auto_apply_advance_to_record(db, tenant, rent_record)

    db.commit()
    db.refresh(bill)
    db.refresh(rent_record)
    db.refresh(tenant)

    return {
        "message": (
            f"Electricity bill {format_inr(total_amount)} ({units_used:g} units × "
            f"{format_inr(rate)}/unit) added to {tenant.full_name}'s {format_month_label(billing_month)} due"
            + (f" ({format_inr(advance_deducted)} auto-deducted from Advance Balance)" if advance_deducted > 0 else "")
        ),
        "bill": {
            "id": bill.id,
            "tenant_id": tenant.id,
            "billing_month": billing_month,
            "previous_reading": bill.previous_reading,
            "current_reading": bill.current_reading,
            "units_used": bill.units_used,
            "rate_per_unit": bill.rate_per_unit,
            "total_amount": bill.total_amount,
            "total_amount_inr": format_inr(bill.total_amount),
        },
        "rent": {
            "base_rent": rent_record.base_rent,
            "electricity_amount": rent_record.electricity_amount,
            "total_due": rent_record.total_due,
            "amount_paid": rent_record.amount_paid,
            "pending_amount": rent_record.pending_amount,
            "status": rent_record.status,
            "notes": rent_record.notes,
        },
        "advance_deducted": advance_deducted,
        "advance_balance": tenant.advance_balance,
        "whatsapp_url": build_whatsapp_reminder_url(tenant, rent_record, bill, billing_month),
        "summary": serialize_rent_summary(db, billing_month),
    }


@app.delete("/api/electricity/{bill_id}")
def delete_electricity_bill(
    bill_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Remove an electricity bill entry and recalculate that month's rent due."""
    bill = db.query(ElectricityBill).filter(ElectricityBill.id == bill_id).first()
    if bill is None:
        raise HTTPException(status_code=404, detail="Electricity bill not found")

    tenant_id = bill.tenant_id
    billing_month = bill.billing_month
    db.delete(bill)

    rent_rec = (
        db.query(RentRecord)
        .filter(RentRecord.tenant_id == tenant_id, RentRecord.billing_month == billing_month)
        .first()
    )
    if rent_rec is not None:
        rent_rec.electricity_amount = 0.0
        rent_rec.recalculate()

    db.commit()
    return {"message": "Electricity bill removed and monthly rent recalculated"}


@app.get("/api/tenants/{tenant_id}/history")
def get_tenant_history(
    tenant_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Fetch complete monthly rent, electricity, and payment history for a tenant."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    elecs = {
        b.billing_month: b
        for b in db.query(ElectricityBill).filter(ElectricityBill.tenant_id == tenant_id).all()
    }
    rents = (
        db.query(RentRecord)
        .filter(RentRecord.tenant_id == tenant_id)
        .order_by(desc(RentRecord.billing_month))
        .all()
    )
    payments = (
        db.query(PaymentRecord)
        .filter(PaymentRecord.tenant_id == tenant_id)
        .order_by(desc(PaymentRecord.created_at))
        .limit(30)
        .all()
    )

    return {
        "tenant": {
            "id": tenant.id,
            "full_name": tenant.full_name,
            "room_number": tenant.room_number,
            "phone": tenant.phone,
            "security_deposit_inr": format_inr(tenant.security_deposit),
            "join_date": tenant.join_date.strftime("%d %b %Y"),
        },
        "months": [
            {
                "billing_month": r.billing_month,
                "month_label": format_month_label(r.billing_month),
                "base_rent_inr": format_inr(r.base_rent),
                "electricity_inr": format_inr(r.electricity_amount),
                "units_used": elecs[r.billing_month].units_used if r.billing_month in elecs else None,
                "total_due_inr": format_inr(r.total_due),
                "amount_paid_inr": format_inr(r.amount_paid),
                "pending_inr": format_inr(r.pending_amount),
                "status": r.status,
            }
            for r in rents
        ],
        "payments": [
            {
                "billing_month": format_month_label(p.billing_month),
                "amount_inr": format_inr(p.amount),
                "payment_mode": p.payment_mode,
                "payment_date": p.payment_date.strftime("%d %b %Y"),
                "note": p.note or "",
            }
            for p in payments
        ],
    }


@app.patch("/api/complaints/{complaint_id}/status")
def update_complaint_status(
    complaint_id: int,
    payload: ComplaintStatusPayload,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Toggle/update complaint status (Open -> In Progress -> Resolved) and optional landlord note."""
    complaint = db.query(Complaint).filter(Complaint.id == complaint_id).first()
    if complaint is None:
        raise HTTPException(status_code=404, detail="Complaint not found")

    if payload.status not in ALLOWED_COMPLAINT_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Status must be one of: Open, In Progress, Resolved",
        )

    complaint.status = payload.status
    if payload.landlord_note is not None:
        complaint.landlord_note = payload.landlord_note.strip() or None

    db.commit()
    db.refresh(complaint)
    return {
        "message": f"Complaint status updated to {complaint.status}",
        "complaint": {
            "id": complaint.id,
            "status": complaint.status,
            "landlord_note": complaint.landlord_note or "",
        },
    }


@app.delete("/api/complaints/{complaint_id}")
def delete_complaint(
    complaint_id: int,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Delete a complaint record and its uploaded video if present."""
    complaint = db.query(Complaint).filter(Complaint.id == complaint_id).first()
    if complaint is None:
        raise HTTPException(status_code=404, detail="Complaint not found")

    video_fn = complaint.video_filename
    db.delete(complaint)
    db.commit()
    safe_remove_video(video_fn)
    return {"message": "Complaint removed"}


async def _save_validated_upload(
    upload: UploadFile,
    dest_dir: Path,
    allowed_exts: set[str],
    mime_by_ext: dict[str, str],
    max_bytes: int,
    allowed_mime_prefix: str,
    kind_label: str,
) -> tuple[str, str, str, int]:
    """Stream an uploaded file safely to `dest_dir` with extension, MIME, and size validation."""
    original_name = Path(upload.filename or "").name
    ext = Path(original_name).suffix.lower()
    if ext not in allowed_exts:
        allowed_str = ", ".join(sorted(allowed_exts))
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported {kind_label} format. Please upload {allowed_str} files only.",
        )

    content_type = (upload.content_type or "application/octet-stream").lower().split(";")[0].strip()
    if content_type != "application/octet-stream" and not content_type.startswith(allowed_mime_prefix):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid MIME type for {kind_label} upload.",
        )

    stored_filename = f"{uuid.uuid4().hex}{ext}"
    dest_path = dest_dir / stored_filename
    stored_mime = mime_by_ext.get(ext, content_type)
    size_acc = 0

    try:
        with open(dest_path, "wb") as out_fh:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size_acc += len(chunk)
                if size_acc > max_bytes:
                    max_mb = max_bytes // (1024 * 1024)
                    raise HTTPException(
                        status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
                        detail=f"{kind_label.capitalize()} file exceeds the {max_mb} MB size limit.",
                    )
                out_fh.write(chunk)
        if size_acc == 0:
            raise HTTPException(status_code=400, detail=f"Uploaded {kind_label} file is empty.")
        return stored_filename, original_name, stored_mime, size_acc
    except HTTPException:
        safe_remove_upload(dest_dir, stored_filename)
        raise
    except Exception as exc:
        safe_remove_upload(dest_dir, stored_filename)
        raise HTTPException(status_code=500, detail=f"Failed to store {kind_label} upload") from exc
    finally:
        await upload.close()


@app.patch("/api/transactions/{txn_id}/status")
def update_transaction_status(
    txn_id: int,
    payload: TransactionStatusPayload,
    db: Session = Depends(get_db),
    _user: dict = Depends(require_landlord),
):
    """Approve or Reject a tenant-submitted transaction and synchronize RentRecord balance."""
    txn = (
        db.query(Transaction)
        .options(joinedload(Transaction.tenant))
        .filter(Transaction.id == txn_id)
        .first()
    )
    if txn is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    if payload.status not in {"Approved/Paid", "Rejected"}:
        raise HTTPException(
            status_code=400,
            detail="Status must be 'Approved/Paid' or 'Rejected'",
        )

    old_status = txn.status
    new_status = payload.status
    if old_status == new_status:
        raise HTTPException(status_code=400, detail=f"Transaction is already {new_status}")

    record = ensure_rent_record(db, txn.tenant, txn.billing_month)
    txn.rent_record_id = record.id

    if new_status == "Approved/Paid":
        pending_before = record.pending_amount
        paid_amt = round(txn.amount_paid, 2)
        if pending_before <= 0.0:
            applied_to_rent = 0.0
            extra_advance = paid_amt
            txn.payment_type = "Advance Rent"
        elif paid_amt <= pending_before:
            applied_to_rent = paid_amt
            extra_advance = 0.0
            txn.payment_type = "Monthly Rent"
        else:
            applied_to_rent = pending_before
            extra_advance = round(paid_amt - pending_before, 2)
            txn.payment_type = "Combined"

        if applied_to_rent > 0:
            record.amount_paid = round(record.amount_paid + applied_to_rent, 2)
            record.last_payment_date = txn.payment_date
            record.recalculate()
            db.add(
                PaymentRecord(
                    tenant_id=txn.tenant_id,
                    rent_record_id=record.id,
                    billing_month=txn.billing_month,
                    amount=applied_to_rent,
                    payment_mode=txn.payment_mode,
                    payment_date=txn.payment_date,
                    note=f"Approved UTR {txn.utr_number or txn.transaction_id}",
                )
            )
        if extra_advance > 0:
            txn.tenant.advance_balance = round((txn.tenant.advance_balance or 0.0) + extra_advance, 2)
        txn.advance_credited_amount = extra_advance
    elif new_status == "Rejected" and old_status == "Approved/Paid":
        applied_reversal = round(max(0.0, txn.amount_paid - (txn.advance_credited_amount or 0.0)), 2)
        if applied_reversal > 0:
            record.amount_paid = round(max(0.0, record.amount_paid - applied_reversal), 2)
            record.recalculate()
            db.add(
                PaymentRecord(
                    tenant_id=txn.tenant_id,
                    rent_record_id=record.id,
                    billing_month=txn.billing_month,
                    amount=-applied_reversal,
                    payment_mode="Adjustment",
                    payment_date=date.today(),
                    note=f"Reversal for rejected {txn.transaction_id}",
                )
            )
        if txn.advance_credited_amount:
            txn.tenant.advance_balance = round(
                max(0.0, (txn.tenant.advance_balance or 0.0) - txn.advance_credited_amount), 2
            )
            txn.advance_credited_amount = 0.0

    txn.status = new_status
    txn.reviewed_at = datetime.now(timezone.utc)
    if payload.review_note is not None:
        txn.review_note = payload.review_note.strip() or None
    elif new_status == "Approved/Paid" and txn.advance_credited_amount > 0:
        if txn.payment_type == "Advance Rent":
            txn.review_note = f"Credited {format_inr(txn.advance_credited_amount)} to Advance Balance"
        else:
            applied_amt = round(txn.amount_paid - txn.advance_credited_amount, 2)
            txn.review_note = (
                f"Cleared {format_inr(applied_amt)} due + Credited "
                f"{format_inr(txn.advance_credited_amount)} to Advance Balance"
            )

    db.commit()
    db.refresh(txn)
    return {
        "message": f"Transaction {txn.transaction_id} marked as {txn.status}",
        "transaction": {
            "id": txn.id,
            "transaction_id": txn.transaction_id,
            "status": txn.status,
            "payment_type": txn.payment_type,
            "advance_credited_amount": txn.advance_credited_amount,
            "review_note": txn.review_note or "",
        },
        "rent_status": record.status,
        "pending_amount": record.pending_amount,
        "advance_balance": txn.tenant.advance_balance,
    }


# ---------- Tenant API Routes ----------


@app.post("/api/tenant/payments", status_code=status.HTTP_201_CREATED)
async def submit_tenant_payment(
    billing_month: str = Form(...),
    amount_paid: float = Form(...),
    utr_number: str = Form(...),
    payment_mode: str = Form("UPI"),
    payment_date: Optional[date] = Form(None),
    screenshot: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    user: dict = Depends(require_tenant),
):
    """Allow an authenticated tenant to submit payment proof (12-digit UTR + optional screenshot)."""
    tenant = db.query(Tenant).filter(Tenant.id == user["user_id"]).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant account not found")

    cleaned_month = validate_month_str(billing_month)
    if amount_paid <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be greater than ₹0")

    utr_clean = validate_utr_number(utr_number, required=True)
    duplicate_utr = (
        db.query(Transaction)
        .filter(
            Transaction.utr_number == utr_clean,
            Transaction.status.in_(["Pending Verification", "Approved/Paid"]),
        )
        .first()
    )
    if duplicate_utr is not None:
        raise HTTPException(
            status_code=400,
            detail=f"UTR {utr_clean} has already been submitted ({duplicate_utr.transaction_id}).",
        )

    mode = payment_mode.strip() or "UPI"
    if mode not in {"UPI", "Bank Transfer", "Cash"}:
        mode = "UPI"
    pay_date = payment_date or date.today()

    stored_screenshot_path: Optional[str] = None
    if screenshot is not None and screenshot.filename:
        stored_name, _, _, _ = await _save_validated_upload(
            screenshot,
            UPLOAD_SCREENSHOT_DIR,
            ALLOWED_SCREENSHOT_EXTENSIONS,
            SCREENSHOT_MIME_BY_EXT,
            MAX_SCREENSHOT_SIZE_BYTES,
            "image/",
            "screenshot",
        )
        stored_screenshot_path = f"uploads/screenshots/{stored_name}"

    rent_record = ensure_rent_record(db, tenant, cleaned_month)
    amt_rounded = round(amount_paid, 2)
    if rent_record.pending_amount <= 0:
        pay_type = "Advance Rent"
    elif amt_rounded <= rent_record.pending_amount:
        pay_type = "Monthly Rent"
    else:
        pay_type = "Combined"

    now_utc = datetime.now(timezone.utc)
    txn = Transaction(
        transaction_id=generate_transaction_id(),
        tenant_id=tenant.id,
        rent_record_id=rent_record.id,
        billing_month=cleaned_month,
        base_rent_amount=rent_record.base_rent,
        electricity_bill_amount=rent_record.electricity_amount,
        amount_paid=amt_rounded,
        utr_number=utr_clean,
        screenshot_path=stored_screenshot_path,
        payment_mode=mode,
        payment_type=pay_type,
        advance_credited_amount=0.0,
        payment_date=pay_date,
        payment_timestamp=now_utc,
        status="Pending Verification",
    )
    db.add(txn)
    db.commit()
    db.refresh(txn)

    return {
        "message": f"Payment proof submitted ({txn.transaction_id}) — Pending Landlord verification.",
        "transaction": {
            "id": txn.id,
            "transaction_id": txn.transaction_id,
            "utr_number": txn.utr_number,
            "payment_type": txn.payment_type,
            "status": txn.status,
            "screenshot_url": f"/{txn.screenshot_path}" if txn.screenshot_path else None,
        },
    }


@app.get("/api/tenant/upi-qr.svg")
def dynamic_tenant_upi_qr(
    amount: Optional[float] = None,
    db: Session = Depends(get_db),
    user: dict = Depends(require_tenant),
):
    """Return a dynamic SVG QR code for the logged-in tenant's selected/custom UPI payment amount."""
    tenant = db.query(Tenant).filter(Tenant.id == user["user_id"]).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    landlord = db.query(Landlord).first()
    upi_id = (landlord.upi_id or "").strip() if landlord else ""
    if not upi_id:
        raise HTTPException(status_code=404, detail="Landlord UPI ID not configured")

    account_name = (landlord.upi_account_name or landlord.full_name or "Landlord").strip()
    if amount is None or amount <= 0:
        curr_rec = ensure_rent_record(db, tenant, current_month_str())
        db.commit()
        pay_amt = curr_rec.pending_amount if curr_rec.pending_amount > 0 else tenant.monthly_base_rent
    else:
        pay_amt = round(amount, 2)

    _, _, _, _, query_params = build_sanitized_upi_query(
        upi_id, account_name, pay_amt, tenant.room_number
    )
    svg = render_qr_svg(f"upi://pay?{query_params}")
    if not svg:
        raise HTTPException(status_code=503, detail="QR generator unavailable")
    return Response(content=svg, media_type="image/svg+xml")


@app.post("/api/tenant/complaints", status_code=status.HTTP_201_CREATED)
async def submit_tenant_complaint(
    title: str = Form(...),
    description: str = Form(...),
    urgency: str = Form("Medium"),
    video: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    user: dict = Depends(require_tenant),
):
    """Allow an authenticated tenant to submit a maintenance complaint with optional video (.mp4/.mov/.webm)."""
    tenant = db.query(Tenant).filter(Tenant.id == user["user_id"]).first()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant account not found")

    cleaned_title = title.strip()
    cleaned_desc = description.strip()
    if len(cleaned_title) < 3:
        raise HTTPException(status_code=400, detail="Complaint title must be at least 3 characters")
    if len(cleaned_desc) < 5:
        raise HTTPException(status_code=400, detail="Please provide a clear description (min 5 chars)")
    if urgency not in ALLOWED_URGENCIES:
        raise HTTPException(
            status_code=400, detail="Urgency must be Low, Medium, High, or Urgent"
        )

    stored_filename: Optional[str] = None
    original_name: Optional[str] = None
    stored_mime: Optional[str] = None
    total_size: Optional[int] = None

    if video is not None and video.filename:
        stored_filename, original_name, stored_mime, total_size = await _save_validated_upload(
            video,
            UPLOAD_VIDEO_DIR,
            ALLOWED_VIDEO_EXTENSIONS,
            VIDEO_MIME_BY_EXT,
            MAX_VIDEO_SIZE_BYTES,
            "video/",
            "video",
        )

    complaint = Complaint(
        tenant_id=tenant.id,
        title=cleaned_title,
        description=cleaned_desc,
        urgency=urgency,
        status="Open",
        video_filename=stored_filename,
        video_original_name=original_name,
        video_mime_type=stored_mime,
        video_size_bytes=total_size,
    )
    db.add(complaint)
    db.commit()
    db.refresh(complaint)

    return {
        "message": "Complaint submitted successfully",
        "complaint": {
            "id": complaint.id,
            "title": complaint.title,
            "urgency": complaint.urgency,
            "status": complaint.status,
            "video_url": f"/uploads/videos/{complaint.video_filename}" if complaint.video_filename else None,
        },
    }


# ---------- Protected Video Streaming Route (with Range Support) ----------


@app.get("/uploads/videos/{filename}")
def stream_complaint_video(
    filename: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Stream uploaded complaint video with HTTP Range support to Landlord or owning Tenant."""
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to view video")

    clean_name = Path(filename).name
    if clean_name != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    file_path = (UPLOAD_VIDEO_DIR / clean_name).resolve()
    if file_path.parent != UPLOAD_VIDEO_DIR.resolve() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Video not found")

    if user["role"] == "tenant":
        owns_video = (
            db.query(Complaint)
            .filter(
                Complaint.tenant_id == user["user_id"],
                Complaint.video_filename == clean_name,
            )
            .first()
        )
        if not owns_video:
            raise HTTPException(status_code=403, detail="Access denied")
    elif user["role"] != "landlord":
        raise HTTPException(status_code=403, detail="Access denied")

    ext = file_path.suffix.lower()
    media_type = VIDEO_MIME_BY_EXT.get(ext, "application/octet-stream")
    file_size = file_path.stat().st_size
    range_header = request.headers.get("range")

    def iter_file(start: int, end: int):
        chunk_size = 256 * 1024
        with open(file_path, "rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                data = fh.read(min(chunk_size, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    if range_header:
        match = re.match(r"bytes=(\d+)-(\d*)", range_header.strip())
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else file_size - 1
            end = min(end, file_size - 1)
            if start >= file_size or start > end:
                return JSONResponse(
                    status_code=416,
                    content={"detail": "Requested range not satisfiable"},
                    headers={"Content-Range": f"bytes */{file_size}"},
                )
            headers = {
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(end - start + 1),
                "Content-Disposition": f'inline; filename="{clean_name}"',
                "X-Content-Type-Options": "nosniff",
            }
            return StreamingResponse(
                iter_file(start, end),
                status_code=206,
                media_type=media_type,
                headers=headers,
            )

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(file_size),
        "Content-Disposition": f'inline; filename="{clean_name}"',
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(
        iter_file(0, file_size - 1),
        status_code=200,
        media_type=media_type,
        headers=headers,
    )


# ---------- Protected Payment Screenshot & Printable Receipt Routes ----------


@app.get("/uploads/screenshots/{filename}")
def view_payment_screenshot(
    filename: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Serve uploaded payment screenshot safely to Landlord or owning Tenant."""
    user = get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to view screenshot")

    clean_name = Path(filename).name
    if clean_name != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    file_path = (UPLOAD_SCREENSHOT_DIR / clean_name).resolve()
    if file_path.parent != UPLOAD_SCREENSHOT_DIR.resolve() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Screenshot not found")

    if user["role"] == "tenant":
        owns_img = (
            db.query(Transaction)
            .filter(
                Transaction.tenant_id == user["user_id"],
                Transaction.screenshot_path == f"uploads/screenshots/{clean_name}",
            )
            .first()
        )
        if not owns_img:
            raise HTTPException(status_code=403, detail="Access denied")
    elif user["role"] != "landlord":
        raise HTTPException(status_code=403, detail="Access denied")

    media_type = SCREENSHOT_MIME_BY_EXT.get(file_path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path=file_path,
        media_type=media_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.post("/api/landlord/upi-settings")
async def update_landlord_upi_settings(
    upi_id: str = Form(...),
    upi_account_name: str = Form(...),
    remove_qr: str = Form("false"),
    qr_image: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    user: dict = Depends(require_landlord),
):
    """Save Landlord UPI ID, account holder name, and optional static QR code image."""
    landlord = db.query(Landlord).filter(Landlord.id == user["user_id"]).first()
    if landlord is None:
        raise HTTPException(status_code=404, detail="Landlord account not found")

    cleaned_upi = upi_id.strip()
    cleaned_name = upi_account_name.strip()
    if not UPI_ID_PATTERN.match(cleaned_upi):
        raise HTTPException(
            status_code=400,
            detail="Please enter a valid UPI ID (e.g. name@okicici or 9876543210@ybl).",
        )
    if len(cleaned_name) < 2:
        raise HTTPException(status_code=400, detail="Account holder name is required.")

    old_qr_path = landlord.upi_qr_path
    if remove_qr.lower() == "true":
        landlord.upi_qr_path = None
        safe_remove_upload(UPLOAD_QR_DIR, old_qr_path)
        old_qr_path = None

    if qr_image is not None and qr_image.filename:
        stored_name, _, _, _ = await _save_validated_upload(
            qr_image,
            UPLOAD_QR_DIR,
            ALLOWED_SCREENSHOT_EXTENSIONS,
            SCREENSHOT_MIME_BY_EXT,
            MAX_QR_SIZE_BYTES,
            "image/",
            "QR code",
        )
        landlord.upi_qr_path = f"uploads/qr/{stored_name}"
        if old_qr_path:
            safe_remove_upload(UPLOAD_QR_DIR, old_qr_path)

    landlord.upi_id = cleaned_upi
    landlord.upi_account_name = cleaned_name
    db.commit()
    db.refresh(landlord)

    return {
        "message": "UPI & QR payment settings saved successfully",
        "upi_id": landlord.upi_id,
        "upi_account_name": landlord.upi_account_name,
        "qr_url": f"/{landlord.upi_qr_path}" if landlord.upi_qr_path else None,
    }


@app.get("/uploads/qr/{filename}")
def view_landlord_qr_image(
    filename: str,
    request: Request,
    download: int = 0,
):
    """Serve Landlord's uploaded static UPI QR code image verbatim at full quality to authenticated users."""
    user = get_session_user(request)
    if not user or user["role"] not in {"landlord", "tenant"}:
        raise HTTPException(status_code=401, detail="Authentication required to view QR code")

    clean_name = Path(filename).name
    if clean_name != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    file_path = (UPLOAD_QR_DIR / clean_name).resolve()
    if file_path.parent != UPLOAD_QR_DIR.resolve() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="QR image not found")

    media_type = SCREENSHOT_MIME_BY_EXT.get(file_path.suffix.lower(), "application/octet-stream")
    headers = {"X-Content-Type-Options": "nosniff"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="Landlord-UPI-QR{file_path.suffix.lower()}"'
    return FileResponse(
        path=file_path,
        media_type=media_type,
        headers=headers,
    )


@app.get("/receipts/{transaction_id}", response_class=HTMLResponse)
def view_payment_receipt(
    transaction_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Render a clean printable/downloadable payment receipt for an Approved/Paid transaction."""
    user = get_session_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)

    txn = (
        db.query(Transaction)
        .options(joinedload(Transaction.tenant))
        .filter(Transaction.transaction_id == transaction_id)
        .first()
    )
    if txn is None and transaction_id.isdigit():
        txn = (
            db.query(Transaction)
            .options(joinedload(Transaction.tenant))
            .filter(Transaction.id == int(transaction_id))
            .first()
        )
    if txn is None:
        raise HTTPException(status_code=404, detail="Receipt transaction not found")

    if user["role"] == "tenant" and txn.tenant_id != user["user_id"]:
        raise HTTPException(status_code=403, detail="Access denied to another tenant's receipt")
    if user["role"] not in {"landlord", "tenant"}:
        raise HTTPException(status_code=403, detail="Access denied")

    if txn.status != "Approved/Paid":
        raise HTTPException(
            status_code=400,
            detail="Payment receipt is only available for Approved/Paid transactions.",
        )

    elec_bill = (
        db.query(ElectricityBill)
        .filter(
            ElectricityBill.tenant_id == txn.tenant_id,
            ElectricityBill.billing_month == txn.billing_month,
        )
        .first()
    )
    landlord = db.query(Landlord).first()
    back_url = "/landlord/transactions" if user["role"] == "landlord" else "/tenant#payment-history-section"

    return templates.TemplateResponse(
        request,
        "receipt.html",
        {
            "user": user,
            "txn": txn,
            "tenant": txn.tenant,
            "elec_bill": elec_bill,
            "landlord_name": landlord.full_name if landlord else "Landlord",
            "back_url": back_url,
            "total_billed": round(txn.base_rent_amount + txn.electricity_bill_amount, 2),
        },
    )
