"""FastAPI entrypoint and routes for the Rent Management Dashboard."""

import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import desc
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
from database import Base, SessionLocal, engine, get_db
from models import AppMeta, Complaint, ElectricityBill, Landlord, PaymentRecord, RentRecord, Tenant

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ["RENT_DATA_DIR"]) if os.environ.get("RENT_DATA_DIR") else BASE_DIR
UPLOAD_VIDEO_DIR = DATA_DIR / "uploads" / "videos"

for _dir in (TEMPLATES_DIR, STATIC_DIR, UPLOAD_VIDEO_DIR):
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
ALLOWED_URGENCIES = {"Low", "Medium", "High", "Urgent"}
ALLOWED_COMPLAINT_STATUSES = {"Open", "In Progress", "Resolved"}
ALLOWED_PAYMENT_MODES = {"UPI", "Cash", "Bank Transfer", "Adjustment"}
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


def ensure_rent_record(db: Session, tenant: Tenant, billing_month: str) -> RentRecord:
    """Fetch or create a RentRecord for (tenant, billing_month) synchronized with any ElectricityBill."""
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
    return record


def ensure_month_ledgers(db: Session, billing_month: str) -> list[Tenant]:
    """Ensure all active tenants have a RentRecord for `billing_month` if applicable."""
    tenants = db.query(Tenant).order_by(Tenant.room_number.asc(), Tenant.full_name.asc()).all()
    curr_m = current_month_str()
    created_any = False
    for tenant in tenants:
        existing = (
            db.query(RentRecord)
            .filter(RentRecord.tenant_id == tenant.id, RentRecord.billing_month == billing_month)
            .first()
        )
        if existing is None:
            join_month = tenant.join_date.strftime("%Y-%m")
            if billing_month >= join_month or billing_month == curr_m:
                ensure_rent_record(db, tenant, billing_month)
                created_any = True
    if created_any:
        db.commit()
    return tenants


def safe_remove_video(filename: Optional[str]) -> None:
    """Delete an uploaded video file inside UPLOAD_VIDEO_DIR safely."""
    if not filename:
        return
    clean_name = Path(filename).name
    target = (UPLOAD_VIDEO_DIR / clean_name).resolve()
    try:
        if target.parent == UPLOAD_VIDEO_DIR.resolve() and target.is_file():
            target.unlink()
    except OSError:
        pass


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
    db.add(
        PaymentRecord(
            tenant_id=t1.id,
            rent_record_id=rent1.id,
            billing_month=curr_month,
            amount=15250.0,
            payment_mode="UPI",
            payment_date=today,
            note="Monthly rent + electricity clear",
        )
    )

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
    db.add(
        PaymentRecord(
            tenant_id=t2.id,
            rent_record_id=rent2.id,
            billing_month=curr_month,
            amount=7000.0,
            payment_mode="UPI",
            payment_date=today,
            note="Advance partial transfer",
        )
    )

    # Room 204: Pending full rent
    rent3 = RentRecord(
        tenant_id=t3.id,
        billing_month=curr_month,
        base_rent=t3.monthly_base_rent,
        electricity_amount=0.0,
        amount_paid=0.0,
    )
    rent3.recalculate()
    db.add(rent3)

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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize SQLite tables and one-time sample data on startup."""
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        seed_initial_data(db)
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
    note: Optional[str] = Field(None, max_length=255)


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

    return templates.TemplateResponse(
        request,
        "landlord_dashboard.html",
        {
            "user": user,
            "selected_month": selected_month,
            "month_options": month_options,
            "summary": summary,
            "tenant_rows": tenant_rows,
            "tenants": tenants,
            "recent_bills": recent_bills,
            "complaints": complaints,
            "today_iso": date.today().isoformat(),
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
    current_rent = ensure_rent_record(db, tenant, selected_month)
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
            "complaints": complaints,
            "total_outstanding_all_months": total_outstanding_all_months,
            "pending_months": pending_months,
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
    name = tenant.full_name
    db.delete(tenant)
    db.commit()

    for vf in video_files:
        safe_remove_video(vf)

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
        record.last_payment_date = pay_date
    elif payload.action == "add_payment":
        if payload.amount is None or payload.amount <= 0:
            raise HTTPException(status_code=400, detail="Payment amount must be greater than ₹0")
        added = round(payload.amount, 2)
        record.amount_paid = round(old_paid + added, 2)
        record.last_payment_date = pay_date
        db.add(
            PaymentRecord(
                tenant_id=tenant.id,
                rent_record_id=record.id,
                billing_month=billing_month,
                amount=added,
                payment_mode=mode,
                payment_date=pay_date,
                note=payload.note or "Partial / installment payment",
            )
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

    db.commit()
    db.refresh(bill)
    db.refresh(rent_record)

    return {
        "message": (
            f"Electricity bill {format_inr(total_amount)} ({units_used:g} units × "
            f"{format_inr(rate)}/unit) added to {tenant.full_name}'s {format_month_label(billing_month)} due"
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
        },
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


# ---------- Tenant API Routes ----------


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
        original_name = Path(video.filename).name
        ext = Path(original_name).suffix.lower()
        if ext not in ALLOWED_VIDEO_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail="Unsupported video format. Please upload .mp4, .mov, or .webm files only.",
            )

        content_type = (video.content_type or "application/octet-stream").lower().split(";")[0].strip()
        if content_type not in ALLOWED_UPLOAD_CONTENT_TYPES and not content_type.startswith("video/"):
            raise HTTPException(
                status_code=400,
                detail="Invalid file MIME type. Only video uploads (.mp4, .mov, .webm) are permitted.",
            )

        stored_filename = f"{uuid.uuid4().hex}{ext}"
        dest_path = UPLOAD_VIDEO_DIR / stored_filename
        stored_mime = VIDEO_MIME_BY_EXT.get(ext, "video/mp4")

        size_acc = 0
        try:
            with open(dest_path, "wb") as out_fh:
                while True:
                    chunk = await video.read(1024 * 1024)  # 1 MB chunks
                    if not chunk:
                        break
                    size_acc += len(chunk)
                    if size_acc > MAX_VIDEO_SIZE_BYTES:
                        raise HTTPException(
                            status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
                            detail="Video file exceeds the 50 MB size limit.",
                        )
                    out_fh.write(chunk)
            if size_acc == 0:
                raise HTTPException(status_code=400, detail="Uploaded video file is empty.")
            total_size = size_acc
        except HTTPException:
            safe_remove_video(stored_filename)
            raise
        except Exception as exc:
            safe_remove_video(stored_filename)
            raise HTTPException(status_code=500, detail="Failed to store video upload") from exc
        finally:
            await video.close()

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
