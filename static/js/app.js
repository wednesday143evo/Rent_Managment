/**
 * TenDentRent — Shared Frontend Utilities
 */

/**
 * Escape HTML special characters before interpolating into innerHTML.
 */
function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * Format a numeric value in Indian Rupee grouping (e.g. ₹1,25,000 or ₹12,500.50).
 */
function formatINR(value, withSymbol = true) {
  const num = Number(value || 0);
  if (!Number.isFinite(num)) return withSymbol ? "₹0" : "0";
  const rounded = Math.round(num * 100) / 100;
  const hasDecimals = Math.abs(rounded % 1) > 0.001;
  const formatted = new Intl.NumberFormat("en-IN", {
    minimumFractionDigits: hasDecimals ? 2 : 0,
    maximumFractionDigits: 2,
  }).format(rounded);
  return withSymbol ? `₹${formatted}` : formatted;
}

/**
 * Display a dismissible toast notification.
 * @param {string} message
 * @param {'success'|'error'|'info'} type
 */
function showToast(message, type = "success") {
  const container = document.getElementById("toast-container");
  if (!container) return;

  const palette = {
    success: "bg-emerald-600 text-white border-emerald-500",
    error: "bg-rose-600 text-white border-rose-500",
    info: "bg-slate-800 text-white border-slate-700",
  };
  const icons = {
    success: `<svg class="w-5 h-5 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>`,
    error: `<svg class="w-5 h-5 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>`,
    info: `<svg class="w-5 h-5 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2"><path stroke-linecap="round" stroke-linejoin="round" d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>`,
  };

  const toast = document.createElement("div");
  toast.className = `toast-enter flex items-center gap-3 px-4 py-3 rounded-xl shadow-lg border text-sm font-medium max-w-md pointer-events-auto ${palette[type] || palette.info}`;
  toast.innerHTML = `
    ${icons[type] || icons.info}
    <span class="flex-1 leading-snug"></span>
    <button type="button" class="opacity-80 hover:opacity-100 ml-2" aria-label="Close">&times;</button>
  `;
  toast.querySelector("span").textContent = message;
  toast.querySelector("button").addEventListener("click", () => toast.remove());

  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = "0";
    toast.style.transition = "opacity 0.2s ease";
    setTimeout(() => toast.remove(), 220);
  }, 4200);
}

/**
 * Helper to make JSON API requests with unified error handling.
 */
async function apiRequest(url, options = {}) {
  const res = await fetch(url, {
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  });

  let data = {};
  const contentType = res.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    data = await res.json();
  }

  if (!res.ok) {
    if (res.status === 401) {
      window.location.href = "/login";
      throw new Error("Session expired. Redirecting to login...");
    }
    const detail = Array.isArray(data.detail)
      ? data.detail.map((e) => e.msg || String(e)).join(", ")
      : data.detail || `Request failed (${res.status})`;
    throw new Error(detail);
  }
  return data;
}

/**
 * Persist flash toast across page reload via sessionStorage.
 */
function saveFlashToast(message, type = "success") {
  try {
    sessionStorage.setItem("tendentrent_toast", JSON.stringify({ message, type }));
  } catch (_) {}
}

document.addEventListener("DOMContentLoaded", () => {
  try {
    const raw = sessionStorage.getItem("tendentrent_toast");
    if (raw) {
      sessionStorage.removeItem("tendentrent_toast");
      const parsed = JSON.parse(raw);
      if (parsed && parsed.message) {
        showToast(parsed.message, parsed.type || "success");
      }
    }
  } catch (_) {}
});
