"""End-to-end integration tests for RentFlow India Rent Management Dashboard."""

from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth
import database
import main
from database import Base


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Create an isolated SQLite DB and upload folder for each test run."""
    test_db_path = tmp_path / "test_rent.db"
    test_upload_dir = tmp_path / "uploads" / "videos"
    test_upload_dir.mkdir(parents=True, exist_ok=True)
    test_ss_dir = tmp_path / "uploads" / "screenshots"
    test_ss_dir.mkdir(parents=True, exist_ok=True)
    test_qr_dir = tmp_path / "uploads" / "qr"
    test_qr_dir.mkdir(parents=True, exist_ok=True)

    test_engine = create_engine(
        f"sqlite:///{test_db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(test_engine, "connect")
    def _fk(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setattr(database, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(main, "engine", test_engine)
    monkeypatch.setattr(main, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(main, "UPLOAD_VIDEO_DIR", test_upload_dir)
    monkeypatch.setattr(main, "UPLOAD_SCREENSHOT_DIR", test_ss_dir)
    monkeypatch.setattr(main, "UPLOAD_QR_DIR", test_qr_dir)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    main.app.dependency_overrides[database.get_db] = override_get_db
    main.app.dependency_overrides[main.get_db] = override_get_db

    Base.metadata.create_all(bind=test_engine)
    db = TestingSessionLocal()
    try:
        main.seed_initial_data(db)
    finally:
        db.close()

    with TestClient(main.app) as c:
        yield c

    main.app.dependency_overrides.clear()
    test_engine.dispose()


def login_landlord(client: TestClient) -> None:
    res = client.post(
        "/login",
        data={"role": "landlord", "login_id": "admin", "password": "admin123"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/landlord"


def login_tenant(client: TestClient, login_id: str, password: str) -> None:
    res = client.post(
        "/login",
        data={"role": "tenant", "login_id": login_id, "password": password},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert res.headers["location"] == "/tenant"


def test_inr_formatting():
    assert auth.format_inr(0) == "₹0"
    assert auth.format_inr(950) == "₹950"
    assert auth.format_inr(12500) == "₹12,500"
    assert auth.format_inr(125000) == "₹1,25,000"
    assert auth.format_inr(1234567.5) == "₹12,34,567.50"


def test_auth_access_controls(client: TestClient):
    # Health endpoint returns 200 OK
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}

    # Unauthenticated redirects
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/landlord", follow_redirects=False).headers["location"] == "/login?role=landlord"
    assert client.get("/tenant", follow_redirects=False).headers["location"] == "/login?role=tenant"
    assert client.post("/api/tenants", json={}).status_code == 401

    # Invalid login
    bad = client.post(
        "/login",
        data={"role": "landlord", "login_id": "admin", "password": "wrong"},
    )
    assert bad.status_code == 401
    assert "Invalid Landlord Login ID or Password" in bad.text

    # Tenant cannot hit landlord endpoints
    login_tenant(client, "flat101", "tenant123")
    assert client.get("/landlord", follow_redirects=False).headers["location"] == "/tenant"
    assert client.post("/api/electricity", json={}).status_code == 401


def test_tenant_crud_rent_and_electricity_flow(client: TestClient):
    login_landlord(client)
    month = main.current_month_str()

    # Dashboard renders seeded Indian Rupee figures
    dash = client.get(f"/landlord?month={month}")
    assert dash.status_code == 200
    assert "Aarav Sharma" in dash.text
    assert "₹14,000" in dash.text
    assert "Paid (Clear)" in dash.text
    assert "Pending (Baki)" in dash.text

    # 1. Create a new tenant
    create_res = client.post(
        "/api/tenants",
        json={
            "full_name": "Meera Kulkarni",
            "phone": "+91 97654 12345",
            "room_number": "Flat 301",
            "monthly_base_rent": 18000,
            "security_deposit": 36000,
            "join_date": "2026-11-01",
            "login_id": "flat301",
            "password": "secret123",
            "billing_month": month,
        },
    )
    assert create_res.status_code == 201
    tenant_id = create_res.json()["tenant"]["id"]

    # 2. Calculate Electricity Bill (Default ₹10/unit or custom ₹12/unit)
    bad_elec = client.post(
        "/api/electricity",
        json={
            "tenant_id": tenant_id,
            "billing_month": month,
            "previous_reading": 500,
            "current_reading": 450,
            "rate_per_unit": 10,
        },
    )
    assert bad_elec.status_code == 400

    elec_res = client.post(
        "/api/electricity",
        json={
            "tenant_id": tenant_id,
            "billing_month": month,
            "previous_reading": 500,
            "current_reading": 620,
            "rate_per_unit": 10,
        },
    )
    assert elec_res.status_code == 200
    elec_data = elec_res.json()
    assert elec_data["bill"]["units_used"] == 120.0
    assert elec_data["bill"]["total_amount"] == 1200.0
    assert elec_data["rent"]["total_due"] == 19200.0
    assert elec_data["rent"]["pending_amount"] == 19200.0
    assert elec_data["rent"]["status"] == "Pending"

    # 3. Record Partial Payment ₹10,000
    part_res = client.post(
        f"/api/rent/{tenant_id}/payment",
        json={
            "billing_month": month,
            "action": "add_payment",
            "amount": 10000,
            "payment_mode": "UPI",
            "note": "First installment",
        },
    )
    assert part_res.status_code == 200
    part_rec = part_res.json()["record"]
    assert part_rec["amount_paid"] == 10000.0
    assert part_rec["pending_amount"] == 9200.0
    assert part_rec["status"] == "Pending"

    # 4. Mark remaining balance as Paid (Clear)
    paid_res = client.post(
        f"/api/rent/{tenant_id}/payment",
        json={
            "billing_month": month,
            "action": "mark_paid",
            "payment_mode": "UPI",
        },
    )
    assert paid_res.status_code == 200
    paid_rec = paid_res.json()["record"]
    assert paid_rec["amount_paid"] == 19200.0
    assert paid_rec["pending_amount"] == 0.0
    assert paid_rec["status"] == "Paid"

    # 5. Edit tenant base rent -> increases total due, status returns to Pending
    edit_res = client.put(
        f"/api/tenants/{tenant_id}",
        json={
            "full_name": "Meera Kulkarni",
            "phone": "+91 97654 12345",
            "room_number": "Flat 301",
            "monthly_base_rent": 19000,
            "security_deposit": 36000,
            "join_date": "2026-11-01",
            "login_id": "flat301",
            "password": "",
            "billing_month": month,
        },
    )
    assert edit_res.status_code == 200

    history = client.get(f"/api/tenants/{tenant_id}/history").json()
    curr_m_row = [m for m in history["months"] if m["billing_month"] == month][0]
    assert curr_m_row["total_due_inr"] == "₹20,200"
    assert curr_m_row["pending_inr"] == "₹1,000"
    assert curr_m_row["status"] == "Pending"

    # 6. Delete tenant
    del_res = client.delete(f"/api/tenants/{tenant_id}")
    assert del_res.status_code == 200


def test_complaint_video_upload_streaming_and_status_toggle(client: TestClient):
    # Log in as Tenant Priya (flat102)
    login_tenant(client, "flat102", "tenant123")

    portal = client.get("/tenant")
    assert portal.status_code == 200
    assert "Priya Nair" in portal.text
    assert "₹12,500" in portal.text

    # Reject disallowed extension (.txt)
    bad_ext = client.post(
        "/api/tenant/complaints",
        data={
            "title": "Broken switch",
            "description": "Hall light switch sparks on press",
            "urgency": "High",
        },
        files={"video": ("script.txt", b"not a video", "text/plain")},
    )
    assert bad_ext.status_code == 400

    # Upload valid .mp4 video
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x01\x02\x03\x04" * 256)
    ok_res = client.post(
        "/api/tenant/complaints",
        data={
            "title": "Bathroom pipe leakage",
            "description": "Continuous drip near main valve",
            "urgency": "Urgent",
        },
        files={"video": ("leakage_clip.mp4", fake_mp4, "video/mp4")},
    )
    assert ok_res.status_code == 201
    comp_data = ok_res.json()["complaint"]
    video_url = comp_data["video_url"]
    comp_id = comp_data["id"]
    assert video_url.startswith("/uploads/videos/")

    # Owning tenant can stream video (including HTTP Range request)
    stream_res = client.get(video_url, headers={"Range": "bytes=0-15"})
    assert stream_res.status_code == 206
    assert stream_res.headers["content-range"] == f"bytes 0-15/{len(fake_mp4)}"
    assert len(stream_res.content) == 16

    # Another tenant CANNOT access Priya's video
    login_tenant(client, "flat101", "tenant123")
    forbidden_res = client.get(video_url)
    assert forbidden_res.status_code == 403

    # Landlord CAN view video and toggle status Open -> In Progress -> Resolved
    login_landlord(client)
    landlord_video = client.get(video_url)
    assert landlord_video.status_code == 200
    assert landlord_video.content == fake_mp4

    for next_status in ("In Progress", "Resolved"):
        upd = client.patch(
            f"/api/complaints/{comp_id}/status",
            json={"status": next_status, "landlord_note": f"Updated to {next_status}"},
        )
        assert upd.status_code == 200
        assert upd.json()["complaint"]["status"] == next_status

    dash_html = client.get("/landlord").text
    assert "Bathroom pipe leakage" in dash_html
    assert video_url in dash_html


def test_edge_cases_mov_webm_size_limit_and_cascade_cleanup(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """Verify .mov/.webm uploads, no-video form submit, size limits, and video deletion cleanup."""
    login_tenant(client, "room204", "tenant123")

    # 1. Submit complaint without attaching a video file
    no_vid = client.post(
        "/api/tenant/complaints",
        data={
            "title": "Window latch loose",
            "description": "Living room window latch needs tightening.",
            "urgency": "Low",
        },
    )
    assert no_vid.status_code == 201
    assert no_vid.json()["complaint"]["video_url"] is None

    # 2. Submit .webm and .mov complaints
    webm_res = client.post(
        "/api/tenant/complaints",
        data={
            "title": "Balcony drain clogged",
            "description": "Rainwater collects near balcony corner.",
            "urgency": "Medium",
        },
        files={"video": ("drain.webm", b"\x1a\x45\xdf\xa3" + b"\x00" * 64, "video/webm")},
    )
    assert webm_res.status_code == 201
    webm_url = webm_res.json()["complaint"]["video_url"]
    webm_filename = Path(webm_url).name

    mov_res = client.post(
        "/api/tenant/complaints",
        data={
            "title": "Door hinge squeaks",
            "description": "Main door top hinge makes loud noise.",
            "urgency": "Low",
        },
        files={"video": ("hinge.mov", b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 64, "video/quicktime")},
    )
    assert mov_res.status_code == 201
    assert client.get(mov_res.json()["complaint"]["video_url"]).status_code == 200

    # 3. Enforce max size limit cleanly
    monkeypatch.setattr(main, "MAX_VIDEO_SIZE_BYTES", 100)
    too_big = client.post(
        "/api/tenant/complaints",
        data={
            "title": "Oversized clip",
            "description": "Testing server file size limit enforcement.",
            "urgency": "High",
        },
        files={"video": ("big.mp4", b"\x00" * 256, "video/mp4")},
    )
    assert too_big.status_code == 413

    # 4. Landlord electricity removal + set_paid adjustment + cascade delete cleans up video
    login_landlord(client)
    month = main.current_month_str()
    # Find Rohan Verma (room204) id
    db = main.SessionLocal()
    try:
        rohan = db.query(main.Tenant).filter(main.Tenant.login_id == "room204").first()
        rohan_id = rohan.id
    finally:
        db.close()

    elec = client.post(
        "/api/electricity",
        json={
            "tenant_id": rohan_id,
            "billing_month": month,
            "previous_reading": 100,
            "current_reading": 150,
            "rate_per_unit": 12.5,
        },
    )
    assert elec.status_code == 200
    bill_id = elec.json()["bill"]["id"]
    assert elec.json()["bill"]["total_amount"] == 625.0

    # Delete electricity bill and ensure rent resets to base rent (9500)
    del_elec = client.delete(f"/api/electricity/{bill_id}")
    assert del_elec.status_code == 200

    # Set paid amount and then adjust downward
    client.post(
        f"/api/rent/{rohan_id}/payment",
        json={"billing_month": month, "action": "set_paid", "amount": 9500},
    )
    adj = client.post(
        f"/api/rent/{rohan_id}/payment",
        json={"billing_month": month, "action": "set_paid", "amount": 4000, "note": "Cheque bounced"},
    )
    assert adj.status_code == 200
    assert adj.json()["record"]["pending_amount"] == 5500.0
    assert adj.json()["record"]["status"] == "Pending"

    # Next month ledger auto-initializes when visited
    next_m = main.shift_month(month, 1)
    next_dash = client.get(f"/landlord?month={next_m}")
    assert next_dash.status_code == 200
    assert "Rohan Verma" in next_dash.text

    # Deleting tenant removes uploaded complaint video file from disk
    video_disk_path = main.UPLOAD_VIDEO_DIR / webm_filename
    assert video_disk_path.exists()
    del_tenant = client.delete(f"/api/tenants/{rohan_id}")
    assert del_tenant.status_code == 200
    assert not video_disk_path.exists()


def test_whatsapp_reminder_links_and_tenant_in_app_notifications(client: TestClient):
    """Verify urllib.parse.quote WhatsApp URLs on Landlord Dashboard and In-App Alerts on Tenant Portal."""
    import re as _re
    from urllib.parse import unquote

    # Phone normalization check
    assert main.normalize_indian_wa_phone("+91 98765 43210") == "919876543210"
    assert main.normalize_indian_wa_phone("9876543210") == "919876543210"
    assert main.normalize_indian_wa_phone("09876543210") == "919876543210"

    # 1. Landlord dashboard shows Send WhatsApp Reminder button for pending tenants only
    login_landlord(client)
    month = main.current_month_str()
    dash_html = client.get(f"/landlord?month={month}").text
    assert "Send WhatsApp Reminder" in dash_html

    wa_links = _re.findall(r'href="(https://wa\.me/[^"]+)"', dash_html)
    # Seeded pending tenants: Priya Nair (919820111223) and Rohan Verma (919911233445)
    # Paid tenant Aarav Sharma (919876543210) must NOT have a WhatsApp reminder link
    assert len(wa_links) == 2
    priya_links = [u for u in wa_links if u.startswith("https://wa.me/919820111223?text=")]
    assert len(priya_links) == 1
    assert not any("919876543210" in u for u in wa_links)

    # Verify proper urllib.parse.quote encoding (%E2%82%B9 for ₹, %0A for newlines, %20 for spaces)
    priya_url = priya_links[0]
    assert "%E2%82%B9" in priya_url
    assert "%0A" in priya_url
    assert " " not in priya_url

    decoded_msg = unquote(priya_url.split("?text=", 1)[1])
    assert "Priya Nair" in decoded_msg
    assert "Flat 102" in decoded_msg
    assert "₹12,500" in decoded_msg
    assert "₹950 (95 units" in decoded_msg
    assert "₹6,450" in decoded_msg

    # Marking Priya as Paid removes her WhatsApp reminder URL
    db = main.SessionLocal()
    try:
        priya = db.query(main.Tenant).filter(main.Tenant.login_id == "flat102").first()
        priya_id = priya.id
    finally:
        db.close()

    paid_res = client.post(
        f"/api/rent/{priya_id}/payment",
        json={"billing_month": month, "action": "mark_paid"},
    )
    assert paid_res.status_code == 200
    assert paid_res.json()["whatsapp_url"] is None

    # 2. Tenant Portal In-App Notification banner
    # Rohan (room204) has pending rent -> shows Rent Due Alert banner
    login_tenant(client, "room204", "tenant123")
    rohan_portal = client.get(f"/tenant?month={month}").text
    assert 'id="in-app-rent-alert"' in rohan_portal
    assert "In-App Notification" in rohan_portal
    assert "Rent Due Alert" in rohan_portal
    assert "₹9,500" in rohan_portal

    # Aarav (flat101) is clear for current month, check clear banner (and cross-month alert when next month is pending)
    login_tenant(client, "flat101", "tenant123")
    aarav_portal = client.get(f"/tenant?month={month}").text
    assert "All rent and electricity dues are Clear" in aarav_portal

    # Viewing next month initializes pending ledger for next month -> viewing current month alerts cross-month pending
    next_m = main.shift_month(month, 1)
    aarav_next = client.get(f"/tenant?month={next_m}").text
    assert "Rent Due Alert" in aarav_next
    aarav_curr_after = client.get(f"/tenant?month={month}").text
    assert "Outstanding from Other Month(s)" in aarav_curr_after


def test_payment_transactions_utr_screenshots_filters_and_receipts(client: TestClient):
    """End-to-end test for Transaction History, UTR validation, screenshot access, approval, and receipts."""
    month = main.current_month_str()

    # 1. Tenant Priya (flat102) submits payment proof for remaining ₹6,450
    login_tenant(client, "flat102", "tenant123")

    # Reject non-12-digit UTR
    bad_utr = client.post(
        "/api/tenant/payments",
        data={"billing_month": month, "amount_paid": "6450", "utr_number": "12345"},
    )
    assert bad_utr.status_code == 400
    assert "12 digits" in bad_utr.json()["detail"]

    # Reject invalid screenshot file type
    bad_ss = client.post(
        "/api/tenant/payments",
        data={"billing_month": month, "amount_paid": "6450", "utr_number": "998877665544"},
        files={"screenshot": ("proof.txt", b"hello", "text/plain")},
    )
    assert bad_ss.status_code == 400

    # Valid submission with 12-digit UTR + PNG screenshot
    fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (b"\x00" * 32)
    ok_sub = client.post(
        "/api/tenant/payments",
        data={
            "billing_month": month,
            "amount_paid": "6450",
            "utr_number": "998877665544",
            "payment_mode": "UPI",
        },
        files={"screenshot": ("gpay.png", fake_png, "image/png")},
    )
    assert ok_sub.status_code == 201
    txn_info = ok_sub.json()["transaction"]
    txn_id = txn_info["id"]
    txn_code = txn_info["transaction_id"]
    ss_url = txn_info["screenshot_url"]
    assert txn_info["status"] == "Pending Verification"
    assert ss_url.startswith("/uploads/screenshots/")

    # Duplicate active UTR is rejected
    dup = client.post(
        "/api/tenant/payments",
        data={"billing_month": month, "amount_paid": "6450", "utr_number": "998877665544"},
    )
    assert dup.status_code == 400

    # Owning tenant can view screenshot & Payment History tab shows UTR + Pending Verification
    assert client.get(ss_url).status_code == 200
    portal_html = client.get(f"/tenant?month={month}").text
    assert "Payment History" in portal_html
    assert txn_code in portal_html
    assert "998877665544" in portal_html
    assert "Pending Verification" in portal_html
    # Receipt is not allowed while Pending Verification
    assert client.get(f"/receipts/{txn_code}").status_code == 400

    # Another tenant cannot access Priya's screenshot or receipt
    login_tenant(client, "flat101", "tenant123")
    assert client.get(ss_url).status_code == 403
    assert client.get(f"/receipts/{txn_code}").status_code == 403

    # 2. Landlord Transaction History page + Filters
    login_landlord(client)
    assert client.get(ss_url).status_code == 200

    all_txns_html = client.get("/landlord/transactions").text
    assert txn_code in all_txns_html
    assert "998877665544" in all_txns_html

    # Filter by Tenant Name / Room Number + Status=Pending Verification
    filtered_pending = client.get(
        f"/landlord/transactions?q=Flat+102&month={month}&status_filter=Pending+Verification"
    ).text
    assert txn_code in filtered_pending
    assert "Aarav Sharma" not in filtered_pending

    # Filter by Status=Paid excludes pending submission
    filtered_paid = client.get(
        f"/landlord/transactions?q=Flat+102&month={month}&status_filter=Paid"
    ).text
    assert txn_code not in filtered_paid
    assert "435918745201" in filtered_paid

    # 3. Landlord approves Priya's pending transaction -> credits RentRecord & enables Receipt
    approve_res = client.patch(
        f"/api/transactions/{txn_id}/status",
        json={"status": "Approved/Paid", "review_note": "UTR matched in HDFC statement"},
    )
    assert approve_res.status_code == 200
    assert approve_res.json()["transaction"]["status"] == "Approved/Paid"
    assert approve_res.json()["rent_status"] == "Paid"
    assert approve_res.json()["pending_amount"] == 0.0

    # Receipt works for both Landlord and owning Tenant
    landlord_receipt = client.get(f"/receipts/{txn_code}")
    assert landlord_receipt.status_code == 200
    assert "Official Payment Receipt" in landlord_receipt.text
    assert "998877665544" in landlord_receipt.text
    assert "₹6,450" in landlord_receipt.text
    assert "₹12,500" in landlord_receipt.text
    assert "₹950" in landlord_receipt.text

    login_tenant(client, "flat102", "tenant123")
    tenant_receipt = client.get(f"/receipts/{txn_code}")
    assert tenant_receipt.status_code == 200
    assert "View/Print Receipt" in client.get(f"/tenant?month={month}").text

    # 4. Landlord rejects seeded Rohan (room204) pending UTR -> balance stays Pending
    login_landlord(client)
    db = main.SessionLocal()
    try:
        rohan_txn = (
            db.query(main.Transaction)
            .filter(main.Transaction.utr_number == "608412398745")
            .first()
        )
        rohan_txn_id = rohan_txn.id
        rohan_txn_code = rohan_txn.transaction_id
    finally:
        db.close()

    rej_res = client.patch(
        f"/api/transactions/{rohan_txn_id}/status",
        json={"status": "Rejected", "review_note": "UTR not credited"},
    )
    assert rej_res.status_code == 200
    assert rej_res.json()["transaction"]["status"] == "Rejected"
    assert rej_res.json()["pending_amount"] == 9500.0

    filtered_rej = client.get("/landlord/transactions?status_filter=Rejected").text
    assert rohan_txn_code in filtered_rej
    assert "UTR not credited" in filtered_rej


def test_upi_app_chooser_qr_settings_and_deep_links(client: TestClient):
    """Verify sanitized UPI deep links, pure-white 260px QR display, Download QR, and lossless QR upload."""
    import html
    from urllib.parse import unquote

    # 1. Default seeded UPI deep link & auto-generated QR SVG on Tenant Portal (Priya, Flat 102, ₹6,450 pending)
    login_tenant(client, "flat102", "tenant123")
    raw_html = client.get("/tenant").text
    portal_html = html.unescape(raw_html)
    assert "Pay via UPI App" in portal_html
    assert "Copy UPI ID" in portal_html
    assert "Download QR" in portal_html
    assert "For amounts over ₹2,000, scan directly using another phone's camera" in portal_html
    assert "bg-white p-4 rounded-lg shadow-sm" in portal_html
    assert "width: 260px; height: 260px; object-fit: contain;" in portal_html
    assert "rajesh.rent@okicici" in portal_html
    assert "GPay" in portal_html
    assert "PhonePe" in portal_html
    assert "Paytm" in portal_html
    assert "<svg" in portal_html  # Auto-generated QR SVG before landlord uploads a static image

    expected_upi = (
        "upi://pay?pa=rajesh.rent@okicici&pn=Rajesh%20Kumar&am=6450.00&cu=INR&tn=RentFlat102"
    )
    assert expected_upi in portal_html
    assert "tez://upi/pay?pa=rajesh.rent@okicici" in portal_html
    assert "phonepe://pay?pa=rajesh.rent@okicici" in portal_html
    assert "paytmmp://pay?pa=rajesh.rent@okicici" in portal_html
    assert "Submit 12-Digit UTR / Screenshot" in portal_html

    # 2. Landlord updates UPI ID (with spaces), Account Name (with '&'), and uploads high-res QR PNG
    login_landlord(client)
    bad_upi = client.post(
        "/api/landlord/upi-settings",
        data={"upi_id": "invalid_upi", "upi_account_name": "Rajesh Kumar", "remove_qr": "false"},
    )
    assert bad_upi.status_code == 400

    fake_qr_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (b"\x01\x02\x03\x04" * 256)
    upd_upi = client.post(
        "/api/landlord/upi-settings",
        data={
            "upi_id": "  sharma.properties@ybl  ",
            "upi_account_name": "Sharma & Sons Residency",
            "remove_qr": "false",
        },
        files={"qr_image": ("static_qr.png", fake_qr_png, "image/png")},
    )
    assert upd_upi.status_code == 200
    qr_url = upd_upi.json()["qr_url"]
    assert qr_url.startswith("/uploads/qr/")

    # Unauthenticated cannot fetch QR; authenticated tenant gets exact lossless QR bytes & download header
    client.get("/logout", follow_redirects=False)
    assert client.get(qr_url).status_code == 401

    login_tenant(client, "flat102", "tenant123")
    qr_resp = client.get(qr_url)
    assert qr_resp.status_code == 200
    assert qr_resp.content == fake_qr_png

    qr_dl = client.get(f"{qr_url}?download=1")
    assert qr_dl.status_code == 200
    assert "attachment;" in qr_dl.headers.get("content-disposition", "")

    updated_portal = html.unescape(client.get("/tenant").text)
    assert qr_url in updated_portal
    assert "width: 260px; height: 260px; object-fit: contain;" in updated_portal
    assert (
        "upi://pay?pa=sharma.properties@ybl&pn=Sharma%20%26%20Sons%20Residency&am=6450.00&cu=INR&tn=RentFlat102"
        in updated_portal
    )
    assert unquote("Sharma%20%26%20Sons%20Residency") == "Sharma & Sons Residency"


def test_advance_rent_payment_wallet_credit_and_auto_adjustment(client: TestClient):
    """Verify Combined/Advance payments credit advance_balance and auto-adjust future rent & electricity bills."""
    month = main.current_month_str()
    next_month = main.shift_month(month, 1)
    month_after = main.shift_month(month, 2)

    # 1. Tenant Priya (flat102) has ₹6,450 pending in current month.
    # She checks dynamic QR for custom ₹20,000 and submits Combined payment proof.
    login_tenant(client, "flat102", "tenant123")
    qr_svg_res = client.get("/api/tenant/upi-qr.svg?amount=20000")
    assert qr_svg_res.status_code == 200
    assert "<svg" in qr_svg_res.text

    portal_before = client.get(f"/tenant?month={month}").text
    assert "Advance Balance: ₹0" in portal_before
    assert "+1 Mo Advance" in portal_before

    sub = client.post(
        "/api/tenant/payments",
        data={
            "billing_month": month,
            "amount_paid": "20000",
            "utr_number": "112233445566",
            "payment_mode": "UPI",
        },
    )
    assert sub.status_code == 201
    assert sub.json()["transaction"]["payment_type"] == "Combined"
    txn_id = sub.json()["transaction"]["id"]

    # 2. Landlord approves ₹20,000 -> clears ₹6,450 due and credits ₹13,550 to advance_balance
    login_landlord(client)
    app_res = client.patch(
        f"/api/transactions/{txn_id}/status",
        json={"status": "Approved/Paid"},
    )
    assert app_res.status_code == 200
    app_data = app_res.json()
    assert app_data["rent_status"] == "Paid"
    assert app_data["pending_amount"] == 0.0
    assert app_data["transaction"]["payment_type"] == "Combined"
    assert app_data["transaction"]["advance_credited_amount"] == 13550.0
    assert app_data["advance_balance"] == 13550.0

    # Dashboard shows Advance Balance badge
    dash_curr = client.get(f"/landlord?month={month}").text
    assert "Advance Balance: ₹13,550" in dash_curr

    # 3. Landlord opens next month -> Base Rent ₹12,500 auto-adjusted from ₹13,550 -> Paid (From Advance), ₹1,050 left!
    dash_next = client.get(f"/landlord?month={next_month}").text
    assert "Paid (From Advance)" in dash_next
    assert "Advance Balance: ₹1,050" in dash_next

    # 4. Landlord adds ₹1,500 Electricity Bill for Priya in next_month -> uses remaining ₹1,050, ₹450 Pending!
    db = main.SessionLocal()
    try:
        priya = db.query(main.Tenant).filter(main.Tenant.login_id == "flat102").first()
        priya_id = priya.id
    finally:
        db.close()

    elec = client.post(
        "/api/electricity",
        json={
            "tenant_id": priya_id,
            "billing_month": next_month,
            "previous_reading": 975,
            "current_reading": 1125,
            "rate_per_unit": 10,
        },
    )
    assert elec.status_code == 200
    elec_data = elec.json()
    assert elec_data["advance_deducted"] == 1050.0
    assert elec_data["advance_balance"] == 0.0
    assert elec_data["rent"]["total_due"] == 14000.0
    assert elec_data["rent"]["amount_paid"] == 13550.0
    assert elec_data["rent"]["pending_amount"] == 450.0
    assert elec_data["rent"]["status"] == "Pending"

    # 5. Pure Advance Rent when current month is clear -> month_after auto-marked Paid (From Advance)
    clear_next = client.post(
        f"/api/rent/{priya_id}/payment",
        json={"billing_month": next_month, "action": "mark_paid"},
    )
    assert clear_next.status_code == 200

    # Pure Advance payment of ₹12,500 via Landlord manual payment -> credited to wallet
    adv_pay = client.post(
        f"/api/rent/{priya_id}/payment",
        json={
            "billing_month": next_month,
            "action": "add_payment",
            "amount": 12500,
            "payment_mode": "UPI",
            "utr_number": "778899001122",
        },
    )
    assert adv_pay.status_code == 200

    # Opening month_after automatically pays ₹12,500 from Advance Wallet!
    dash_m2 = client.get(f"/landlord?month={month_after}").text
    assert "Paid (From Advance)" in dash_m2

    # Transaction History logs both Advance credit & Advance Adjustment for Landlord and Tenant
    txns_html = client.get("/landlord/transactions?q=Flat+102").text
    assert "Combined" in txns_html
    assert "Advance Rent" in txns_html
    assert "Advance Adjustment" in txns_html
    assert "Advance Wallet" in txns_html

    login_tenant(client, "flat102", "tenant123")
    tp_html = client.get(f"/tenant?month={month_after}").text
    assert "Paid (From Advance)" in tp_html
    assert "Advance Adjustment" in tp_html
    assert "Advance Balance: ₹0" in tp_html





