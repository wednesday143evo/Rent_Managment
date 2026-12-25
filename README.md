# RentFlow India — Rent Management Dashboard

A responsive, modern Rent Management Dashboard built with **FastAPI**, **SQLite (SQLAlchemy)**, **Jinja2**, **Tailwind CSS**, and **JavaScript** featuring Landlord (Admin) and Tenant (Renter) roles, Indian Rupee (`₹`) formatting, manual electricity meter billing, and maintenance issue reporting with video uploads.

## Folder Structure

```text
Rent_Managment/
├── main.py                  # FastAPI app, routes, seeding, video streaming
├── database.py              # SQLite engine & SQLAlchemy session setup
├── models.py                # ORM models (Landlord, Tenant, RentRecord, ElectricityBill, PaymentRecord, Complaint)
├── auth.py                  # PBKDF2 password hashing, session helpers, INR formatting
├── requirements.txt         # Python dependencies
├── templates/
│   ├── base.html
│   ├── login.html
│   ├── landlord_dashboard.html
│   └── tenant_portal.html
├── static/
│   ├── css/styles.css
│   └── js/app.js
├── uploads/
│   └── videos/              # Uploaded tenant complaint videos (.mp4, .mov, .webm)
└── tests/
    └── test_app.py          # Pytest end-to-end integration tests
```

## Quick Start

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Start the development server:
   ```bash
   uvicorn main:app --reload
   ```
   *(If `uvicorn` is not on your PATH on Windows, run `python -m uvicorn main:app --reload`.)*
3. Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

## Default Demo Credentials (Seeded on First Launch)

- **Landlord (Admin):** `admin` / `admin123`
- **Sample Tenants:**
  - `flat101` / `tenant123` (Aarav Sharma — Flat 101)
  - `flat102` / `tenant123` (Priya Nair — Flat 102)
  - `room204` / `tenant123` (Rohan Verma — Room 204)

## Deploy on Render

This repository includes [render.yaml](render.yaml) and a `/health` endpoint.

- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
- **Recommended Environment Variables:**
  - `RENT_APP_SECRET_KEY` (auto-generated in `render.yaml`)
  - `RENT_ADMIN_USERNAME` and `RENT_ADMIN_PASSWORD` (change defaults for production)
  - `RENT_DATA_DIR` (optional; point to a mounted Persistent Disk like `/var/data` on paid Render plans so SQLite & videos persist across redeploys)

