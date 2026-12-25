"""Authentication, password hashing, formatting helpers, and session role dependencies."""

import hashlib
import hmac
import os
import secrets
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException, Request, status

SESSION_SECRET_KEY = os.environ.get("RENT_APP_SECRET_KEY") or secrets.token_hex(32)
# Keep a deterministic fallback only if explicitly desired across --reload workers?
# Wait: with uvicorn --reload on Windows, worker reloads regenerate module globals!
# Let's persist a dev secret in a local dotfile or derive from DB path/env so sessions survive --reload!


def get_session_secret() -> str:
    """Return session signing key, persisting a local dev secret so --reload preserves logins."""
    env_key = os.environ.get("RENT_APP_SECRET_KEY")
    if env_key:
        return env_key
    secret_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".session_secret")
    if os.path.exists(secret_file):
        with open(secret_file, "r", encoding="utf-8") as fh:
            value = fh.read().strip()
            if len(value) >= 32:
                return value
    new_key = secrets.token_hex(32)
    try:
        with open(secret_file, "w", encoding="utf-8") as fh:
            fh.write(new_key)
    except OSError:
        pass
    return new_key


PBKDF2_ITERATIONS = 120_000


def hash_password(password: str) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random salt."""
    if not password:
        raise ValueError("Password cannot be empty")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ITERATIONS
    ).hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    try:
        algorithm, iter_str, salt, expected_digest = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        actual_digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations
        ).hex()
        return hmac.compare_digest(actual_digest, expected_digest)
    except (ValueError, TypeError):
        return False


def format_inr(value: Any, include_symbol: bool = True) -> str:
    """Format a number in Indian Rupee comma grouping (e.g., ₹1,25,000 or ₹12,500.50)."""
    try:
        num = float(value or 0.0)
    except (TypeError, ValueError):
        num = 0.0

    negative = num < 0
    num = abs(round(num, 2))
    whole_part = int(num)
    frac_part = round(num - whole_part, 2)

    s = str(whole_part)
    if len(s) <= 3:
        grouped = s
    else:
        last_three = s[-3:]
        rest = s[:-3]
        parts = []
        while len(rest) > 2:
            parts.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            parts.append(rest)
        grouped = ",".join(reversed(parts)) + "," + last_three

    if frac_part > 0:
        frac_str = f"{frac_part:.2f}"[1:]  # '.50'
        if frac_str.endswith("0"):
            frac_str = frac_str  # keep 2 decimals for currency clarity e.g. .50
        formatted = f"{grouped}{frac_str}"
    else:
        formatted = grouped

    prefix = "-" if negative else ""
    symbol = "₹" if include_symbol else ""
    return f"{prefix}{symbol}{formatted}"


def format_month_label(month_str: str) -> str:
    """Convert 'YYYY-MM' into 'December 2026'."""
    try:
        dt = datetime.strptime(month_str, "%Y-%m")
        return dt.strftime("%B %Y")
    except ValueError:
        return month_str


def get_session_user(request: Request) -> Optional[dict]:
    """Read current authenticated user metadata from session cookie."""
    role = request.session.get("role")
    user_id = request.session.get("user_id")
    if not role or not user_id:
        return None
    return {
        "role": role,
        "user_id": user_id,
        "username": request.session.get("username", ""),
        "full_name": request.session.get("full_name", ""),
    }


def require_landlord(request: Request) -> dict:
    """Ensure the request is authenticated as Landlord (Admin)."""
    user = get_session_user(request)
    if not user or user["role"] != "landlord":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Landlord authentication required",
        )
    return user


def require_tenant(request: Request) -> dict:
    """Ensure the request is authenticated as Tenant (Renter)."""
    user = get_session_user(request)
    if not user or user["role"] != "tenant":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Tenant authentication required",
        )
    return user
