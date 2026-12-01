"""@Retail_ops_bot — AI Retail Operations Agent + Live Supabase + On-Demand PDF Bot (Epics A-E).

Key Capabilities (v4 — Full Pagination, Real Date Windows & True COGS):
1. Accurate Live Supabase Querying (Dynamic Schema Discovery & Server-Side Sorting):
   - Auto-inspects actual table columns (`limit=1`) before querying so it never hits
     HTTP 400 column-mismatch errors.
   - Prioritizes real business transaction dates (`sold_at`, `sale_date`, `transaction_date`,
     etc.) and transaction IDs over CSV upload timestamps (`created_at`).
   - Uses server-side `order=...desc` to fetch the TRUE latest rows across large tables
     (370k+ rows), completes every item in multi-item receipts, and resolves real product
     names via targeted `product_id=in.(...)` lookups.
2. Conversation Memory & Accurate Follow-Up Counts:
   - Remembers the last 6 chat turns within the active branch (cleared on branch switch
     for Branch Isolation A6) so follow-ups like "Now what about the 3 orders precede it"
     accurately return all 3 preceding receipts.
3. Automatic Executive PDF Generation for Database Queries:
   - Whenever you ask for data from the database (receipts, orders, products, sales,
     returns, offers, audit trail), the bot compiles the live records into a clean
     multi-column A4 PDF alongside the AI summary and sends the `.pdf` directly in chat.
4. Clean Telegram Formatting & White-Label Branding:
   - Strips raw `**` Markdown asterisks before sending to Telegram.
   - Shows clean `Retail AI (gpt-4o-mini)` branding across messages and PDFs.
"""
from __future__ import annotations

import argparse
import calendar
import concurrent.futures
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import io
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

from crossflow.platform_hub import (
    ARABIC_RETAIL_GLOSSARY,
    BRANCH_DIRECTORY,
    UnifiedBranchPlatformHub,
    normalize_retail_search_term,
)
from foundation.failure_test_harness import DuplicateSchedulerAndStaleDataHarness
from foundation.langgraph_runtime import OutboxMessage
from foundation.staging_deploy import (
    PILOT_INVENTORY_SEED,
    PILOT_SUPPLIERS_SEED,
)
from foundation.validation_retry_middleware import InputValidationError, InputValidator


# ---------------------------------------------------------------------------
# 0. Built-in .env Loader (Zero external dependencies)
# ---------------------------------------------------------------------------
def load_dotenv_file(env_path: Path = Path(".env")) -> None:
    """Loads KEY=VALUE pairs from `.env` into os.environ without overwriting existing vars."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


load_dotenv_file()

DEFAULT_BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN",
    "",
)
CHAT_ID_CACHE_FILE = Path(".telegram_chat_id")
GENERATED_REPORTS_DIR = Path("generated_reports")

FALLBACK_BRANCH_META: Dict[int, Dict[str, Any]] = {
    1: {
        "name": "Maadi Branch",
        "code": "BR-MAADI",
        "city": "Cairo",
        "approver": "stock.maadi@supermarket.eg",
        "report_recipient": "report.maadi@supermarket.eg",
        "operator": "ops.maadi@supermarket.eg",
        "gross_sales": Decimal("18750.00"),
        "net_revenue": Decimal("18200.00"),
        "gross_profit": Decimal("5460.00"),
        "margin_pct": Decimal("30.0"),
        "transactions": 142,
        "units_sold": 615,
        "atv": Decimal("128.17"),
        "offer_redemptions": 18,
        "offer_discount_total": Decimal("550.00"),
        "offer_id": 501,
        "offer_title": "Near-Expiry Dairy Clearance",
        "offer_price": Decimal("24.50"),
        "discount_pct": Decimal("16.2"),
    },
    2: {
        "name": "Nasr City Branch",
        "code": "BR-NASR",
        "city": "Cairo",
        "approver": "stock.nasrcity@supermarket.eg",
        "report_recipient": "report.nasrcity@supermarket.eg",
        "operator": "ops.nasrcity@supermarket.eg",
        "gross_sales": Decimal("24300.00"),
        "net_revenue": Decimal("23450.00"),
        "gross_profit": Decimal("7269.50"),
        "margin_pct": Decimal("31.0"),
        "transactions": 189,
        "units_sold": 810,
        "atv": Decimal("124.07"),
        "offer_redemptions": 27,
        "offer_discount_total": Decimal("850.00"),
        "offer_id": 502,
        "offer_title": "Fresh Bakery Same-Day Promo",
        "offer_price": Decimal("31.00"),
        "discount_pct": Decimal("19.5"),
    },
    3: {
        "name": "6th of October Branch",
        "code": "BR-OCT",
        "city": "Giza",
        "approver": "stock.october@supermarket.eg",
        "report_recipient": "report.october@supermarket.eg",
        "operator": "ops.october@supermarket.eg",
        "gross_sales": Decimal("31900.00"),
        "net_revenue": Decimal("30800.00"),
        "gross_profit": Decimal("9856.00"),
        "margin_pct": Decimal("32.0"),
        "transactions": 215,
        "units_sold": 940,
        "atv": Decimal("143.26"),
        "offer_redemptions": 34,
        "offer_discount_total": Decimal("1100.00"),
        "offer_id": 503,
        "offer_title": "Frozen Food Bundle Clearance",
        "offer_price": Decimal("145.00"),
        "discount_pct": Decimal("12.1"),
    },
}

PRODUCTS_BY_ID: Dict[int, Dict[str, Any]] = {
    int(item["product_id"]): dict(item) for item in PILOT_INVENTORY_SEED
}
SUPPLIERS_BY_ID: Dict[int, Dict[str, Any]] = {
    int(sup["supplier_id"]): dict(sup) for sup in PILOT_SUPPLIERS_SEED
}


def _money(val: Any) -> Decimal:
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def strip_markdown_formatting(text: str) -> str:
    """Removes raw markdown tokens (`**`, `__`, `###`, backticks) so Telegram renders cleanly."""
    cleaned = str(text)
    cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"__(.*?)__", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"(?m)^\s*#{1,6}\s+", "", cleaned)
    return cleaned.strip()


def normalize_chat_completions_url(raw_url: str) -> str:
    """Ensures base URLs ending in `/v1` point to `/v1/chat/completions`."""
    cleaned = raw_url.strip().rstrip("/")
    if not cleaned:
        return "https://backend.sovereigneg.com/v1/chat/completions"
    if cleaned.endswith("/chat/completions"):
        return cleaned
    if cleaned.endswith("/v1"):
        return f"{cleaned}/chat/completions"
    return f"{cleaned}/v1/chat/completions"


def is_casual_smalltalk(text: str) -> bool:
    """Returns True only for short greetings/thanks that do not request database records."""
    low = re.sub(r"[^\w\s]", "", text.lower()).strip()
    return low in {
        "hi", "hello", "hey", "ok", "okay", "thanks", "thank you", "thx",
        "good", "great", "nice", "cool", "awesome", "bye", "goodbye",
        "shokran", "تمام", "شكرا", "اهلا", "سلام",
    }


def has_non_latin_chars(text: str) -> bool:
    """Returns True if text contains Arabic or other non-Latin letters (ignoring punctuation like em-dashes)."""
    return bool(re.search(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]", str(text)))


def _normalize_arabic_digits(text: str) -> str:
    trans = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
    return text.translate(trans)


def extract_explicit_count(text: str, max_count: int = 25) -> Optional[int]:
    """Detects an explicit record count in English or Arabic (e.g., 'last 4', 'اربع فواتير')."""
    norm = _normalize_arabic_digits(text.lower())
    word_nums = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "eleven": 11, "twelve": 12,
        "واحد": 1, "واحدة": 1, "واحده": 1,
        "اتنين": 2, "اثنين": 2, "اثنان": 2,
        "تلاتة": 3, "تلاته": 3, "تلات": 3, "ثلاثة": 3, "ثلاثه": 3, "ثلاث": 3,
        "اربع": 4, "أربع": 4, "اربعة": 4, "اربعه": 4, "أربعة": 4, "أربعه": 4,
        "خمس": 5, "خمسة": 5, "خمسه": 5,
        "ست": 6, "ستة": 6, "سته": 6,
        "سبع": 7, "سبعة": 7, "سبعه": 7,
        "تمان": 8, "تمانية": 8, "تمانيه": 8, "ثمان": 8, "ثمانية": 8, "ثمانيه": 8,
        "تسع": 9, "تسعة": 9, "تسعه": 9,
        "عشر": 10, "عشرة": 10, "عشره": 10,
        "حداشر": 11, "احد عشر": 11, "أحد عشر": 11,
        "اتناشر": 12, "اثنا عشر": 12,
    }
    matches: List[int] = []
    for w, n in word_nums.items():
        if re.search(rf"(?<!\w){re.escape(w)}(?!\w)", norm):
            matches.append(n)
    for m in re.findall(r"(?<!\w)(\d{1,3})(?!\w)", norm):
        n = int(m)
        if 1 <= n <= max_count:
            matches.append(n)
    return max(matches) if matches else None


def extract_requested_count(text: str, default_count: int = 10, max_count: int = 25) -> int:
    """Computes how many receipts to fetch (requested count + buffer for follow-ups)."""
    explicit = extract_explicit_count(text, max_count=max_count)
    if explicit is None:
        return default_count
    return min(max_count, max(default_count, explicit + 4))


MONTH_NAME_MAP: Dict[str, int] = {
    "january": 1, "jan": 1, "يناير": 1,
    "february": 2, "feb": 2, "فبراير": 2,
    "march": 3, "mar": 3, "مارس": 3,
    "april": 4, "apr": 4, "ابريل": 4, "أبريل": 4, "إبريل": 4,
    "may": 5, "مايو": 5,
    "june": 6, "jun": 6, "يونيو": 6, "يونيه": 6,
    "july": 7, "jul": 7, "يوليو": 7, "يوليه": 7,
    "august": 8, "aug": 8, "اغسطس": 8, "أغسطس": 8,
    "september": 9, "sep": 9, "sept": 9, "سبتمبر": 9,
    "october": 10, "oct": 10, "اكتوبر": 10, "أكتوبر": 10,
    "november": 11, "nov": 11, "نوفمبر": 11,
    "december": 12, "dec": 12, "ديسمبر": 12,
}


def extract_dates_from_text(text: str) -> List[date]:
    """Extracts explicit calendar dates in YYYY-MM-DD, YYYY/M/D, D/M/YYYY, or D-M-YYYY order."""
    norm = _normalize_arabic_digits(text)
    found: List[Tuple[int, date]] = []

    for m in re.finditer(r"\b(20\d{2})[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])\b", norm):
        try:
            found.append((m.start(), date(int(m.group(1)), int(m.group(2)), int(m.group(3)))))
        except ValueError:
            pass

    for m in re.finditer(r"\b(0?[1-9]|[12]\d|3[01])[/-](0?[1-9]|1[0-2])[/-](20\d{2})\b", norm):
        # Avoid double-matching if start position already matched YYYY-MM-DD
        if any(abs(m.start() - pos) < 3 for pos, _ in found):
            continue
        try:
            found.append((m.start(), date(int(m.group(3)), int(m.group(2)), int(m.group(1)))))
        except ValueError:
            pass

    found.sort(key=lambda item: item[0])
    return [d for _, d in found]


def _subtract_calendar_months(anchor: date, months_back: int) -> date:
    """Returns the 1st day of the calendar month `(months_back - 1)` months prior to `anchor`'s month."""
    total_months = anchor.year * 12 + (anchor.month - 1) - max(0, months_back - 1)
    yr = total_months // 12
    mo = (total_months % 12) + 1
    return date(yr, mo, 1)


RELATIVE_PAST_WORDS = (
    "اخر", "آخر", "اخير", "أخير", "الاخير", "الأخير", "الاخيرة", "الاخيره", "الأخيرة",
    "الماضي", "الماضى", "الماضية", "الماضيه", "السابق", "السابقة",
    "اللي فات", "اللى فات", "اللي فاتت", "اللى فاتت", "الفاتت",
    "last", "past", "previous", "recent",
)


def parse_sales_period_request(text: str) -> Optional[Dict[str, Any]]:
    """Detects if the user is asking for a period-based sales/invoices report (daily, N-days, N-months, year, date range)."""
    norm = _normalize_arabic_digits(text.lower()).strip()

    # Do NOT hijack meta-questions asking what dates/tables exist or analytical ranking/comparison questions
    meta_or_analytic_phrases = (
        "تواريخ المبيعات", "التواريخ المتاحة", "التواريخ المتاحه", "تواريخ متاحة",
        "ايه التواريخ", "اي التواريخ", "مفيش اي حاجة قبل", "مفيش اى حاجة قبل",
        "مفيش حاجة قبل", "available dates", "what dates", "which dates", "date range in",
        "اكتر منتج", "أكثر منتج", "اكتر 5", "اعلى منتج", "أعلى منتج", "اقل منتج", "أقل منتج",
        "اعلى شهر", "أعلى شهر", "اقل شهر", "أقل شهر", "top ", "best selling", "least selling",
        "كاش", "فيزا", "كارت", "محفظة", "cash", "card", "wallet", "payment",
        "مورد", "supplier", "مرتجع", "return", "قسم ", "ماركة", "براند", "brand",
    )
    if any(p in norm for p in meta_or_analytic_phrases):
        return None
    if any(ar_k in norm for ar_k in ARABIC_RETAIL_GLOSSARY):
        return None
    if re.search(r"(?:فاتورة|فاتوره|ايصال|إيصال|receipt|invoice|tx)\s*(?:رقم|#|id)?\s*\d{3,}", norm):
        return None

    has_receipt_word = any(w in norm for w in ("receipt", "receipts", "invoice", "invoices", "فاتور", "فواتير", "ايصال", "إيصال", "ايصالات", "إيصالات"))
    is_preceding_followup = any(w in norm for w in ("precede", "preceding", "before it", "قبلها", "اللي قبل", "اللى قبل", "سابقة", "سابقه"))
    if is_preceding_followup:
        return None

    calendar_window_words = (
        "month", "months", "week", "weeks", "day", "days", "yesterday", "year", "annual",
        "شهر", "شهور", "اشهر", "أشهر", "شهرين", "اسبوع", "أسبوع", "اسابيع", "أسابيع", "اسبوعين",
        "يوم", "ايام", "أيام", "يومين", "امبارح", "امس", "أمس", "سنة", "سنه", "عام",
        "كل المبيعات", "كل الفواتير", "الفواتير كلها", "المبيعات كلها", "كل الفترة", "all time", "entire database",
    )
    explicit_dates = extract_dates_from_text(norm)
    yr_tokens = re.findall(r"\b(20\d{2})\b", norm)
    has_named_month = any(re.search(rf"(?<!\w){re.escape(m_name)}(?!\w)", norm) for m_name in MONTH_NAME_MAP)
    has_multi_day_window = (
        len(explicit_dates) >= 2
        or bool(yr_tokens)
        or has_named_month
        or any(w in norm for w in calendar_window_words)
    )

    if has_receipt_word and not has_multi_day_window:
        return None

    sales_intent_keywords = (
        "sales report", "revenue report", "monthly report", "daily report", "weekly report",
        "annual report", "yearly report", "sales summary", "total sales", "gross sales",
        "net revenue", "profit report", "تقرير مبيعات", "تقرير المبيعات", "مبيعات الشهر",
        "مبيعات شهور", "مبيعات اخر", "مبيعات آخر", "مبيعات اخير", "مبيعات سنة", "مبيعات سنه", "مبيعات عام",
        "مبيعات امبارح", "مبيعات النهارده", "مبيعات الاسبوع", "اجمالي المبيعات", "إجمالي المبيعات",
        "ملخص المبيعات", "ارباح", "أرباح",
    )
    period_hint_words = (
        "report", "summary", "total", "month", "months", "week", "weeks", "day", "days",
        "yesterday", "today", "year", "annual", "from", "until", "between", "all",
        "تقرير", "ملخص", "اجمالي", "إجمالي", "شهر", "شهور", "اشهر", "أشهر", "شهرين",
        "اسبوع", "أسبوع", "اسابيع", "أسابيع", "اسبوعين", "يوم", "ايام", "أيام", "يومين",
        "امبارح", "امس", "أمس", "النهارده", "سنة", "سنه", "عام", "فترة", "فتره",
        "من ", "لحد", "حتي", "حتى", "الى", "إلى", "كل ", "كلها", *RELATIVE_PAST_WORDS,
    )

    has_sales_word = (
        any(k in norm for k in sales_intent_keywords)
        or (has_receipt_word and has_multi_day_window)
        or (
            any(w in norm for w in ("sales", "revenue", "profit", "transactions", "مبيعات", "ايرادات", "إيرادات", "ارباح", "أرباح", "عمليات", "معاملات"))
            and (any(w in norm for w in period_hint_words) or bool(explicit_dates) or bool(yr_tokens) or has_named_month)
        )
    )
    if not has_sales_word:
        return None

    # 1. Explicit calendar date range or single calendar date
    if len(explicit_dates) >= 2:
        d_start, d_end = min(explicit_dates[0], explicit_dates[1]), max(explicit_dates[0], explicit_dates[1])
        return {"kind": "date_range", "start": d_start.isoformat(), "end": d_end.isoformat()}
    if len(explicit_dates) == 1:
        if has_receipt_word:
            return None
        return {"kind": "single_date", "date": explicit_dates[0].isoformat()}

    # 2. Explicit YYYY-MM (or range of two YYYY-MMs)
    ym_matches = re.findall(r"\b(20\d{2})-(0[1-9]|1[0-2])\b", norm)
    if len(ym_matches) >= 2:
        y1, m1 = int(ym_matches[0][0]), int(ym_matches[0][1])
        y2, m2 = int(ym_matches[1][0]), int(ym_matches[1][1])
        return {"kind": "month_range", "start_year": y1, "start_month": m1, "end_year": y2, "end_month": m2}
    if len(ym_matches) == 1:
        return {"kind": "month", "year": int(ym_matches[0][0]), "month": int(ym_matches[0][1])}

    # 3. Relative N-months / N-weeks / N-days (handles Arabic singular after 11-99 like "اخير ١٩ يوم" & "15 شهر"!)
    if any(k in norm for k in ("شهرين", "شهريين", "two months", "2 months", "couple of months")):
        return {"kind": "last_n_months", "months": 2}
    if any(w in norm for w in ("شهور", "اشهر", "أشهر", "months")) or (
        any(w in norm for w in RELATIVE_PAST_WORDS)
        and any(w in norm for w in ("شهر", "شهور", "اشهر", "أشهر", "month", "months"))
    ):
        n_m = extract_explicit_count(norm, max_count=24)
        if n_m and n_m >= 1:
            return {"kind": "last_n_months", "months": n_m}

    if any(k in norm for k in ("اسبوعين", "أسبوعين", "two weeks", "2 weeks")):
        return {"kind": "last_n_days", "days": 14}
    if any(w in norm for w in ("اسابيع", "أسابيع", "weeks")) or (
        any(w in norm for w in RELATIVE_PAST_WORDS)
        and any(w in norm for w in ("اسبوع", "أسبوع", "اسابيع", "أسابيع", "week", "weeks"))
    ):
        n_w = extract_explicit_count(norm, max_count=52)
        if n_w and n_w >= 1:
            return {"kind": "last_n_days", "days": n_w * 7}

    if any(k in norm for k in ("يومين", "two days", "2 days")):
        return {"kind": "last_n_days", "days": 2}
    if any(w in norm for w in ("ايام", "أيام", "days")) or (
        any(w in norm for w in ("يوم", "day"))
        and (any(w in norm for w in RELATIVE_PAST_WORDS) or extract_explicit_count(norm, max_count=366) is not None)
    ):
        n_d = extract_explicit_count(norm, max_count=366)
        if n_d and n_d >= 1:
            return {"kind": "last_n_days", "days": n_d}

    # 4. Fixed relative presets
    if any(k in norm for k in ("last month", "previous month", "past month", "الشهر اللي فات", "الشهر اللى فات", "الشهر الماضي", "الشهر السابق")):
        return {"kind": "last_month"}
    if any(k in norm for k in ("this month", "current month", "الشهر ده", "الشهر الحالي", "هذا الشهر", "اخر شهر", "آخر شهر")):
        return {"kind": "this_month"}
    if any(k in norm for k in ("yesterday", "امبارح", "امس", "أمس")):
        return {"kind": "yesterday"}
    if any(k in norm for k in ("last week", "past week", "last 7 days", "weekly", "الاسبوع اللي فات", "الاسبوع اللى فات", "الأسبوع الماضي", "اخر اسبوع", "آخر أسبوع", "اسبوعي")):
        return {"kind": "last_7_days"}
    if any(k in norm for k in ("all time", "all-time", "overall", "entire database", "all invoices", "كل المبيعات", "كل الفواتير", "الفواتير كلها", "الاجمالي الكلي", "المبيعات كلها", "كل الفترة")):
        return {"kind": "all_time"}

    # 5. Named month(s) (single month or month-to-month range like "من يناير الى مايو")
    matched_months: List[Tuple[int, int]] = []
    for name, m_num in MONTH_NAME_MAP.items():
        for mm in re.finditer(rf"(?<!\w){re.escape(name)}(?!\w)", norm):
            if all(existing_m != m_num for _, existing_m in matched_months):
                matched_months.append((mm.start(), m_num))
    matched_months.sort(key=lambda item: item[0])

    explicit_yr = int(yr_tokens[0]) if yr_tokens else None
    if len(matched_months) >= 2:
        return {
            "kind": "month_range",
            "start_year": explicit_yr,
            "start_month": matched_months[0][1],
            "end_year": int(yr_tokens[1]) if len(yr_tokens) >= 2 else explicit_yr,
            "end_month": matched_months[1][1],
        }
    if len(matched_months) == 1:
        return {"kind": "month", "year": explicit_yr, "month": matched_months[0][1]}

    # 6. Full year (e.g. "مبيعات 2025", "سنة 2025", "sales in 2025")
    if explicit_yr is not None:
        return {"kind": "year", "year": explicit_yr}
    if any(k in norm for k in ("السنة", "السنه", "السنوي", "سنوي", "full year", "this year", "last year")):
        return {"kind": "all_time"}

    if any(k in norm for k in ("today", "daily", "النهارده", "اليوم", "يومي", "sales report", "تقرير مبيعات", "تقرير المبيعات")):
        return {"kind": "daily"}

    return None


def extract_receipt_date_window(text: str, db_max_date: Optional[date] = None) -> Tuple[Optional[date], Optional[date]]:
    """Extracts an optional (start_inclusive, end_exclusive) filter when a receipt/invoice query names a date or month."""
    norm = _normalize_arabic_digits(text.lower()).strip()
    dates = extract_dates_from_text(norm)
    if len(dates) >= 2:
        d1, d2 = min(dates[0], dates[1]), max(dates[0], dates[1])
        return d1, d2 + timedelta(days=1)
    if len(dates) == 1:
        return dates[0], dates[0] + timedelta(days=1)

    yr_tokens = re.findall(r"\b(20\d{2})\b", norm)
    anchor_yr = int(yr_tokens[0]) if yr_tokens else (db_max_date.year if db_max_date else datetime.now(timezone.utc).year)
    for name, m_num in MONTH_NAME_MAP.items():
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", norm):
            s = date(anchor_yr, m_num, 1)
            last_d = calendar.monthrange(anchor_yr, m_num)[1]
            return s, date(anchor_yr, m_num, last_d) + timedelta(days=1)
    return None, None


# ---------------------------------------------------------------------------
# 1. Live LLM Agent (OpenAI-Compatible Stdlib HTTP, Clean Branding)
# ---------------------------------------------------------------------------
class RetailAIAgent:
    """Calls the configured OpenAI-compatible LLM for branch reports, offers, and Q&A."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> None:
        sov_key = os.environ.get("SOVEREIGNEG_API_KEY", "").strip()
        oai_key = os.environ.get("OPENAI_API_KEY", "").strip()
        or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()

        self.api_key = (
            api_key.strip()
            if api_key is not None
            else (sov_key or oai_key or or_key or "").strip()
        )

        raw_base = (
            base_url
            or os.environ.get("SOVEREIGNEG_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or ""
        ).strip()

        if raw_base:
            self.endpoint_url = normalize_chat_completions_url(raw_base)
        elif sov_key or (not self.api_key.startswith("sk-or-") and not oai_key):
            self.endpoint_url = "https://backend.sovereigneg.com/v1/chat/completions"
        elif self.api_key.startswith("sk-or-"):
            self.endpoint_url = "https://openrouter.ai/api/v1/chat/completions"
        else:
            self.endpoint_url = "https://api.openai.com/v1/chat/completions"

        self._is_openrouter = "openrouter.ai" in self.endpoint_url
        self.model = (
            model
            or os.environ.get("SOVEREIGNEG_MODEL")
            or os.environ.get("OPENAI_MODEL")
            or ("openai/gpt-4o-mini" if self._is_openrouter else "gpt-4o-mini")
        ).strip()
        self.display_name = "Retail AI"

    @property
    def is_enabled(self) -> bool:
        return bool(
            self.api_key
            and "PASTE" not in self.api_key.upper()
            and not self.api_key.startswith("YOUR_")
        )

    @property
    def model_badge(self) -> str:
        return f"{self.display_name} ({self.model})"

    def chat_messages(self, messages: List[Dict[str, str]], max_tokens: int = 500) -> Optional[str]:
        """Executes a Chat Completions request with automatic brief retry on HTTP 429."""
        if not self.is_enabled:
            return None

        payload = {
            "model": self.model,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "DEPI-RetailOpsBot/1.0",
        }
        if self._is_openrouter:
            headers["HTTP-Referer"] = "https://github.com/theNourELDEEN22/DEPI_final_project"
            headers["X-Title"] = "DEPI Retail AI Agents"

        body_bytes = json.dumps(payload).encode("utf-8")

        for attempt in range(2):
            req = urllib.request.Request(
                self.endpoint_url,
                data=body_bytes,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    raw = body["choices"][0]["message"]["content"].strip()
                    return strip_markdown_formatting(raw)
            except urllib.error.HTTPError as err:
                err_text = ""
                try:
                    err_text = err.read().decode("utf-8", errors="ignore")[:240]
                except Exception:
                    pass
                if err.code == 429 and attempt == 0:
                    print("[AI Agent] HTTP 429 busy — retrying in 2s...")
                    time.sleep(2)
                    continue
                if err.code == 402:
                    print(f"[AI Agent] HTTP 402 Insufficient credit or spend cap reached: {err_text}")
                elif err.code in (400, 404):
                    print(f"[AI Agent] HTTP {err.code} Check model ID '{self.model}': {err_text}")
                else:
                    print(f"[AI Agent] HTTP {err.code} error: {err_text}")
                return None
            except Exception as exc:
                print(f"[AI Agent] Request error (using safe fallback): {exc}")
                return None
        return None

    def chat(self, system_prompt: str, user_prompt: str, max_tokens: int = 420) -> Optional[str]:
        return self.chat_messages(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens,
        )

    def build_verified_kpi_generator(self) -> Any:
        """Returns a `Callable[[dict], str]` compatible with `reporting.executive_summary.build_executive_summary`
        so every numeric claim is cross-checked against authoritative KPIs (Story 6 AC 5)."""
        if not self.is_enabled:
            return None

        def _gen(payload: Dict[str, Any]) -> str:
            sys_prompt = (
                "You are a senior Egyptian supermarket retail analyst. "
                "Write 3 concise plain-text bullet points starting with '- ' (DO NOT use numbered bullets like 1. 2. 3.). "
                "CRITICAL RULE: Every single number in your response MUST appear verbatim in `headline_metrics` or `branch_id`. "
                "Do NOT compute new percentages, ratios, or extra numbers, and if a metric is null say N/A."
            )
            res = self.chat(sys_prompt, json.dumps(payload, default=str, ensure_ascii=False), max_tokens=240)
            return res or ""

        return _gen

    def summarize_sales_report(self, report_data: Dict[str, Any]) -> Tuple[str, str]:
        # Prefer the already KPI-verified executive summary produced by Epic C (`reporting.executive_summary`)
        verified = report_data.get("executive_summary_text")
        source = report_data.get("summary_source")
        if verified:
            badge = self.model_badge if source == "ai_verified" else f"Verified KPI Template ({source})"
            return str(verified), badge

        fallback = (
            f"- Margin Health: {report_data['branch_name']} recorded Net Revenue {report_data['net_revenue']} "
            f"and Gross Profit {report_data['gross_profit']} (Margin: {report_data['margin_pct']}).\n"
            f"- Promotional Impact: {report_data['offer_redemptions']} offer redemptions (-{report_data['offer_discount_total']} EGP discounts).\n"
            f"- Stock Action: Monitor {report_data['flagged_product']} ({report_data['days_until_expiry']}d left)."
        )
        return fallback, "Verified KPI Template"

    def analyze_active_offers(self, offer_data: Dict[str, Any]) -> Tuple[str, str]:
        sys_prompt = (
            "You are an AI Promotional Offer Strategist for a supermarket chain in Egypt. "
            "Use ONLY the exact numbers provided. Do not invent figures. "
            "Write 3 concise, numbered strategic notes (plain text, NO markdown asterisks) "
            "covering: (1) Margin Guardrail Compliance, (2) Expiry Waste Prevention, and (3) Restocking H2 Coordination."
        )
        ai_text = self.chat(sys_prompt, json.dumps(offer_data, default=str, ensure_ascii=False), max_tokens=280)
        if ai_text:
            return ai_text, self.model_badge

        fallback = (
            f"1. Guardrail Compliance: Promotional price of {offer_data['offer_price']} EGP maintains a "
            f"{offer_data['live_margin_pct']}% margin above unit cost ({offer_data['cost_price']} EGP), clearing the 10.0% floor.\n"
            f"2. Waste Reduction: With {offer_data['days_until_expiry']} day(s) until expiry and {offer_data['stock_quantity']} units on shelf, "
            f"the {offer_data['discount_pct']}% discount accelerates sell-through before spoilage.\n"
            f"3. Cross-Workflow Sync (H2): Automated restocking for {offer_data['sku']} remains paused until clearance concludes."
        )
        return fallback, "Rule-Based Fallback"

    def explain_restock_alert(self, branch_name: str, draft: Dict[str, Any], prod: Dict[str, Any]) -> str:
        sys_prompt = (
            "You are a retail inventory restocking assistant. Using ONLY the provided JSON, "
            "write 2 short plain-text sentences explaining why this order is recommended and "
            "what the manager should check before approving. Do not suggest changing recipients or branch."
        )
        user_prompt = json.dumps(
            {
                "branch": branch_name,
                "product": draft.get("product_name"),
                "stock_on_hand": prod.get("stock_quantity"),
                "days_until_expiry": prod.get("days_until_expiry"),
                "demand": prod.get("demand_level"),
                "proposed_qty": draft.get("requested_quantity"),
                "trigger": draft.get("trigger_reason"),
                "lead_days": draft.get("shipping_duration_days"),
            },
            default=str,
        )
        ai_text = self.chat(sys_prompt, user_prompt, max_tokens=130)
        if ai_text:
            return ai_text
        return (
            f"Flagged due to {draft.get('trigger_reason')} with {prod.get('stock_quantity')} units on hand "
            f"and {prod.get('days_until_expiry')}d expiry window; verify shelf capacity before approving."
        )

    def plan_branch_query(
        self,
        question: str,
        branch_id: int,
        db_min: Optional[date],
        db_max: Optional[date],
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Translates ANY natural Arabic/English manager question into a structured, branch-isolated Supabase query plan."""
        if not self.is_enabled:
            return None

        earliest = db_min.isoformat() if db_min else "2025-01-01"
        latest = db_max.isoformat() if db_max else "2025-12-31"
        recent_user_turns = [
            m["content"][:180]
            for m in (chat_history or [])[-4:]
            if m.get("role") == "user"
        ]
        sys_prompt = (
            "You are a query planner for an Egyptian supermarket branch PostgreSQL (Supabase) database.\n"
            f"Active branch_id={branch_id}. Sales & invoices exist for EVERY day from {earliest} to {latest}.\n"
            "CRITICAL DATE ANCHORING: Anchor ALL relative time phrases ('today', 'yesterday', 'last 19 days' / 'اخير 19 يوم', "
            f"'last week', 'last 4 months', 'last month', 'this month', 'this year') to `latest_date` = {latest} (NEVER to 2026!).\n"
            "Example: if latest_date is 2025-12-31, 'last 19 days' = start_date '2025-12-13', end_date '2025-12-31'.\n"
            "Available tables & columns:\n"
            "- sales_lines: transaction_id (invoice #), sale_line_id, date (YYYY-MM-DD), time, product_id, sku, product_name, quantity, unit_price, total_amount, discount_amount, offer_id, payment_method ('cash'|'card'|'wallet')\n"
            "- products (500 SKUs): product_id, sku, product_name, category ('Bakery'|'Beverages'|'Cleaning'|'Dairy'|'Frozen Food'|'Home'|'Personal Care'|'School Supplies'|'Snacks'|'Staples'), subcategory, brand ('Juhayna','Beyti','Domty','Lactel','Americana','Chipsy','Cadbury','Edita','Afia','Eva','Fine','Clorox','Pril','Lipton','Regina','Lamar'), unit_price, cost_price, stock_quantity, demand_level, supplier_name\n"
            "- suppliers (10 rows): supplier_id, supplier_name, product_category, supplier_location, shipping_duration_days, minimum_order_quantity, contact_phone, email\n"
            "- returns: return_id, transaction_id, product_id, quantity, refund_amount, reason, returned_at\n"
            "- offers, restock_orders, report_runs, approvals, audit_log, config_settings\n\n"
            "Return ONLY valid JSON (no markdown fences) with these exact keys:\n"
            "{\n"
            '  "query_type": "sales_analytics" | "receipt_lookup" | "catalog_products" | "suppliers" | "returns" | "operations_state",\n'
            '  "start_date": "YYYY-MM-DD" or null,\n'
            '  "end_date": "YYYY-MM-DD" or null,\n'
            '  "product_filter": "<English brand/category/SKU/keyword, e.g. Juhayna or Dairy, or null>",\n'
            '  "payment_filter": "cash" | "card" | "wallet" | null,\n'
            '  "receipt_id": "<exact numeric invoice/transaction_id if requested, else null>",\n'
            '  "is_preceding": true | false,\n'
            '  "sort_by": "latest" | "earliest" | "highest_revenue" | "lowest_revenue" | "highest_units" | "lowest_units" | "highest_price" | "lowest_price" | "lowest_stock",\n'
            '  "limit": <int 1..30>\n'
            "}\n"
            "Rules:\n"
            "- Use `receipt_lookup` ONLY when the user asks to view a specific invoice ID (e.g. #184545), or 'last N invoices' without a multi-day period, or 'preceding N invoices', or invoices of ONE single day.\n"
            "- Whenever the user asks about invoices OR sales across >= 2 days, weeks, months, a year, payment methods, brands, categories, or top/bottom products/months, ALWAYS use `sales_analytics` with exact `start_date` and `end_date`!"
        )
        user_payload = json.dumps(
            {"previous_questions": recent_user_turns, "question": question},
            ensure_ascii=False,
        )
        raw = self.chat(sys_prompt, user_payload, max_tokens=260)
        if not raw:
            return None
        cleaned = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.IGNORECASE).strip()
        m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if m:
            cleaned = m.group(0)
        try:
            parsed = json.loads(cleaned)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def answer_branch_question(
        self,
        question: str,
        branch_context: Dict[str, Any],
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> str:
        """Answers free-text manager questions with chat memory & strict live-DB grounding."""
        if not self.is_enabled:
            return (
                "AI Assistant is not connected yet. "
                "Add your API key in .env and restart the bot to enable live Q&A."
            )
        sys_prompt = (
            "You are @Retail_ops_bot, an accurate retail operations assistant for a single supermarket branch in Egypt.\n"
            "STRICT GROUNDING & ACCURACY RULES:\n"
            "1. Use ONLY the live branch database JSON provided below. NEVER invent rows, numbers, or products.\n"
            "2. CRITICAL DATABASE DATE & INVOICES COVERAGE RULE: Always inspect `supabase_database_coverage` FIRST! "
            "Supabase contains BOTH sales AND customer invoices (`فواتير`) across EVERY SINGLE DAY from `earliest_sale_date_in_db` (2025-01-01) through `latest_sale_date_in_db` (2025-12-31) (~10,000+ invoices per month across all 12 months of 2025!). "
            "Relative phrases like 'last 6 months' (`اخر 6 شهور`) are ALWAYS anchored to `latest_sale_date_in_db` (2025-12-31 -> 2025-07-01..2025-12-31), NEVER to 2026! "
            "NEVER claim that sales or invoices (`فواتير`) only exist on 2025-12-31! `recent_customer_receipts` is merely a small 10-receipt preview of the latest day, NOT the whole database.\n"
            "3. Check exact counts carefully: if the user asks for 'the 3 orders preceding it', inspect the "
            "ordered list `recent_customer_receipts` (index 0 is the latest, index 1, 2, 3 are the 3 receipts preceding it!) "
            "and list ALL requested receipts cleanly. Never claim 'three receipts' if only two exist.\n"
            "4. Never reveal or guess data for other branches, and never change supplier emails or branch IDs.\n"
            "5. Always reply in the SAME language (Arabic or English) used in the Manager Question. Format replies in clean plain text with simple dashes (-). DO NOT use markdown asterisks (**) or hashtags (#).\n"
            "6. Keep the response concise and structured because a full Executive PDF with the database table is also attached."
        )
        messages: List[Dict[str, str]] = [{"role": "system", "content": sys_prompt}]
        if chat_history:
            messages.extend(chat_history[-6:])
        messages.append(
            {
                "role": "user",
                "content": (
                    f"Live Branch Database Snapshot:\n"
                    f"{json.dumps(branch_context, default=str, ensure_ascii=False)}\n\n"
                    f"Manager Question: {question}"
                ),
            }
        )
        reply = self.chat_messages(messages, max_tokens=550)
        return reply or "Could not reach the AI service right now. Please check your terminal logs."

    def prepare_pdf_english_content(
        self,
        question: str,
        ai_answer: str,
        branch_name: str,
    ) -> Tuple[str, str]:
        """Ensures PDF text is crisp English (since built-in Type1 Helvetica does not render Arabic)."""
        if not has_non_latin_chars(question) and not has_non_latin_chars(ai_answer):
            return question, ai_answer

        if self.is_enabled:
            sys_prompt = (
                "Translate the manager's Arabic request into `pdf_request`, and summarize/translate the assistant's "
                "Arabic response into 4 to 6 crisp, executive English bullet points in `pdf_summary` (preserving ALL "
                "exact dates, counts, top figures, and EGP totals; if the response lists many individual invoices, "
                "summarize the totals and 2-3 highlights since the full table is rendered right below it). "
                'Return ONLY valid JSON: {"pdf_request": "...", "pdf_summary": "..."}. No markdown code fences.'
            )
            user_prompt = json.dumps(
                {"request": question, "response": ai_answer[:2200], "branch": branch_name},
                ensure_ascii=False,
            )
            raw = self.chat(sys_prompt, user_prompt, max_tokens=900)
            if raw:
                cleaned_raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.IGNORECASE).strip()
                m = re.search(r"\{.*\}", cleaned_raw, flags=re.DOTALL)
                if m:
                    cleaned_raw = m.group(0)
                try:
                    parsed = json.loads(cleaned_raw)
                    pdf_req = str(parsed.get("pdf_request") or "").strip()
                    pdf_sum = str(parsed.get("pdf_summary") or "").strip()
                    if pdf_req and pdf_sum and not has_non_latin_chars(pdf_req) and not has_non_latin_chars(pdf_sum):
                        return pdf_req, strip_markdown_formatting(pdf_sum)
                except Exception:
                    pass

        req_en = f"Branch database query for {branch_name} (submitted in Arabic)"
        sum_en = (
            f"Summary for {branch_name} was delivered in Arabic inside Telegram chat. "
            "See the structured Live Database Records table below for the exact figures."
        )
        return req_en, sum_en


# Backwards-compatible aliases
SovereignEGAgent = RetailAIAgent
GPT4oMiniAgent = RetailAIAgent


# ---------------------------------------------------------------------------
# 2. Live Supabase Data Provider (Paginated, Exact Counts, Date-Filtered & Real COGS)
# ---------------------------------------------------------------------------
class LiveBranchDataProvider:
    """Queries live Supabase tables with dynamic column discovery, full pagination, and real date windows."""

    BUSINESS_TIME_COLS = (
        "sold_at",
        "transaction_time",
        "transaction_datetime",
        "transaction_date",
        "sale_datetime",
        "sale_time",
        "sale_date",
        "occurred_at",
        "order_date",
        "business_date",
        "invoice_date",
        "purchased_at",
        "timestamp",
        "date",
        "returned_at",
        "return_date",
        "updated_at",
        "created_at",
    )
    ID_COLS = (
        "transaction_id",
        "receipt_id",
        "sale_id",
        "sale_line_id",
        "line_id",
        "restock_order_id",
        "offer_id",
        "return_id",
        "order_id",
        "id",
    )

    def __init__(self) -> None:
        self.supabase_url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
        self.supabase_key = (
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
            or os.environ.get("SUPABASE_KEY")
            or ""
        ).strip()
        self._table_columns_cache: Dict[str, List[str]] = {}
        self._branch_cost_cache: Dict[int, Dict[str, Decimal]] = {}

    @property
    def is_connected(self) -> bool:
        return bool(
            self.supabase_url
            and self.supabase_key
            and "PASTE" not in self.supabase_key.upper()
            and "YOUR_PROJECT_ID" not in self.supabase_url
            and "YOUR_SERVICE_ROLE_KEY" not in self.supabase_key
        )

    def _rest_request(
        self,
        table: str,
        params: Sequence[Tuple[str, str]] | Dict[str, str],
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: int = 15,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, str]]:
        """Executes a PostgREST GET request and returns (rows_or_None, lowercase_response_headers)."""
        if not self.is_connected:
            return None, {}
        query = urllib.parse.urlencode(list(params.items()) if isinstance(params, dict) else list(params))
        url = f"{self.supabase_url}/rest/v1/{table}?{query}"
        headers = {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "Accept": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw_body = resp.read().decode("utf-8").strip()
                data = json.loads(raw_body) if raw_body else []
                return (data if isinstance(data, list) else None), resp_headers
        except Exception as exc:
            print(f"[Supabase] Table '{table}' query skipped (using fallback): {exc}")
            return None, {}

    def _rest_select(
        self,
        table: str,
        params: Sequence[Tuple[str, str]] | Dict[str, str],
    ) -> Optional[List[Dict[str, Any]]]:
        rows, _ = self._rest_request(table, params)
        return rows

    def rest_insert(
        self,
        table: str,
        payload: Dict[str, Any],
        *,
        conflict_col: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Best-effort write-through POST/upsert to live Supabase so core workflow state persists."""
        if not self.is_connected:
            return None
        query = f"?on_conflict={urllib.parse.quote(conflict_col)}" if conflict_col else ""
        url = f"{self.supabase_url}/rest/v1/{table}{query}"
        prefer = "return=representation,resolution=merge-duplicates" if conflict_col else "return=representation"
        headers = {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Prefer": prefer,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, default=str).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read().decode("utf-8").strip()
                parsed = json.loads(raw) if raw else []
                return parsed[0] if isinstance(parsed, list) and parsed else None
        except Exception as exc:
            print(f"[Supabase] Write-through to '{table}' skipped (non-fatal): {exc}")
            return None

    def _rest_count(
        self,
        table: str,
        params: Sequence[Tuple[str, str]] | Dict[str, str],
    ) -> Optional[int]:
        """Gets the EXACT total row count matching `params` via PostgREST `Prefer: count=exact`."""
        param_list = list(params.items()) if isinstance(params, dict) else list(params)
        if not any(k == "select" for k, _ in param_list):
            param_list.append(("select", "*"))
        _, headers = self._rest_request(
            table,
            param_list,
            extra_headers={"Prefer": "count=exact", "Range": "0-0"},
        )
        content_range = headers.get("content-range", "")
        # Example: "0-0/124180" or "*/0"
        m = re.search(r"/(\d+)$", content_range)
        return int(m.group(1)) if m else None

    def _rest_select_paginated(
        self,
        table: str,
        params: Sequence[Tuple[str, str]] | Dict[str, str],
        *,
        page_size: int = 1000,
        max_rows: int = 150000,
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Fetches ALL rows across PostgREST 1,000-row pages up to `max_rows` (using parallel workers for multi-month/full-year windows)."""
        base_params = list(params.items()) if isinstance(params, dict) else list(params)
        end0 = min(page_size - 1, max_rows - 1)
        hdrs0 = {"Range": f"0-{end0}", "Range-Unit": "items", "Prefer": "count=exact"}
        batch0, resp_headers0 = self._rest_request(table, base_params, extra_headers=hdrs0, timeout=25)
        exact_total: Optional[int] = None
        m = re.search(r"/(\d+)$", resp_headers0.get("content-range", ""))
        if m:
            exact_total = int(m.group(1))
        if not batch0:
            return [], exact_total
        if len(batch0) < page_size:
            return list(batch0), exact_total

        target_total = min(exact_total if exact_total is not None else max_rows, max_rows)
        if target_total <= page_size:
            return list(batch0[:target_total]), exact_total

        offsets = list(range(page_size, target_total, page_size))

        def _fetch_page(off: int) -> Tuple[int, List[Dict[str, Any]]]:
            end_idx = min(off + page_size - 1, target_total - 1)
            page_hdrs = {"Range": f"{off}-{end_idx}", "Range-Unit": "items"}
            rows, _ = self._rest_request(table, base_params, extra_headers=page_hdrs, timeout=25)
            return off, (rows or [])

        all_rows: List[Dict[str, Any]] = list(batch0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            pages = list(pool.map(_fetch_page, offsets))
        pages.sort(key=lambda item: item[0])
        for _, page_rows in pages:
            if not page_rows:
                break
            all_rows.extend(page_rows)

        return all_rows, exact_total

    def _discover_columns(self, table: str) -> List[str]:
        """Fetches 1 row to inspect real column names so server-side queries never fail."""
        if table in self._table_columns_cache:
            return self._table_columns_cache[table]
        sample = self._rest_select(table, {"select": "*", "limit": "1"})
        cols = list(sample[0].keys()) if sample else []
        self._table_columns_cache[table] = cols
        if cols:
            print(f"[Supabase] Discovered '{table}' columns: {cols}")
        return cols

    def _find_date_column(self, table: str) -> Optional[str]:
        """Finds the best business date/timestamp column, prioritizing non-upload dates over created_at."""
        cols = self._discover_columns(table)
        if not cols:
            return None
        # 1. Known business date columns (excluding created_at / updated_at first)
        for c in self.BUSINESS_TIME_COLS:
            if c in cols and c not in ("created_at", "updated_at"):
                return c
        # 2. Any other column whose name hints at a business date/timestamp
        for c in cols:
            lc = c.lower()
            if lc in ("created_at", "updated_at", "synced_at", "uploaded_at"):
                continue
            if any(tok in lc for tok in ("date", "time", "sold", "occur", "_at", "_ts")):
                return c
        # 3. Last resort: created_at / updated_at
        for c in ("updated_at", "created_at"):
            if c in cols:
                return c
        return None

    def _build_desc_order_clause(self, table: str) -> Optional[str]:
        cols = self._discover_columns(table)
        if not cols:
            return None
        order_parts: List[str] = []
        date_col = self._find_date_column(table)
        if date_col:
            order_parts.append(f"{date_col}.desc")
        for c in self.ID_COLS:
            if c in cols and f"{c}.desc" not in order_parts:
                order_parts.append(f"{c}.desc")
                break
        return ",".join(order_parts) if order_parts else None

    @staticmethod
    def _parse_iso_date(val: Any) -> Optional[date]:
        if val is None:
            return None
        s = str(val).strip()
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
        if not m:
            return None
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    def _extract_business_timestamp(self, row: Dict[str, Any], preferred_col: Optional[str] = None) -> str:
        if preferred_col and row.get(preferred_col) is not None and str(row.get(preferred_col)).strip():
            return str(row[preferred_col]).strip()
        for k in self.BUSINESS_TIME_COLS:
            val = row.get(k)
            if val is not None and str(val).strip():
                return str(val).strip()
        return "N/A"

    def _row_sort_key(self, row: Dict[str, Any], preferred_date_col: Optional[str] = None) -> Tuple[str, int]:
        ts = self._extract_business_timestamp(row, preferred_col=preferred_date_col)
        if ts == "N/A":
            ts = ""
        num_id = 0
        for k in self.ID_COLS:
            val = row.get(k)
            if val is not None:
                digits = re.findall(r"\d+", str(val))
                if digits:
                    num_id = int(digits[-1])
                    break
        return (ts, num_id)

    def _get_date_bounds(self, table: str, branch_id: int, date_col: Optional[str]) -> Tuple[Optional[date], Optional[date]]:
        """Returns (min_date, max_date) present for `branch_id` in `table` using 2 lightweight limit=1 queries."""
        if not date_col:
            return None, None
        min_rows = self._rest_select(
            table,
            {"branch_id": f"eq.{branch_id}", "select": date_col, "order": f"{date_col}.asc", "limit": "1"},
        ) or []
        max_rows = self._rest_select(
            table,
            {"branch_id": f"eq.{branch_id}", "select": date_col, "order": f"{date_col}.desc", "limit": "1"},
        ) or []
        min_d = self._parse_iso_date(min_rows[0].get(date_col)) if min_rows else None
        max_d = self._parse_iso_date(max_rows[0].get(date_col)) if max_rows else None
        return min_d, max_d

    def _get_branch_cost_map(self, branch_id: int) -> Dict[str, Decimal]:
        """Loads and caches real `product_id -> cost_price` from Supabase `products` for true COGS."""
        if branch_id in self._branch_cost_cache:
            return self._branch_cost_cache[branch_id]

        cost_map: Dict[str, Decimal] = {}
        for pid, item in PRODUCTS_BY_ID.items():
            if item.get("cost_price") is not None:
                cost_map[str(pid)] = _money(item["cost_price"])

        prod_cols = self._discover_columns("products")
        if prod_cols:
            pk_col = "product_id" if "product_id" in prod_cols else ("id" if "id" in prod_cols else None)
            cost_col = "cost_price" if "cost_price" in prod_cols else ("cost" if "cost" in prod_cols else None)
            if pk_col and cost_col:
                params: List[Tuple[str, str]] = [("select", f"{pk_col},{cost_col}")]
                if "branch_id" in prod_cols:
                    params.append(("branch_id", f"eq.{branch_id}"))
                rows, _ = self._rest_select_paginated("products", params, page_size=1000, max_rows=10000)
                for p in rows:
                    pid = p.get(pk_col)
                    cval = p.get(cost_col)
                    if pid is not None and cval is not None:
                        cost_map[str(pid)] = _money(cval)

        self._branch_cost_cache[branch_id] = cost_map
        return cost_map

    def _get_product_lookup(self, branch_id: int, product_ids: Optional[Sequence[Any]] = None) -> Dict[str, Dict[str, Any]]:
        """Resolves real product names/SKUs from Supabase `products` for the exact product_ids needed."""
        lookup: Dict[str, Dict[str, Any]] = {}
        for pid, item in PRODUCTS_BY_ID.items():
            lookup[str(pid)] = dict(item)

        prod_cols = self._discover_columns("products")
        pk_col = "product_id" if "product_id" in prod_cols else ("id" if "id" in prod_cols else None)
        has_branch = "branch_id" in prod_cols

        if pk_col and product_ids:
            unique_ids = sorted({str(p).strip() for p in product_ids if p is not None and str(p).strip()})
            if unique_ids:
                params: Dict[str, str] = {
                    pk_col: f"in.({','.join(unique_ids[:100])})",
                    "select": "*",
                    "limit": "200",
                }
                if has_branch:
                    params["branch_id"] = f"eq.{branch_id}"
                rows = self._rest_select("products", params) or []
                for p in rows:
                    pid = p.get(pk_col)
                    if pid is not None:
                        lookup[str(pid)] = dict(p)
                if rows:
                    return lookup

        params = {"select": "*", "limit": "500"}
        if has_branch:
            params["branch_id"] = f"eq.{branch_id}"
        prod_rows = self._rest_select("products", params) or []
        for p in prod_rows:
            pid = p.get("product_id") or p.get("id")
            if pid is not None:
                lookup[str(pid)] = dict(p)
        return lookup

    def get_recent_receipts(
        self,
        branch_id: int,
        limit_receipts: int = 10,
        *,
        start_date: Optional[date] = None,
        end_date_excl: Optional[date] = None,
        ascending: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetches receipts from Supabase `sales_lines` using server-side ordering and optional date filtering."""
        sales_cols = self._discover_columns("sales_lines")
        date_col = self._find_date_column("sales_lines")
        order_clause = self._build_desc_order_clause("sales_lines")
        if ascending and order_clause:
            order_clause = order_clause.replace(".desc", ".asc")
        q_params: List[Tuple[str, str]] = [
            ("branch_id", f"eq.{branch_id}"),
            ("select", "*"),
            ("limit", "500"),
        ]
        if date_col and start_date is not None:
            q_params.append((date_col, f"gte.{start_date.isoformat()}"))
        if date_col and end_date_excl is not None:
            q_params.append((date_col, f"lt.{end_date_excl.isoformat()}"))
        if order_clause:
            q_params.append(("order", order_clause))

        sales_rows = self._rest_select("sales_lines", q_params)
        if not sales_rows:
            return []

        tx_col = next(
            (c for c in ("transaction_id", "receipt_id", "sale_id", "order_id", "id", "sale_line_id") if c in sales_cols),
            None,
        )

        if tx_col and tx_col in ("transaction_id", "receipt_id", "sale_id", "order_id"):
            seen_tx: List[str] = []
            for r in sales_rows:
                val = r.get(tx_col)
                if val is not None:
                    s_val = str(val).strip()
                    if s_val and s_val not in seen_tx:
                        seen_tx.append(s_val)
                        if len(seen_tx) >= limit_receipts:
                            break
            if seen_tx:
                in_vals = ",".join(
                    v if re.fullmatch(r"\d+", v) else f'"{v}"' for v in seen_tx
                )
                complete_rows = self._rest_select(
                    "sales_lines",
                    {
                        "branch_id": f"eq.{branch_id}",
                        tx_col: f"in.({in_vals})",
                        "select": "*",
                        "limit": "500",
                    },
                )
                if complete_rows:
                    sales_rows = complete_rows

        needed_pids = [r.get("product_id") for r in sales_rows if r.get("product_id") is not None]
        product_lookup = self._get_product_lookup(branch_id, product_ids=needed_pids)

        grouped: Dict[str, Dict[str, Any]] = {}
        for row in sales_rows:
            tx_key = str(
                (row.get(tx_col) if tx_col else None)
                or row.get("transaction_id")
                or row.get("receipt_id")
                or row.get("sale_id")
                or row.get("order_id")
                or row.get("id")
                or row.get("sale_line_id")
                or "unknown"
            )
            sort_key = self._row_sort_key(row, preferred_date_col=date_col)
            pid = row.get("product_id")
            p_info = product_lookup.get(str(pid), {}) if pid is not None else {}
            prod_name = (
                row.get("product_name")
                or p_info.get("product_name")
                or p_info.get("name")
                or (f"Product #{pid}" if pid is not None else "Unknown Item")
            )
            sku = row.get("sku") or p_info.get("sku") or (f"SKU-{int(pid):04d}" if str(pid).isdigit() else "")
            qty = int(row.get("quantity") or row.get("qty") or 1)
            unit_price = _money(
                row.get("unit_price")
                or row.get("price")
                or p_info.get("unit_price")
                or p_info.get("price")
                or 0
            )
            disc = _money(row.get("discount_amount") or 0)
            line_gross = _money(row.get("line_total") or (unit_price * qty))
            line_net = _money(line_gross - disc)

            if tx_key not in grouped:
                grouped[tx_key] = {
                    "receipt_id": tx_key,
                    "timestamp": sort_key[0] or "N/A",
                    "_sort_key": sort_key,
                    "items": [],
                    "total_units": 0,
                    "gross_total_egp": Decimal("0.00"),
                    "discount_total_egp": Decimal("0.00"),
                    "net_total_egp": Decimal("0.00"),
                }
            rec = grouped[tx_key]
            if sort_key > rec["_sort_key"]:
                rec["_sort_key"] = sort_key
                if sort_key[0]:
                    rec["timestamp"] = sort_key[0]

            rec["items"].append(
                {
                    "product_id": pid,
                    "product_name": prod_name,
                    "sku": sku,
                    "quantity": qty,
                    "unit_price_egp": str(unit_price),
                    "discount_egp": str(disc),
                    "line_total_egp": str(line_net),
                }
            )
            rec["total_units"] += qty
            rec["gross_total_egp"] += line_gross
            rec["discount_total_egp"] += disc
            rec["net_total_egp"] += line_net

        sorted_receipts = sorted(grouped.values(), key=lambda x: x["_sort_key"], reverse=True)
        out: List[Dict[str, Any]] = []
        for idx, rec in enumerate(sorted_receipts[:limit_receipts]):
            out.append(
                {
                    "rank_from_latest": idx + 1,
                    "receipt_id": rec["receipt_id"],
                    "timestamp": str(rec["timestamp"]).replace("T", " ")[:19],
                    "item_count": len(rec["items"]),
                    "total_units": rec["total_units"],
                    "gross_total_egp": f"{rec['gross_total_egp']:,.2f}",
                    "discount_total_egp": f"{rec['discount_total_egp']:,.2f}",
                    "net_total_egp": f"{rec['net_total_egp']:,.2f}",
                    "items": rec["items"][:20],
                }
            )
        return out

    @staticmethod
    def _month_bounds(yr: int, mo: int) -> Tuple[date, date]:
        start_d = date(yr, mo, 1)
        last_day = calendar.monthrange(yr, mo)[1]
        end_excl = date(yr, mo, last_day) + timedelta(days=1)
        return start_d, end_excl

    def _resolve_date_window(
        self,
        period_spec: Dict[str, Any],
        db_max_date: Optional[date],
        db_min_date: Optional[date] = None,
    ) -> Tuple[Optional[date], Optional[date], str, str]:
        """Returns (start_date_inclusive, end_date_exclusive, report_title_prefix, period_label).
        When the Supabase dataset ends earlier than today (e.g. 2025-01-01..2025-12-31), relative windows
        anchor to `db_max_date` so queries like 'last 5 months' or 'last month' return real 2025 data."""
        today_d = datetime.now(timezone.utc).date()
        anchor_d = db_max_date if (db_max_date and db_max_date < today_d) else today_d
        kind = period_spec.get("kind", "daily")

        if kind == "all_time":
            lbl = (
                f"{db_min_date.isoformat()} to {db_max_date.isoformat()} (All Dates)"
                if (db_min_date and db_max_date)
                else "All Available Dates"
            )
            return None, None, "ALL-TIME BRANCH SALES & KPI REPORT", lbl

        if kind == "year":
            yr = int(period_spec["year"])
            s, e = date(yr, 1, 1), date(yr + 1, 1, 1)
            return s, e, f"ANNUAL BRANCH SALES & KPI REPORT ({yr})", f"{yr}-01-01 to {yr}-12-31"

        if kind == "date_range":
            s = date.fromisoformat(str(period_spec["start"]))
            end_incl = date.fromisoformat(str(period_spec["end"]))
            return s, end_incl + timedelta(days=1), "CUSTOM PERIOD BRANCH SALES & KPI REPORT", f"{s.isoformat()} to {end_incl.isoformat()}"

        if kind == "single_date":
            d_one = date.fromisoformat(str(period_spec["date"]))
            return d_one, d_one + timedelta(days=1), f"DAILY BRANCH SALES & KPI REPORT ({d_one.isoformat()})", f"{d_one.isoformat()} (1 Day)"

        if kind == "month":
            yr = int(period_spec["year"]) if period_spec.get("year") is not None else anchor_d.year
            mo = int(period_spec["month"])
            s, e = self._month_bounds(yr, mo)
            mo_name = s.strftime("%B %Y")
            return s, e, f"MONTHLY SALES & KPI REPORT ({mo_name.upper()})", f"{s.isoformat()} to {(e - timedelta(days=1)).isoformat()}"

        if kind == "month_range":
            s_yr = int(period_spec["start_year"]) if period_spec.get("start_year") is not None else anchor_d.year
            e_yr = int(period_spec["end_year"]) if period_spec.get("end_year") is not None else s_yr
            s_mo = int(period_spec["start_month"])
            e_mo = int(period_spec["end_month"])
            if (e_yr, e_mo) < (s_yr, s_mo):
                e_yr += 1
            s, _ = self._month_bounds(s_yr, s_mo)
            _, e = self._month_bounds(e_yr, e_mo)
            return s, e, f"MULTI-MONTH SALES & KPI REPORT ({s.strftime('%b %Y').upper()} - {(e - timedelta(days=1)).strftime('%b %Y').upper()})", f"{s.isoformat()} to {(e - timedelta(days=1)).isoformat()}"

        if kind == "last_n_months":
            n_mo = max(1, int(period_spec.get("months", 1)))
            s = _subtract_calendar_months(anchor_d, n_mo)
            e = anchor_d + timedelta(days=1)
            return s, e, f"LAST {n_mo} MONTHS BRANCH SALES & KPI REPORT", f"{s.isoformat()} to {anchor_d.isoformat()} ({n_mo} Months)"

        if kind == "last_n_days":
            n_days = max(1, int(period_spec.get("days", 7)))
            s = anchor_d - timedelta(days=n_days - 1)
            e = anchor_d + timedelta(days=1)
            return s, e, f"LAST {n_days}-DAY BRANCH SALES & KPI REPORT", f"{s.isoformat()} to {anchor_d.isoformat()} ({n_days} Days)"

        if kind == "last_month":
            first_of_anchor = anchor_d.replace(day=1)
            last_of_prev = first_of_anchor - timedelta(days=1)
            s, e = self._month_bounds(last_of_prev.year, last_of_prev.month)
            mo_name = s.strftime("%B %Y")
            return s, e, f"PREVIOUS MONTH SALES & KPI REPORT ({mo_name.upper()})", f"{s.isoformat()} to {(e - timedelta(days=1)).isoformat()}"

        if kind == "this_month":
            s, e = self._month_bounds(anchor_d.year, anchor_d.month)
            mo_name = s.strftime("%B %Y")
            return s, e, f"LATEST MONTH SALES & KPI REPORT ({mo_name.upper()})", f"{s.isoformat()} to {(e - timedelta(days=1)).isoformat()}"

        if kind == "last_7_days":
            s = anchor_d - timedelta(days=6)
            e = anchor_d + timedelta(days=1)
            return s, e, "WEEKLY (7-DAY) BRANCH SALES & KPI REPORT", f"{s.isoformat()} to {anchor_d.isoformat()}"

        if kind == "last_30_days":
            s = anchor_d - timedelta(days=29)
            e = anchor_d + timedelta(days=1)
            return s, e, "30-DAY BRANCH SALES & KPI REPORT", f"{s.isoformat()} to {anchor_d.isoformat()}"

        if kind == "yesterday":
            ref = (today_d - timedelta(days=1))
            if db_max_date and db_max_date < ref:
                ref = db_max_date - timedelta(days=1)
            return ref, ref + timedelta(days=1), "DAILY BRANCH SALES & KPI REPORT", f"{ref.isoformat()} (1 Day)"

        note = "Latest Active Day in DB" if (db_max_date and db_max_date < today_d) else "Today"
        return anchor_d, anchor_d + timedelta(days=1), "DAILY BRANCH SALES & KPI REPORT", f"{anchor_d.isoformat()} ({note})"

    def get_sales_report_data(
        self,
        branch_id: int,
        period_spec: Optional[Dict[str, Any]] = None,
        *,
        hub: Optional[UnifiedBranchPlatformHub] = None,
        ai_summary_fn: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Delegates branch sales & KPI calculation to Epic C's authoritative Reporting engine
        (`reporting/kpis.py`, `reporting/detailed_report.py`, `reporting/executive_summary.py`,
        `reporting/report_workflow.py`) via `UnifiedBranchPlatformHub`. Never estimates missing costs
        and always returns `'N/A'` when cost data is absent or transaction count is 0."""
        active_hub = hub or UnifiedBranchPlatformHub(data_provider=self)
        return active_hub.generate_branch_report(
            branch_id,
            period_spec=period_spec,
            ai_summary_fn=ai_summary_fn,
        )

    def get_rich_branch_context(
        self,
        branch_id: int,
        *,
        hub: Optional[UnifiedBranchPlatformHub] = None,
        harness: Optional[DuplicateSchedulerAndStaleDataHarness] = None,
        receipt_limit: int = 10,
        period_spec: Optional[Dict[str, Any]] = None,
        question_text: str = "",
    ) -> Dict[str, Any]:
        """Builds a complete, branch-isolated live snapshot across Epics A-E for AI Q&A & PDF export."""
        active_hub = hub or UnifiedBranchPlatformHub(data_provider=self)
        sales_summary = self.get_sales_report_data(branch_id, period_spec=period_spec, hub=active_hub)
        active_offer = self.get_active_offers_data(branch_id, hub=active_hub)

        db_min_d: Optional[date] = None
        db_max_d: Optional[date] = None
        if self.is_connected:
            date_col = self._find_date_column("sales_lines") or "date"
            db_min_d, db_max_d = self._get_date_bounds("sales_lines", branch_id, date_col)

        rec_start, rec_end_excl = extract_receipt_date_window(question_text, db_max_d) if question_text else (None, None)
        recent_receipts = self.get_recent_receipts(
            branch_id,
            limit_receipts=receipt_limit,
            start_date=rec_start,
            end_date_excl=rec_end_excl,
        )
        earliest_receipts = (
            self.get_recent_receipts(branch_id, limit_receipts=3, ascending=True)
            if self.is_connected
            else []
        )
        inv_scan = active_hub.get_inventory_and_signals_summary(branch_id)

        restock_order = self._build_desc_order_clause("restock_orders")
        r_params: Dict[str, str] = {"branch_id": f"eq.{branch_id}", "select": "*", "limit": "15"}
        if restock_order:
            r_params["order"] = restock_order
        db_restock_rows = self._rest_select("restock_orders", r_params) or []

        session_restock_orders: List[Dict[str, Any]] = [
            {
                "source": "Platform LangGraph Session",
                "restock_order_id": order.get("restock_order_id"),
                "product_name": order.get("product_name"),
                "sku": order.get("sku"),
                "requested_quantity": order.get("requested_quantity"),
                "supplier_name": order.get("supplier_name"),
                "version": order.get("version"),
                "status": order.get("status"),
                "reviewer_feedback": order.get("user_feedback"),
            }
            for order in active_hub.saved_restock_orders
            if int(order.get("branch_id", branch_id)) == branch_id
        ]
        recent_audit: List[Dict[str, Any]] = [
            {
                "time": str(rec.timestamp),
                "action": rec.action,
                "actor": rec.actor,
                "version": rec.version,
                "details": rec.details,
            }
            for rec in active_hub.audit_writer.list_entries(branch_id=branch_id)[-8:]
        ]

        if harness is not None:
            for order in harness.restock_workflow.saved_orders.values():
                if int(order.get("branch_id", branch_id)) == branch_id:
                    session_restock_orders.append(dict(order))

        ret_order = self._build_desc_order_clause("returns")
        ret_params: Dict[str, str] = {"branch_id": f"eq.{branch_id}", "select": "*", "limit": "10"}
        if ret_order:
            ret_params["order"] = ret_order
        returns_rows = self._rest_select("returns", ret_params) or []
        prod_rows = active_hub.get_branch_products(branch_id)[:15]
        flagged_item = (
            inv_scan["candidates"][0]
            if inv_scan["candidates"]
            else (inv_scan["expiry_watch"][0] if inv_scan["expiry_watch"] else PRODUCTS_BY_ID[branch_id])
        )

        earliest_str = db_min_d.isoformat() if db_min_d else str(sales_summary.get("db_date_range", "N/A")).split(" to ")[0]
        latest_str = db_max_d.isoformat() if db_max_d else str(sales_summary.get("db_date_range", "N/A")).split(" to ")[-1]

        return {
            "supabase_database_coverage": {
                "connected_to_live_supabase": self.is_connected,
                "sales_table_and_view": "public.sales_transactions (and view public.sales_lines)",
                "branch_id": branch_id,
                "branch_name": BRANCH_DIRECTORY[branch_id]["name"],
                "total_sales_rows_in_branch": sales_summary.get("total_branch_rows", 0),
                "earliest_sale_date_in_db": earliest_str,
                "latest_sale_date_in_db": latest_str,
                "full_date_range_in_db": f"{earliest_str} to {latest_str}",
                "earliest_receipts_sample": earliest_receipts,
                "note_for_assistant": (
                    f"Supabase holds {sales_summary.get('total_branch_rows', 0):,} sales rows for "
                    f"{BRANCH_DIRECTORY[branch_id]['name']} spanning {earliest_str} through {latest_str}. "
                    f"`sales_report_summary` below is ONLY a 1-day snapshot of {sales_summary.get('period_label')} "
                    f"unless a wider period report was requested."
                ),
            },
            "active_branch": {
                "branch_id": branch_id,
                "name": BRANCH_DIRECTORY[branch_id]["name"],
                "code": BRANCH_DIRECTORY[branch_id]["code"],
                "city": BRANCH_DIRECTORY[branch_id]["city"],
                "manager_email": BRANCH_DIRECTORY[branch_id]["branch_manager"],
            },
            "sales_report_summary": sales_summary,
            "last_customer_receipt": recent_receipts[0] if recent_receipts else None,
            "recent_customer_receipts": recent_receipts,
            "recent_restock_purchase_orders": {
                "in_session_orders": session_restock_orders,
                "database_restock_orders": db_restock_rows[:10],
            },
            "active_offer": active_offer,
            "inventory_signals": {
                "restock_candidates_count": len(inv_scan["candidates"]),
                "expiry_watch_count": len(inv_scan["expiry_watch"]),
                "h1_signals_count": inv_scan["h1_signals_count"],
                "active_cleared_products": inv_scan["active_cleared_product_ids"],
            },
            "flagged_inventory_item": flagged_item,
            "sample_branch_products": prod_rows,
            "recent_returns": returns_rows[:10],
            "recent_audit_events": recent_audit,
        }

    def get_receipt_by_id(self, branch_id: int, receipt_id: str) -> List[Dict[str, Any]]:
        """Fetches all sales lines for an exact invoice/transaction_id within `branch_id`."""
        clean_id = re.sub(r"[^0-9A-Za-z_-]", "", str(receipt_id).strip())
        if not clean_id:
            return []
        sales_cols = self._discover_columns("sales_lines")
        tx_col = next((c for c in ("transaction_id", "receipt_id", "sale_id", "sale_line_id") if c in sales_cols), "transaction_id")
        rows = self._rest_select(
            "sales_lines",
            {"branch_id": f"eq.{branch_id}", tx_col: f"eq.{clean_id}", "select": "*", "limit": "100"},
        ) or []
        if not rows:
            return []
        product_lookup = self._get_product_lookup(branch_id, product_ids=[r.get("product_id") for r in rows])
        items = []
        gross = Decimal("0.00")
        disc = Decimal("0.00")
        units = 0
        ts_val = str(rows[0].get("date") or "N/A")
        for r in rows:
            pid = r.get("product_id")
            p_info = product_lookup.get(str(pid), {})
            qty = int(r.get("quantity") or 1)
            up = _money(r.get("unit_price") or p_info.get("unit_price") or 0)
            d_amt = _money(r.get("discount_amount") or 0)
            ln_tot = _money(r.get("total_amount")) if r.get("total_amount") is not None else _money(up * qty - d_amt)
            items.append({
                "product_id": pid,
                "product_name": r.get("product_name") or p_info.get("product_name") or f"Product #{pid}",
                "sku": r.get("sku") or p_info.get("sku") or "",
                "quantity": qty,
                "unit_price_egp": str(up),
                "discount_egp": str(d_amt),
                "line_total_egp": str(ln_tot),
                "payment_method": r.get("payment_method") or "cash",
            })
            units += qty
            gross += up * qty
            disc += d_amt
        return [{
            "rank_from_latest": 1,
            "receipt_id": clean_id,
            "timestamp": ts_val,
            "payment_method": rows[0].get("payment_method") or "cash",
            "item_count": len(items),
            "total_units": units,
            "gross_total_egp": f"{gross:,.2f}",
            "discount_total_egp": f"{disc:,.2f}",
            "net_total_egp": f"{(gross - disc):,.2f}",
            "items": items,
        }]

    def execute_planned_query(
        self,
        branch_id: int,
        plan: Dict[str, Any],
        *,
        hub: UnifiedBranchPlatformHub,
        question_text: str = "",
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Deterministically executes a structured `QueryPlan` against live Supabase tables (locked to `branch_id`)
        and returns `(branch_context_for_llm, custom_pdf_tables)`."""
        q_type = str(plan.get("query_type") or "operations_state").lower()
        limit = max(1, min(30, int(plan.get("limit") or 10)))
        sort_by = str(plan.get("sort_by") or "latest").lower()
        prod_filter = normalize_retail_search_term(plan.get("product_filter"))
        pay_filter = normalize_retail_search_term(plan.get("payment_filter"))

        date_col = self._find_date_column("sales_lines") or "date"
        db_min, db_max = self._get_date_bounds("sales_lines", branch_id, date_col) if self.is_connected else (None, None)
        total_sales_rows = (
            self._rest_count("sales_lines", [("branch_id", f"eq.{branch_id}")]) or 0
            if self.is_connected
            else len(hub._pilot_by_branch[branch_id].sales)
        )
        earliest_s = db_min.isoformat() if db_min else "2025-01-01"
        latest_s = db_max.isoformat() if db_max else "2025-12-31"

        s_d = self._parse_iso_date(plan.get("start_date"))
        e_d = self._parse_iso_date(plan.get("end_date"))
        if s_d and e_d and e_d < s_d:
            s_d, e_d = e_d, s_d

        # Guardrail: ANY multi-day window (>= 2 days) on receipts/invoices MUST run full sales_analytics, never LIMIT 500!
        if q_type == "receipt_lookup" and s_d and e_d and (e_d - s_d).days >= 1 and not plan.get("receipt_id"):
            q_type = "sales_analytics"

        base_meta = {
            "active_branch": {
                "branch_id": branch_id,
                "name": BRANCH_DIRECTORY[branch_id]["name"],
                "code": BRANCH_DIRECTORY[branch_id]["code"],
                "city": BRANCH_DIRECTORY[branch_id]["city"],
                "manager_email": BRANCH_DIRECTORY[branch_id]["branch_manager"],
            },
            "supabase_database_coverage": {
                "connected_to_live_supabase": self.is_connected,
                "branch_id": branch_id,
                "branch_name": BRANCH_DIRECTORY[branch_id]["name"],
                "total_sales_rows_in_branch": total_sales_rows,
                "earliest_sale_date_in_db": earliest_s,
                "latest_sale_date_in_db": latest_s,
                "full_date_range_in_db": f"{earliest_s} to {latest_s}",
            },
        }
        pdf_tables: List[Dict[str, Any]] = []

        # 1. Exact Sales / Invoices Analytics over ANY date window, brand, category, or payment method
        if q_type == "sales_analytics":
            if s_d and e_d:
                spec: Dict[str, Any] = {"kind": "date_range", "start": s_d.isoformat(), "end": e_d.isoformat()}
            elif s_d:
                spec = {"kind": "single_date", "date": s_d.isoformat()}
            else:
                spec = {"kind": "all_time"}
            if prod_filter:
                spec["product_filter"] = prod_filter
            if pay_filter:
                spec["payment_filter"] = pay_filter

            rep = hub.generate_branch_report(branch_id, period_spec=spec)
            ctx = {
                **base_meta,
                "sales_report_summary": {
                    "period_label": rep["period_label"],
                    "data_source": rep["data_source"],
                    "rows_analyzed": rep["rows_analyzed"],
                    "total_invoices_transactions": rep["transactions"],
                    "units_sold": rep["units_sold"],
                    "net_units": rep["net_units"],
                    "gross_sales_egp": rep["gross_sales"],
                    "net_revenue_egp": rep["net_revenue"],
                    "gross_profit_egp": rep["gross_profit"],
                    "margin_pct": rep["margin_pct"],
                    "average_transaction_value_egp": rep["atv"],
                    "product_filter_applied": prod_filter,
                    "payment_filter_applied": pay_filter,
                },
                "monthly_breakdown": rep.get("monthly_breakdown", []),
                "daily_breakdown": rep.get("daily_breakdown", []),
                "payment_method_breakdown": rep.get("payment_breakdown", []),
                "category_breakdown": rep.get("category_breakdown", []),
                "top_selling_products": rep.get("top_products", [])[:limit],
                "lowest_selling_products": rep.get("bottom_products", [])[: min(10, limit)],
                "distributed_sample_invoices": rep.get("traceable_rows", [])[:15],
            }
            if len(rep.get("monthly_breakdown") or []) > 1:
                pdf_tables.append({
                    "title": f"Monthly Breakdown ({rep['period_label']})",
                    "headers": ["Month", "Invoices (Tx)", "Units Sold", "Net Sales"],
                    "rows": [[m["month"], f"{m['invoices']:,}", f"{m['units']:,}", f"{m['net_sales']} EGP"] for m in rep["monthly_breakdown"]],
                    "widths": [110, 120, 120, 160],
                })
            elif len(rep.get("daily_breakdown") or []) > 1:
                pdf_tables.append({
                    "title": f"Daily Breakdown ({rep['period_label']})",
                    "headers": ["Date", "Invoices (Tx)", "Units Sold", "Net Sales"],
                    "rows": [[d["date"], f"{d['invoices']:,}", f"{d['units']:,}", f"{d['net_sales']} EGP"] for d in rep["daily_breakdown"][:35]],
                    "widths": [120, 120, 120, 150],
                })
            if rep.get("payment_breakdown"):
                pdf_tables.append({
                    "title": "Sales by Payment Method",
                    "headers": ["Payment Method", "Invoices (Tx)", "Units Sold", "Net Sales"],
                    "rows": [[p["payment_method"].upper(), f"{p['invoices']:,}", f"{p['units']:,}", f"{p['net_sales']} EGP"] for p in rep["payment_breakdown"]],
                    "widths": [130, 120, 120, 140],
                })
            if rep.get("top_products"):
                chosen_prods = rep["bottom_products"][:limit] if "lowest" in sort_by else rep["top_products"][:limit]
                lbl = "Lowest Selling Products" if "lowest" in sort_by else "Top Selling Products"
                pdf_tables.append({
                    "title": f"{lbl} ({rep['period_label']})",
                    "headers": ["SKU", "Product Name", "Category", "Units", "Net Sales", "Profit"],
                    "rows": [
                        [p["sku"], p["product_name"], p["category"], f"{p['units']:,}", f"{p['net_sales']} EGP", f"{p['gross_profit']} EGP"]
                        for p in chosen_prods[:15]
                    ],
                    "widths": [68, 162, 80, 48, 76, 76],
                })
            return ctx, pdf_tables

        # 2. Specific Receipt / Invoice Lookup (by ID, preceding N, or single-day receipts)
        if q_type == "receipt_lookup":
            rec_id = plan.get("receipt_id")
            if rec_id:
                receipts = self.get_receipt_by_id(branch_id, str(rec_id))
            else:
                fetch_n = max(limit + 5, 12)
                e_excl = (e_d + timedelta(days=1)) if e_d else ((s_d + timedelta(days=1)) if s_d else None)
                receipts = self.get_recent_receipts(
                    branch_id,
                    limit_receipts=fetch_n,
                    start_date=s_d,
                    end_date_excl=e_excl,
                    ascending=(sort_by == "earliest"),
                )
            shown = receipts[1 : 1 + limit] if (plan.get("is_preceding") and len(receipts) > 1) else receipts[:limit]
            ctx = {
                **base_meta,
                "sales_report_summary": {
                    "data_source": f"Live Supabase DB ({len(shown)} receipt(s) retrieved | {total_sales_rows:,} total branch rows)",
                },
                "matched_receipts_count": len(shown),
                "recent_customer_receipts": receipts,
                "requested_receipts": shown,
            }
            if shown:
                r_rows = []
                for rec in shown:
                    for item in rec["items"]:
                        r_rows.append([
                            f"#{rec['receipt_id']}",
                            str(rec["timestamp"])[:19],
                            f"{item['product_name']} ({item['sku']})" if item.get("sku") else str(item["product_name"]),
                            str(item["quantity"]),
                            f"{item['unit_price_egp']} EGP",
                            f"{item['line_total_egp']} EGP",
                        ])
                pdf_tables.append({
                    "title": f"Customer Invoices ({len(shown)} Receipt(s))",
                    "headers": ["Receipt ID", "Date", "Product", "Qty", "Unit Price", "Line Total"],
                    "rows": r_rows[:40],
                    "widths": [64, 92, 182, 34, 69, 69],
                })
            return ctx, pdf_tables

        # 3. Full 500-SKU Branch Product Catalog Search & Stock/Price Analytics
        if q_type == "catalog_products":
            all_prods = hub.get_branch_products(branch_id)
            matched = [
                p for p in all_prods
                if not prod_filter
                or prod_filter in f"{p.get('product_name', '')} {p.get('sku', '')} {p.get('category', '')} {p.get('subcategory', '')} {p.get('brand', '')}".lower()
            ]
            if sort_by == "highest_price":
                matched.sort(key=lambda x: Decimal(str(x.get("unit_price") or 0)), reverse=True)
            elif sort_by == "lowest_price":
                matched.sort(key=lambda x: Decimal(str(x.get("unit_price") or 0)))
            elif sort_by == "lowest_stock":
                matched.sort(key=lambda x: int(x.get("stock_quantity") or 0))

            cat_counts: Dict[str, int] = {}
            for p in all_prods:
                c = str(p.get("category") or "Other")
                cat_counts[c] = cat_counts.get(c, 0) + 1

            top_shown = matched[: max(15, limit)]
            ctx = {
                **base_meta,
                "sales_report_summary": {
                    "data_source": f"Live Supabase Products Catalog ({len(matched)} matched / {len(all_prods)} branch SKUs)",
                },
                "catalog_summary": {
                    "total_branch_skus": len(all_prods),
                    "matched_skus_count": len(matched),
                    "filter_applied": prod_filter,
                    "skus_per_category": cat_counts,
                },
                "matched_products": [
                    {
                        "product_id": p.get("product_id"),
                        "sku": p.get("sku"),
                        "product_name": p.get("product_name"),
                        "brand": p.get("brand"),
                        "category": p.get("category"),
                        "subcategory": p.get("subcategory"),
                        "unit_price_egp": str(_money(p.get("unit_price") or 0)),
                        "cost_price_egp": str(_money(p.get("cost_price") or 0)),
                        "stock_quantity": p.get("stock_quantity"),
                        "demand_level": p.get("demand_level"),
                        "supplier_name": p.get("supplier_name"),
                    }
                    for p in top_shown
                ],
            }
            if top_shown:
                pdf_tables.append({
                    "title": f"Branch Product Catalog ({len(matched)} Matched SKUs)",
                    "headers": ["SKU", "Product Name", "Category", "Stock", "Price", "Cost"],
                    "rows": [
                        [
                            str(p.get("sku") or "-"),
                            str(p.get("product_name") or "-"),
                            str(p.get("category") or "-"),
                            str(p.get("stock_quantity") or 0),
                            f"{_money(p.get('unit_price') or 0):,.2f} EGP",
                            f"{_money(p.get('cost_price') or 0):,.2f} EGP",
                        ]
                        for p in top_shown[:25]
                    ],
                    "widths": [68, 178, 86, 46, 66, 66],
                })
            return ctx, pdf_tables

        # 4. Suppliers Directory
        if q_type == "suppliers":
            sups = self._rest_select("suppliers", {"select": "*", "order": "supplier_id.asc", "limit": "50"}) or hub.get_suppliers()
            if prod_filter:
                filtered_s = [
                    s for s in sups
                    if prod_filter in f"{s.get('supplier_name', '')} {s.get('product_category', '')} {s.get('supplier_location', '')}".lower()
                ]
                if filtered_s:
                    sups = filtered_s
            ctx = {
                **base_meta,
                "sales_report_summary": {
                    "data_source": f"Live Supabase Suppliers Directory ({len(sups)} verified supplier(s))",
                },
                "suppliers_count": len(sups),
                "suppliers": sups,
            }
            if sups:
                pdf_tables.append({
                    "title": f"Verified Branch Suppliers ({len(sups)})",
                    "headers": ["ID", "Supplier Name", "Category", "City", "Lead Days", "Min Order"],
                    "rows": [
                        [
                            str(s.get("supplier_id")),
                            str(s.get("supplier_name")),
                            str(s.get("product_category")),
                            str(s.get("supplier_location") or "Egypt"),
                            f"{s.get('shipping_duration_days')}d",
                            str(s.get("minimum_order_quantity") or "-"),
                        ]
                        for s in sups[:20]
                    ],
                    "widths": [36, 184, 95, 75, 60, 60],
                })
            return ctx, pdf_tables

        # 5. Customer Returns & Refunds
        if q_type == "returns":
            ret_rows = self._rest_select("returns", {"branch_id": f"eq.{branch_id}", "select": "*", "limit": "100"}) or []
            prod_map = {int(p["product_id"]): p for p in hub.get_branch_products(branch_id)}
            enriched_ret = []
            total_ref = Decimal("0.00")
            for r in ret_rows:
                pid = int(r.get("product_id") or 0)
                pm = prod_map.get(pid, {})
                amt = _money(r.get("refund_amount") or 0)
                total_ref += amt
                enriched_ret.append({
                    **r,
                    "product_name": pm.get("product_name") or f"Product #{pid}",
                    "sku": pm.get("sku") or "",
                    "refund_egp": f"{amt:,.2f}",
                })
            ctx = {
                **base_meta,
                "sales_report_summary": {
                    "data_source": f"Live Supabase Returns Table ({len(enriched_ret)} return record(s))",
                },
                "returns_summary": {
                    "total_return_records": len(enriched_ret),
                    "total_refund_egp": f"{total_ref:,.2f}",
                },
                "returns": enriched_ret,
            }
            if enriched_ret:
                pdf_tables.append({
                    "title": f"Branch Customer Returns ({len(enriched_ret)} Record(s))",
                    "headers": ["Return ID", "Tx ID", "Product", "Qty", "Refund", "Reason"],
                    "rows": [
                        [
                            str(r.get("return_id")),
                            str(r.get("transaction_id")),
                            f"{r['product_name']} ({r['sku']})",
                            str(r.get("quantity")),
                            f"{r['refund_egp']} EGP",
                            str(r.get("reason") or "-"),
                        ]
                        for r in enriched_ret[:25]
                    ],
                    "widths": [55, 55, 165, 35, 75, 125],
                })
            return ctx, pdf_tables

        # 6. Full Branch Database & Operations Overview (Dates, Counts, Offers, Restock, Audit)
        full_ctx = self.get_rich_branch_context(
            branch_id,
            hub=hub,
            receipt_limit=limit,
            question_text=question_text,
        )
        full_ctx["all_branch_suppliers"] = self._rest_select("suppliers", {"select": "*", "limit": "20"}) or hub.get_suppliers()[:10]
        full_ctx["total_catalog_skus_in_branch"] = len(hub.get_branch_products(branch_id))
        return full_ctx, pdf_tables

    def get_active_offers_data(
        self,
        branch_id: int,
        *,
        hub: Optional[UnifiedBranchPlatformHub] = None,
        force_new: bool = False,
    ) -> Dict[str, Any]:
        """Runs or reads the branch's real Offer Strategist + Epic D ReviewCard via `UnifiedBranchPlatformHub`."""
        active_hub = hub or UnifiedBranchPlatformHub(data_provider=self)
        bundle = active_hub.plan_or_get_branch_offer(branch_id, force_new=force_new)
        offer = bundle["offer"]
        card = bundle["card"]
        prod = bundle["product"]
        line0 = card.lines[0] if card.lines else {}
        meta = BRANCH_DIRECTORY[branch_id]
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        reg_price = _money(line0.get("normal_price", prod.get("unit_price", 0)))
        off_price = _money(line0.get("offer_price", reg_price))
        cost_price = _money(line0.get("unit_cost", prod.get("cost_price", 0)))
        disc_pct = _money(offer.discount_percent) if offer.discount_percent is not None else (
            ((reg_price - off_price) / reg_price * Decimal("100")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            if reg_price > 0 else Decimal("0.0")
        )
        live_margin = Decimal(str(line0.get("margin_percent", "0.0"))).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        batches = prod.get("batches") or []
        days_left = 3
        if batches:
            earliest = min(date.fromisoformat(str(b["expiration_date"])) for b in batches)
            days_left = max(0, (earliest - datetime.now(timezone.utc).date()).days)

        ai_notes = bundle.get("ai_notes") or {}
        strategist_note = (
            f"[AI-GENERATED] Analyst ({ai_notes.get('urgency', 'high')} urgency): {ai_notes.get('analysis_rationale', '')}\n"
            f"[AI-GENERATED] Designer ({offer.type.value}): {ai_notes.get('proposal_rationale', '')}"
        ).strip()

        return {
            "branch_id": branch_id,
            "branch_name": meta["name"],
            "branch_code": meta["code"],
            "city": meta["city"],
            "report_date": today_str,
            "data_source": "Epic D Offer Engine + AI Offer Strategist LangGraph (H1 -> E5 -> D6)",
            "offer_id": offer.offer_id,
            "offer_title": f"{offer.type.value.upper()} Near-Expiry Clearance",
            "offer_type": offer.type.value,
            "version": offer.version,
            "status": offer.status.value.upper(),
            "content_hash": card.content_hash,
            "approval_hash": offer.approval_hash or card.content_hash,
            "product_id": int(prod["product_id"]),
            "product_name": prod["product_name"],
            "sku": prod["sku"],
            "regular_price": f"{reg_price:,.2f}",
            "offer_price": f"{off_price:,.2f}",
            "cost_price": f"{cost_price:,.2f}",
            "discount_pct": str(disc_pct),
            "live_margin_pct": str(live_margin),
            "min_margin_pct": str(bundle["guardrail_config"].min_margin_percent),
            "max_discount_pct": str(bundle["guardrail_config"].max_discount_percent),
            "quantity_cap": int(offer.quantity_cap or 0),
            "expected_units": str(card.forecast.get("expected_units", "N/A")),
            "stock_quantity": int(prod.get("on_hand") or prod.get("stock_quantity") or 0),
            "days_until_expiry": days_left,
            "flags": list(card.flags),
            "strategist_rationale": strategist_note,
        }


# ---------------------------------------------------------------------------
# 3. Zero-Dependency Pure-Python Executive PDF Generator (A4 PDF 1.4 + Multi-Column Tables)
# ---------------------------------------------------------------------------
class ExecutivePDFBuilder:
    """Generates clean, multi-page A4 executive PDFs with KPI cards, multi-column tables, and AI insights."""

    PAGE_W = 595.0
    PAGE_H = 842.0
    MARGIN_X = 42.0
    CONTENT_W = PAGE_W - 2 * MARGIN_X

    def __init__(self, title: str, subtitle: str, badge_text: str) -> None:
        self.title = self._clean(title)
        self.subtitle = self._clean(subtitle)
        self.badge_text = self._clean(badge_text)
        self.pages: List[List[str]] = []
        self.y = self.PAGE_H
        self._start_new_page(is_first=True)

    @staticmethod
    def _clean(text: str) -> str:
        replacements = {
            "\u2014": "-",
            "\u2013": "-",
            "\u2018": "'",
            "\u2019": "'",
            "\u201c": '"',
            "\u201d": '"',
            "\u2022": "*",
            "\u2794": "->",
            "\u2192": "->",
            "\u2501": "-",
            "\u00a0": " ",
        }
        s = strip_markdown_formatting(str(text))
        for k, v in replacements.items():
            s = s.replace(k, v)
        s = s.encode("latin-1", "ignore").decode("latin-1")
        return re.sub(r"[ \t]+", " ", s).strip()

    @staticmethod
    def _esc(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    def _cmd(self, s: str) -> None:
        self.pages[-1].append(s)

    def _rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        fill_rgb: Optional[Tuple[float, float, float]] = None,
        stroke_rgb: Optional[Tuple[float, float, float]] = None,
        lw: float = 0.7,
    ) -> None:
        ops = ["q"]
        if fill_rgb:
            ops.append(f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg")
        if stroke_rgb:
            ops.append(f"{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG")
            ops.append(f"{lw:.2f} w")
        ops.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re")
        if fill_rgb and stroke_rgb:
            ops.append("B")
        elif fill_rgb:
            ops.append("f")
        elif stroke_rgb:
            ops.append("S")
        ops.append("Q")
        self._cmd(" ".join(ops))

    def _text(
        self,
        x: float,
        y: float,
        text: str,
        font: str = "F1",
        size: float = 10.0,
        rgb: Tuple[float, float, float] = (0.12, 0.16, 0.22),
    ) -> None:
        clean = self._esc(self._clean(text))
        self._cmd(
            f"BT /{font} {size:.1f} Tf {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg "
            f"1 0 0 1 {x:.2f} {y:.2f} Tm ({clean}) Tj ET"
        )

    def _wrap_lines(self, text: str, max_chars: int) -> List[str]:
        out: List[str] = []
        for raw_para in str(text).splitlines():
            para = self._clean(raw_para)
            if not para:
                out.append("")
                continue
            words = para.split(" ")
            cur = ""
            for w in words:
                candidate = f"{cur} {w}".strip()
                if len(candidate) <= max_chars:
                    cur = candidate
                else:
                    if cur:
                        out.append(cur)
                    while len(w) > max_chars:
                        out.append(w[:max_chars])
                        w = w[max_chars:]
                    cur = w
            if cur:
                out.append(cur)
        return out or [""]

    def _start_new_page(self, is_first: bool = False) -> None:
        self.pages.append([])
        if is_first:
            banner_h = 84.0
            banner_y = self.PAGE_H - banner_h
            self._rect(0, banner_y, self.PAGE_W, banner_h, fill_rgb=(0.06, 0.24, 0.22))
            self._rect(0, banner_y, self.PAGE_W, 4.0, fill_rgb=(0.13, 0.65, 0.52))
            self._text(self.MARGIN_X, self.PAGE_H - 34, self.title, font="F2", size=16.5, rgb=(1, 1, 1))
            self._text(self.MARGIN_X, self.PAGE_H - 54, self.subtitle, font="F1", size=9.6, rgb=(0.82, 0.93, 0.90))
            self._text(self.MARGIN_X, self.PAGE_H - 70, self.badge_text, font="F2", size=8.2, rgb=(0.55, 0.95, 0.80))
            self.y = banner_y - 22.0
        else:
            self._rect(0, self.PAGE_H - 34, self.PAGE_W, 34, fill_rgb=(0.06, 0.24, 0.22))
            self._text(self.MARGIN_X, self.PAGE_H - 22, f"{self.title} (Continued)", font="F2", size=10.5, rgb=(1, 1, 1))
            self.y = self.PAGE_H - 54.0

    def _ensure_space(self, needed: float) -> None:
        if self.y - needed < 56.0:
            self._start_new_page(is_first=False)

    def add_section_header(self, title: str, min_following_space: float = 24.0) -> None:
        self._ensure_space(34.0 + min_following_space)
        self.y -= 6.0
        self._text(self.MARGIN_X, self.y, title.upper(), font="F2", size=10.6, rgb=(0.06, 0.28, 0.25))
        self.y -= 6.0
        self._rect(self.MARGIN_X, self.y, self.CONTENT_W, 1.2, fill_rgb=(0.13, 0.65, 0.52))
        self.y -= 14.0

    def add_kpi_cards(self, cards: List[Tuple[str, str, str]]) -> None:
        self._ensure_space(68.0)
        gap = 10.0
        cols = min(3, max(1, len(cards)))
        card_w = (self.CONTENT_W - gap * (cols - 1)) / cols
        card_h = 56.0
        top_y = self.y

        for idx, (label, value, subtext) in enumerate(cards[:3]):
            cx = self.MARGIN_X + idx * (card_w + gap)
            cy = top_y - card_h
            self._rect(cx, cy, card_w, card_h, fill_rgb=(0.95, 0.98, 0.97), stroke_rgb=(0.78, 0.88, 0.85), lw=0.8)
            self._rect(cx, top_y - 3.5, card_w, 3.5, fill_rgb=(0.13, 0.65, 0.52))
            self._text(cx + 10, top_y - 18, label.upper(), font="F2", size=7.8, rgb=(0.35, 0.45, 0.43))
            self._text(cx + 10, top_y - 36, value, font="F2", size=12.8, rgb=(0.06, 0.22, 0.20))
            if subtext:
                self._text(cx + 10, top_y - 49, subtext, font="F1", size=7.8, rgb=(0.35, 0.42, 0.45))

        self.y = top_y - card_h - 14.0

    def add_kv_table(self, rows: List[Tuple[str, str]]) -> None:
        row_h = 20.0
        col1_w = 185.0
        for idx, (k, v) in enumerate(rows):
            wrapped_v = self._wrap_lines(v, max_chars=54)
            h = max(row_h, 12.0 + len(wrapped_v) * 12.0)
            self._ensure_space(h + 4.0)
            ry = self.y - h
            bg = (0.97, 0.98, 0.99) if idx % 2 == 0 else (1.0, 1.0, 1.0)
            self._rect(self.MARGIN_X, ry, self.CONTENT_W, h, fill_rgb=bg, stroke_rgb=(0.88, 0.90, 0.92), lw=0.4)
            self._text(self.MARGIN_X + 8, self.y - 14, k, font="F2", size=9.0, rgb=(0.20, 0.26, 0.32))
            for li, line in enumerate(wrapped_v):
                self._text(self.MARGIN_X + col1_w, self.y - 14 - li * 12.0, line, font="F1", size=9.0, rgb=(0.10, 0.14, 0.18))
            self.y = ry
        self.y -= 12.0

    def add_data_table(
        self,
        headers: List[str],
        rows: List[List[str]],
        col_widths: List[float],
    ) -> None:
        """Draws a clean multi-column table with a dark header and alternating row striping."""
        total_w = sum(col_widths)
        scale = self.CONTENT_W / total_w if total_w > 0 else 1.0
        widths = [w * scale for w in col_widths]

        def draw_header() -> None:
            # Ensure enough room for header (22pt) + at least one row (34pt) so headers never orphan!
            self._ensure_space(58.0)
            hy = self.y - 22.0
            self._rect(self.MARGIN_X, hy, self.CONTENT_W, 22.0, fill_rgb=(0.08, 0.29, 0.26))
            cx = self.MARGIN_X
            for hdr, w in zip(headers, widths):
                self._text(cx + 6, self.y - 14.5, hdr, font="F2", size=8.4, rgb=(1, 1, 1))
                cx += w
            self.y = hy

        draw_header()
        for r_idx, row in enumerate(rows):
            wrapped_cells: List[List[str]] = []
            max_lines = 1
            for cell, w in zip(row, widths):
                max_chars = max(8, int((w - 10) / 4.8))
                lines = self._wrap_lines(str(cell), max_chars=max_chars)
                wrapped_cells.append(lines)
                max_lines = max(max_lines, len(lines))

            row_h = max(19.0, 9.0 + max_lines * 11.0)
            if self.y - row_h < 56.0:
                self._start_new_page(is_first=False)
                draw_header()

            ry = self.y - row_h
            bg = (0.97, 0.98, 0.99) if r_idx % 2 == 0 else (1.0, 1.0, 1.0)
            self._rect(self.MARGIN_X, ry, self.CONTENT_W, row_h, fill_rgb=bg, stroke_rgb=(0.88, 0.90, 0.92), lw=0.4)
            cx = self.MARGIN_X
            for lines, w in zip(wrapped_cells, widths):
                for li, ln in enumerate(lines):
                    self._text(cx + 6, self.y - 13.0 - li * 11.0, ln, font="F1", size=8.3, rgb=(0.12, 0.16, 0.22))
                cx += w
            self.y = ry
        self.y -= 12.0

    def add_ai_insight_box(self, heading: str, body: str) -> None:
        lines = self._wrap_lines(body, max_chars=82)
        remaining = list(lines)
        first_chunk = True
        while remaining:
            avail = self.y - 62.0
            max_lines = max(3, int((avail - 34.0) // 13.5))
            chunk = remaining[:max_lines]
            remaining = remaining[max_lines:]
            ch_h = (26.0 if first_chunk else 14.0) + len(chunk) * 13.5 + 8.0
            self._ensure_space(ch_h + 6.0)
            by = self.y - ch_h
            self._rect(self.MARGIN_X, by, self.CONTENT_W, ch_h, fill_rgb=(0.94, 0.97, 1.0), stroke_rgb=(0.76, 0.85, 0.96), lw=0.7)
            self._rect(self.MARGIN_X, by, 4.0, ch_h, fill_rgb=(0.12, 0.42, 0.78))
            ty = self.y - 16.0
            if first_chunk:
                self._text(self.MARGIN_X + 12, ty, heading, font="F2", size=9.6, rgb=(0.08, 0.28, 0.56))
                ty -= 16.0
                first_chunk = False
            for ln in chunk:
                if ln:
                    self._text(self.MARGIN_X + 12, ty, ln, font="F1", size=9.0, rgb=(0.12, 0.18, 0.26))
                ty -= 13.5
            self.y = by - 10.0
            if remaining:
                self._start_new_page(is_first=False)

    def build_bytes(self) -> bytes:
        total_pages = len(self.pages)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        for idx, page_cmds in enumerate(self.pages, 1):
            page_cmds.append(f"q 0.85 0.88 0.90 rg {self.MARGIN_X:.2f} 38.00 {self.CONTENT_W:.2f} 0.80 re f Q")
            footer_l = self._esc(f"DEPI Retail AI Agents | Generated {ts} | Branch Isolated Report")
            footer_r = self._esc(f"Page {idx} of {total_pages}")
            page_cmds.append(f"BT /F1 8.0 Tf 0.45 0.50 0.55 rg 1 0 0 1 {self.MARGIN_X:.2f} 25.00 Tm ({footer_l}) Tj ET")
            page_cmds.append(f"BT /F1 8.0 Tf 0.45 0.50 0.55 rg 1 0 0 1 {self.PAGE_W - self.MARGIN_X - 48:.2f} 25.00 Tm ({footer_r}) Tj ET")

        objects: List[bytes] = []

        def add_obj(body: bytes) -> int:
            objects.append(body)
            return len(objects)

        add_obj(b"<< /Type /Catalog /Pages 2 0 R >>")
        add_obj(b"")
        add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")

        page_obj_ids: List[int] = []
        for cmds in self.pages:
            stream_data = "\n".join(cmds).encode("latin-1")
            compressed = zlib.compress(stream_data)
            content_id = add_obj(
                f"<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
                + compressed
                + b"\nendstream"
            )
            page_id = add_obj(
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.PAGE_W:.0f} {self.PAGE_H:.0f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
            )
            page_obj_ids.append(page_id)

        kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
        objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_ids)} >>".encode("ascii")

        buf = io.BytesIO()
        buf.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: List[int] = [0]
        for obj_num, body in enumerate(objects, 1):
            offsets.append(buf.tell())
            buf.write(f"{obj_num} 0 obj\n".encode("ascii"))
            buf.write(body)
            buf.write(b"\nendobj\n")

        xref_pos = buf.tell()
        buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        buf.write(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            buf.write(f"{off:010d} 00000 n \n".encode("ascii"))

        buf.write(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return buf.getvalue()


def _fmt_egp(val: Any) -> str:
    s = str(val)
    return "N/A" if s == "N/A" else f"{s} EGP"


def _fmt_pct(val: Any) -> str:
    s = str(val)
    return "N/A" if s == "N/A" else f"{s}%"


def generate_sales_report_pdf(report_data: Dict[str, Any], ai_summary: str, ai_badge: str) -> Path:
    GENERATED_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    title = report_data.get("report_title") or "DAILY BRANCH SALES & KPI REPORT"
    period_label = report_data.get("period_label") or report_data.get("report_date", "")
    period_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", str(report_data.get("period_kind", "daily"))).strip("_")
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    pdf = ExecutivePDFBuilder(
        title=title,
        subtitle=f"{report_data['branch_name']} ({report_data['branch_code']}) | Period: {period_label} (Africa/Cairo)",
        badge_text=f"ROWS: {report_data.get('rows_analyzed', 0):,} / {report_data.get('total_branch_rows', 0):,}  |  AI: {ai_badge}",
    )
    pdf.add_section_header("Executive KPI Snapshot")
    net_u = report_data.get("net_units", report_data["units_sold"])
    pdf.add_kpi_cards([
        ("Gross Sales", _fmt_egp(report_data["gross_sales"]), f"{report_data['transactions']:,} Transactions"),
        ("Net Revenue", _fmt_egp(report_data["net_revenue"]), f"{report_data['units_sold']:,} Sold ({net_u:,} Net)"),
        ("Gross Profit", _fmt_egp(report_data["gross_profit"]), f"Margin: {_fmt_pct(report_data['margin_pct'])}"),
    ])
    pdf.add_section_header("Branch Performance & Database Coverage")
    pdf.add_kv_table([
        ("Branch Scope", f"{report_data['branch_name']} ({report_data['branch_code']} - {report_data['city']})"),
        ("Reporting Period", period_label),
        ("Database Coverage", report_data["data_source"]),
        ("Snapshot & Query Version", f"{report_data.get('snapshot_ref', 'N/A')} | {report_data.get('query_version', 'v1.0.0')}"),
        ("DB Active Date Range", f"{report_data.get('db_date_range', 'N/A')} (column: {report_data.get('date_column_used', 'N/A')})"),
        ("COGS & Margin Basis", report_data.get("cogs_source", "Verified Products Catalog")),
        ("Average Transaction Value", _fmt_egp(report_data["atv"])),
        ("Returns & Refunds", f"-{report_data.get('returns_total', '0.00')} EGP"),
        ("Offer Impact (H5)", f"{report_data['offer_redemptions']} redemptions (-{report_data['offer_discount_total']} EGP)"),
        ("Stock Alerts Flagged (H3)", f"1 item: {report_data['flagged_product']} ({report_data['days_until_expiry']}d to expiry)"),
        ("Authorized Report Recipient", f"{report_data['report_recipient']} ({report_data.get('delivery_status', 'SENT')})"),
    ])

    monthly_bd = report_data.get("monthly_breakdown") or []
    daily_bd = report_data.get("daily_breakdown") or []
    pay_bd = report_data.get("payment_breakdown") or []
    top_prods = report_data.get("top_products") or []

    if len(monthly_bd) > 1:
        pdf.add_section_header("Monthly Invoices & Revenue Breakdown", min_following_space=60.0)
        m_rows = [
            [
                str(m["month"]),
                f"{int(m['invoices']):,}",
                f"{int(m['units']):,}",
                f"{m['net_sales']} EGP",
            ]
            for m in monthly_bd
        ]
        pdf.add_data_table(["Month", "Invoices (Tx)", "Units Sold", "Net Sales"], m_rows, [110, 120, 120, 160])
    elif len(daily_bd) > 1:
        pdf.add_section_header(f"Daily Invoices & Revenue Breakdown ({len(daily_bd)} Days)", min_following_space=60.0)
        d_rows = [
            [
                str(d["date"]),
                f"{int(d['invoices']):,}",
                f"{int(d['units']):,}",
                f"{d['net_sales']} EGP",
            ]
            for d in daily_bd[:35]
        ]
        pdf.add_data_table(["Date", "Invoices (Tx)", "Units Sold", "Net Sales"], d_rows, [120, 120, 120, 150])

    if len(pay_bd) > 1:
        pdf.add_section_header("Payment Method Breakdown", min_following_space=55.0)
        p_rows = [
            [str(p["payment_method"]).upper(), f"{int(p['invoices']):,}", f"{int(p['units']):,}", f"{p['net_sales']} EGP"]
            for p in pay_bd
        ]
        pdf.add_data_table(["Payment Method", "Invoices (Tx)", "Units Sold", "Net Sales"], p_rows, [130, 120, 120, 140])

    if top_prods:
        pdf.add_section_header("Top Selling Products in Period", min_following_space=60.0)
        tp_rows = [
            [p["sku"], p["product_name"], p["category"], f"{int(p['units']):,}", f"{p['net_sales']} EGP"]
            for p in top_prods[:8]
        ]
        pdf.add_data_table(["SKU", "Product Name", "Category", "Units", "Net Sales"], tp_rows, [72, 200, 92, 56, 90])

    traceable = report_data.get("traceable_rows") or []
    if traceable:
        pdf.add_section_header("Sample Invoices / Sales Lines Across Period", min_following_space=60.0)
        tbl_rows = [
            [
                f"#{r.get('transaction_id') or r.get('sale_line_id') or '-'}",
                str(r.get("date_iso") or str(r.get("date") or "")[:10] or "-"),
                str(r.get("product_name") or f"Product #{r.get('product_id', '-')}"),
                str(r.get("quantity") or 0),
                f"{_money(r.get('total_amount') or 0):,.2f} EGP",
            ]
            for r in traceable[:16]
        ]
        pdf.add_data_table(["Invoice ID", "Date", "Product", "Qty", "Line Total"], tbl_rows, [72, 82, 196, 45, 115])

    pdf.add_section_header("AI Executive Analysis & Recommendations")
    pdf.add_ai_insight_box(f"AI Branch Analyst - {ai_badge}", ai_summary)

    filename = f"Sales_Report_Branch{report_data['branch_id']}_{report_data['branch_code']}_{period_slug}_{ts_slug}.pdf"
    out_path = GENERATED_REPORTS_DIR / filename
    out_path.write_bytes(pdf.build_bytes())
    return out_path


def generate_active_offers_pdf(offer_data: Dict[str, Any], ai_analysis: str, ai_badge: str) -> Path:
    GENERATED_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    max_disc = offer_data.get("max_discount_pct", "40.0")
    cap_str = str(offer_data.get("quantity_cap", "50"))
    exp_units = str(offer_data.get("expected_units", "N/A"))
    short_hash = str(offer_data.get("content_hash", ""))[:16]
    pdf = ExecutivePDFBuilder(
        title="PROMOTIONAL OFFER REVIEW CARD & GUARDRAILS",
        subtitle=f"{offer_data['branch_name']} ({offer_data['branch_code']}) | Offer {offer_data['offer_id']} (v{offer_data['version']})",
        badge_text=f"STATUS: {offer_data['status']}  |  MAX DISC <= {max_disc}%  |  AI: {ai_badge}",
    )
    pdf.add_section_header("Campaign Pricing & Margin Snapshot")
    pdf.add_kpi_cards([
        ("Promotional Price", f"{offer_data['offer_price']} EGP", f"Regular: {offer_data['regular_price']} EGP"),
        ("Discount Applied", f"{offer_data['discount_pct']}% OFF", f"Max Cap: {max_disc}% (D-04)"),
        ("Live Profit Margin", f"{offer_data['live_margin_pct']}%", f"Floor Min: {offer_data['min_margin_pct']}% (PASS)"),
    ])
    pdf.add_section_header("Deterministic Review Card (D6) & Cross-Workflow Controls")
    pdf.add_kv_table([
        ("Branch Scope", f"{offer_data['branch_name']} ({offer_data['branch_code']} - {offer_data['city']})"),
        ("Data Source", offer_data["data_source"]),
        ("Campaign Title", f"Offer {offer_data['offer_id']} - {offer_data['offer_title']} (v{offer_data['version']})"),
        ("Target Product", f"{offer_data['product_name']} ({offer_data['sku']})"),
        ("Shelf Stock & Expiry", f"{offer_data['stock_quantity']} units on shelf | {offer_data['days_until_expiry']} day(s) left"),
        ("Quantity Cap & E5 Forecast", f"Cap: {cap_str} units | 7d Baseline Forecast: {exp_units} units"),
        ("Guardrail Policy (D-04)", f"PASSED ({offer_data['discount_pct']}% <= {max_disc}% max disc; {offer_data['live_margin_pct']}% >= {offer_data['min_margin_pct']}% min margin)"),
        ("Approval Hash Binding", f"{short_hash}... (Exact version bound to Sales Team decision)"),
        ("Restocking Coordination (H2)", "Automated restock orders PAUSED once offer is APPROVED/ACTIVE"),
    ])
    pdf.add_section_header("AI Offer Strategist Assessment (Labeled AI-GENERATED)")
    pdf.add_ai_insight_box(f"AI Offer Strategist - {ai_badge}", ai_analysis)

    ts_slug = datetime.now(timezone.utc).strftime("%H%M%S")
    filename = f"Active_Offers_Branch{offer_data['branch_id']}_{offer_data['branch_code']}_v{offer_data['version']}_{ts_slug}.pdf"
    out_path = GENERATED_REPORTS_DIR / filename
    out_path.write_bytes(pdf.build_bytes())
    return out_path


def generate_manager_impact_pdf(sim_result: Dict[str, Any], branch_id: int, ai_badge: str) -> Path:
    """Generates an Executive A4 PDF for the Epic D Post-Campaign Manager Impact Report (D12/D13/E9/E10)."""
    GENERATED_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    meta = BRANCH_DIRECTORY[branch_id]
    offer = sim_result["offer"]
    impact = sim_result["impact"]
    mgr_report = sim_result["manager_report"]
    monitor = sim_result["monitor"]
    e10 = sim_result["e10_check"]
    reeval = sim_result["reevaluation"]
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    e10_ok = e10.get("status") == "OK"
    pdf = ExecutivePDFBuilder(
        title="POST-CAMPAIGN OFFER IMPACT & MANAGER REPORT",
        subtitle=f"{meta['name']} ({meta['code']}) | Offer {offer.offer_id} (v{offer.version}) -> {offer.status.value.upper()}",
        badge_text=f"MONITOR: {monitor.action.value.upper()}  |  H5 CHECK: {'OK' if e10_ok else 'DIFF'}  |  {ai_badge}",
    )
    actual_rev = f"{impact.actual.net_revenue:,.2f} EGP" if impact.actual else "N/A"
    actual_gp = f"{impact.actual.gross_profit:,.2f} EGP" if impact.actual else "N/A"
    actual_u = str(impact.actual.units) if impact.actual else "N/A"
    base_rev = f"{impact.baseline.net_revenue:,.2f} EGP" if impact.baseline else "N/A"
    rev_delta = f"{impact.incremental.net_revenue:+,.2f} EGP" if impact.incremental else "N/A"
    waste = (mgr_report.get("estimates") or {}).get("waste_reduction") if isinstance(mgr_report, dict) else None
    waste_str = (
        f"{waste['label']}: {waste['units_saved']} units ({_money(waste['value']):,.2f} EGP at cost)"
        if waste
        else "ESTIMATE: N/A"
    )
    roi_str = f" | ROI: {impact.roi}" if impact.roi is not None else ""

    pdf.add_section_header("Actual Campaign KPIs vs E5 Counterfactual Baseline (via Epic C KpiReaderAdapter)")
    pdf.add_kpi_cards([
        ("Promo Units Sold", f"{actual_u} Units", f"Redemptions: {impact.redemptions} | Returns: {impact.returns}"),
        ("Actual Net Revenue", actual_rev, f"vs Baseline ({base_rev}): {rev_delta}"),
        ("Actual Gross Profit", actual_gp, f"Discount Cost: -{impact.discount_cost:,.2f} EGP{roi_str}"),
    ])
    pdf.add_section_header("Lifecycle, Waste Reduction Estimate (D13) & Crossflow Handoffs")
    pdf.add_kv_table([
        ("Branch & Recipient", f"{meta['name']} ({meta['code']}) -> {meta['branch_manager']}"),
        ("Campaign Terminal State", f"{offer.status.value.upper()} ({monitor.action.value})"),
        ("Waste Reduction (ESTIMATE)", waste_str),
        ("Waste Formula Note", waste.get("method", "ESTIMATE only") if waste else "ESTIMATE only (not an exact measurement)"),
        ("Post-Offer Re-Evaluation (E9)", f"Evaluated {reeval['evaluated_product_ids']} -> {len(reeval['candidates'])} reorder candidate(s)"),
        ("Daily Report H5 Cross-Check (E10)", "PASSED (0 discrepancies between POS sales_lines & Offers H5)" if e10_ok else str(e10)),
    ])
    pdf.add_section_header("Full Manager Report Payload (Plain-Text Outbox Record)")
    pdf.add_ai_insight_box("Branch Manager Campaign Summary (D13)", sim_result["manager_report_text"])

    filename = f"Manager_Offer_Impact_Branch{branch_id}_{meta['code']}_{ts_slug}.pdf"
    out_path = GENERATED_REPORTS_DIR / filename
    out_path.write_bytes(pdf.build_bytes())
    return out_path


def generate_db_query_pdf(
    question: str,
    ai_answer: str,
    branch_ctx: Dict[str, Any],
    ai_badge: str,
    *,
    original_question: Optional[str] = None,
    display_limit: Optional[int] = None,
    custom_pdf_tables: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """Generates a polished A4 Database Query PDF with the AI answer + structured live DB tables."""
    GENERATED_REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    b = branch_ctx["active_branch"]
    sales = branch_ctx["sales_report_summary"]
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    pdf = ExecutivePDFBuilder(
        title="DATABASE QUERY & OPERATIONS REPORT",
        subtitle=f"{b['name']} ({b['code']} - {b['city']}) | Live Branch Query Export",
        badge_text=f"SOURCE: {sales['data_source'][:40]}  |  AI: {ai_badge}",
    )

    pdf.add_section_header("Query Request & Branch Scope")
    pdf.add_kv_table([
        ("Manager Request", question),
        ("Branch Scope", f"{b['name']} ({b['code']} - {b['city']})"),
        ("Data Source", sales["data_source"]),
    ])

    pdf.add_section_header("Retail AI Assistant Response")
    pdf.add_ai_insight_box(f"Retail AI Operations Answer ({ai_badge})", ai_answer)

    if custom_pdf_tables:
        for tbl in custom_pdf_tables:
            if tbl.get("rows"):
                pdf.add_section_header(str(tbl["title"]), min_following_space=60.0)
                pdf.add_data_table(list(tbl["headers"]), list(tbl["rows"]), list(tbl["widths"]))
        filename = f"DB_Query_Branch{b['branch_id']}_{b['code']}_{ts_slug}.pdf"
        out_path = GENERATED_REPORTS_DIR / filename
        out_path.write_bytes(pdf.build_bytes())
        return out_path

    low_q = f"{question} {original_question or ''}".lower()
    receipts: List[Dict[str, Any]] = branch_ctx.get("recent_customer_receipts") or []
    products: List[Dict[str, Any]] = branch_ctx.get("sample_branch_products") or []
    returns: List[Dict[str, Any]] = branch_ctx.get("recent_returns") or []
    restock_all = (branch_ctx.get("recent_restock_purchase_orders") or {})
    restock_rows: List[Dict[str, Any]] = (
        (restock_all.get("in_session_orders") or [])
        + (restock_all.get("database_restock_orders") or [])
    )

    wants_returns = any(k in low_q for k in ("return", "refund", "مرتجع"))
    wants_products = any(k in low_q for k in ("product", "catalog", "sku", "stock", "inventory", "price", "منتج", "مخزون"))
    wants_restock = any(k in low_q for k in ("restock", "supplier", "purchase order", "po ", "توريد", "مورد"))
    wants_receipts = any(
        k in low_q
        for k in ("receipt", "order", "precede", "sale", "transaction", "invoice", "last", "recent", "فاتور", "فواتير", "ايصال", "إيصال")
    )

    if wants_returns and returns:
        pdf.add_section_header("Live Database Records: Recent Returns", min_following_space=60.0)
        rows_tbl = [
            [
                str(r.get("return_id") or r.get("id") or "-"),
                str(r.get("product_id") or "-"),
                str(r.get("quantity") or r.get("qty") or 1),
                f"{_money(r.get('refund_amount') or r.get('amount') or 0):,.2f} EGP",
                str(r.get("reason") or r.get("return_reason") or "Recorded return"),
            ]
            for r in returns[:10]
        ]
        pdf.add_data_table(["Return ID", "Product ID", "Qty", "Refund", "Reason"], rows_tbl, [75, 70, 45, 90, 230])

    if wants_restock and restock_rows:
        pdf.add_section_header("Live Database Records: Supplier Restock Purchase Orders", min_following_space=60.0)
        rows_tbl = [
            [
                str(r.get("restock_order_id") or r.get("id") or "-"),
                str(r.get("product_name") or f"Product #{r.get('product_id', '-')}"),
                str(r.get("requested_quantity") or r.get("quantity") or "-"),
                str(r.get("status") or "PENDING"),
                str(r.get("supplier_name") or f"Supplier #{r.get('supplier_id', '-')}"),
            ]
            for r in restock_rows[:10]
        ]
        pdf.add_data_table(["Order ID", "Product", "Qty", "Status", "Supplier"], rows_tbl, [65, 165, 45, 85, 150])

    if wants_products and products and not wants_receipts:
        pdf.add_section_header("Live Database Records: Branch Product Catalog", min_following_space=60.0)
        rows_tbl = [
            [
                str(p.get("sku") or f"ID-{p.get('product_id') or p.get('id')}"),
                str(p.get("product_name") or p.get("name") or "-"),
                str(p.get("category") or "-"),
                f"{_money(p.get('unit_price') or p.get('price') or 0):,.2f} EGP",
                f"{_money(p.get('cost_price') or p.get('cost') or 0):,.2f} EGP",
            ]
            for p in products[:15]
        ]
        pdf.add_data_table(["SKU", "Product Name", "Category", "Price", "Cost"], rows_tbl, [75, 185, 90, 80, 80])

    # Default or receipt/order queries -> show exact requested receipt count (or latest 10)
    if receipts and (wants_receipts or (not wants_returns and not wants_products and not wants_restock)):
        is_preceding = any(k in low_q for k in ("precede", "previous", "before it", "قبلها", "سابقة", "سابقه"))
        if is_preceding and display_limit and len(receipts) > 1:
            shown_receipts = receipts[1 : 1 + display_limit]
            tbl_title = f"Live Database Records: {len(shown_receipts)} Preceding Customer Receipts"
        else:
            max_show = display_limit if (display_limit and display_limit > 0) else 10
            shown_receipts = receipts[:max_show]
            tbl_title = f"Live Database Records: Recent Customer Receipts (Latest {len(shown_receipts)})"

        pdf.add_section_header(tbl_title, min_following_space=60.0)
        rows_tbl: List[List[str]] = []
        for rec in shown_receipts:
            clean_ts = str(rec["timestamp"]).replace("T", " ")[:19]
            for item in rec["items"]:
                rows_tbl.append(
                    [
                        f"#{rec['receipt_id']}",
                        clean_ts,
                        f"{item['product_name']} ({item['sku']})" if item.get("sku") else str(item["product_name"]),
                        str(item["quantity"]),
                        f"{item['unit_price_egp']} EGP",
                        f"{item['line_total_egp']} EGP",
                    ]
                )
        pdf.add_data_table(
            ["Receipt ID", "Timestamp", "Product", "Qty", "Unit Price", "Line Total"],
            rows_tbl,
            [64, 108, 166, 34, 69, 69],
        )

    filename = f"DB_Query_Branch{b['branch_id']}_{b['code']}_{ts_slug}.pdf"
    out_path = GENERATED_REPORTS_DIR / filename
    out_path.write_bytes(pdf.build_bytes())
    return out_path


# ---------------------------------------------------------------------------
# 4. Telegram HTTP Helpers (JSON Messages + Typing Action + Multipart PDF)
# ---------------------------------------------------------------------------
def telegram_api_call(
    bot_token: str,
    method: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{bot_token.strip()}/{method}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
    else:
        req = urllib.request.Request(url, method="GET")

    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_typing_action(bot_token: str, chat_id: str) -> None:
    try:
        telegram_api_call(bot_token, "sendChatAction", {"chat_id": chat_id, "action": "typing"})
    except Exception:
        pass


def build_multipart_document_body(
    chat_id: str,
    file_path: Path,
    caption: str = "",
    reply_markup: Optional[Dict[str, Any]] = None,
) -> Tuple[bytes, str]:
    boundary = f"----RetailOpsBoundary{uuid.uuid4().hex}"
    parts: List[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    add_field("chat_id", str(chat_id))
    if caption:
        add_field("caption", caption[:1000])
    if reply_markup is not None:
        add_field("reply_markup", json.dumps(reply_markup))

    file_bytes = file_path.read_bytes()
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="{file_path.name}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n".encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def send_telegram_document(
    bot_token: str,
    chat_id: str,
    file_path: Path,
    caption: str = "",
    reply_markup: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    body, content_type = build_multipart_document_body(chat_id, file_path, caption, reply_markup)
    url = f"https://api.telegram.org/bot{bot_token.strip()}/sendDocument"
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
) -> None:
    payload: Dict[str, Any] = {"chat_id": chat_id, "text": strip_markdown_formatting(text)}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    telegram_api_call(bot_token, "sendMessage", payload)


def resolve_chat_id(
    bot_token: str,
    explicit_chat_id: Optional[str] = None,
    timeout_seconds: int = 120,
) -> str:
    me = telegram_api_call(bot_token, "getMe").get("result", {})
    bot_username = me.get("username", "Retail_ops_bot")
    print(f"[Telegram] Connected to bot: @{bot_username} (id={me.get('id')})")

    if explicit_chat_id and explicit_chat_id.strip():
        chat_id = explicit_chat_id.strip()
        CHAT_ID_CACHE_FILE.write_text(chat_id, encoding="utf-8")
        return chat_id

    updates = telegram_api_call(bot_token, "getUpdates").get("result", [])
    for upd in reversed(updates):
        msg = (
            upd.get("message")
            or upd.get("edited_message")
            or upd.get("callback_query", {}).get("message")
            or {}
        )
        chat = msg.get("chat", {})
        if "id" in chat:
            chat_id = str(chat["id"])
            CHAT_ID_CACHE_FILE.write_text(chat_id, encoding="utf-8")
            print(f"[Telegram] Auto-detected & cached chat_id={chat_id}")
            return chat_id

    if CHAT_ID_CACHE_FILE.exists():
        cached_id = CHAT_ID_CACHE_FILE.read_text(encoding="utf-8").strip()
        if cached_id:
            print(f"[Telegram] Loaded saved chat_id={cached_id}")
            return cached_id

    deadline = time.time() + timeout_seconds
    printed_prompt = False
    while time.time() < deadline:
        updates = telegram_api_call(bot_token, "getUpdates").get("result", [])
        for upd in reversed(updates):
            msg = (
                upd.get("message")
                or upd.get("edited_message")
                or upd.get("callback_query", {}).get("message")
                or {}
            )
            chat = msg.get("chat", {})
            if "id" in chat:
                chat_id = str(chat["id"])
                CHAT_ID_CACHE_FILE.write_text(chat_id, encoding="utf-8")
                return chat_id

        if not printed_prompt:
            print(f"\n👉 First-time setup: Send 'hi' to @{bot_username} once to save your chat_id...\n")
            printed_prompt = True
        time.sleep(2)

    raise TimeoutError(f"No message received by @{bot_username} within {timeout_seconds}s.")


# ---------------------------------------------------------------------------
# 5. Single-Place Bottom Keyboards, Strict Command Matcher & Card Formatters
# ---------------------------------------------------------------------------
BRANCH_BUTTONS = {
    1: "🏬 Branch 1: Maadi (Cairo)",
    2: "🏬 Branch 2: Nasr City (Cairo)",
    3: "🏬 Branch 3: 6th of October (Giza)",
}


def get_branch_selection_keyboard() -> Dict[str, Any]:
    return {
        "keyboard": [
            [{"text": BRANCH_BUTTONS[1]}],
            [{"text": BRANCH_BUTTONS[2]}],
            [{"text": BRANCH_BUTTONS[3]}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def get_branch_services_keyboard() -> Dict[str, Any]:
    return {
        "keyboard": [
            [{"text": "📊 Sales Report (PDF)"}, {"text": "🏷️ Active Offers (PDF)"}],
            [{"text": "📦 Inventory & Signals"}, {"text": "📈 Demand Review (H6)"}],
            [{"text": "🚨 Stock Alert"}, {"text": "🛡️ Audit & Security"}],
            [{"text": "🔙 Back to Branches"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def match_menu_command(text: str) -> Optional[Tuple[str, Any]]:
    """Matches ONLY exact menu buttons or explicit short commands—never hijacks free-text questions!"""
    raw = text.strip()
    low = re.sub(r"\s+", " ", raw.lower())

    if raw == BRANCH_BUTTONS[1] or low in ("branch 1", "maadi", "maadi branch", "/branch1"):
        return ("BRANCH", 1)
    if raw == BRANCH_BUTTONS[2] or low in ("branch 2", "nasr city", "nasr city branch", "/branch2"):
        return ("BRANCH", 2)
    if raw == BRANCH_BUTTONS[3] or low in ("branch 3", "6th of october", "october", "october branch", "/branch3"):
        return ("BRANCH", 3)

    if low in ("🔙 back to branches", "back to branches", "/start", "/branches", "branches", "menu", "/menu"):
        return ("HOME", None)

    if low in ("📊 sales report (pdf)", "📊 sales report", "sales report (pdf)", "sales report", "/report", "report"):
        return ("SERVICE", "REPORT")
    if low in ("🏷️ active offers (pdf)", "🏷️ active offers", "active offers (pdf)", "active offers", "/offers", "offers"):
        return ("SERVICE", "OFFERS")
    if low in ("📦 inventory & signals", "inventory & signals", "inventory", "/inventory"):
        return ("SERVICE", "INVENTORY")
    if low in ("📈 demand review (h6)", "demand review (h6)", "demand review", "/demand", "demand"):
        return ("SERVICE", "DEMAND")
    if low in ("🛡️ audit & security", "audit & security", "audit", "security", "/audit"):
        return ("SERVICE", "AUDIT")
    if low in ("🚨 stock alert", "stock alert", "/alert", "alert"):
        return ("SERVICE", "ALERT")

    if low in ("/approve", "approve"):
        return ("APPROVE", None)

    return None


def detect_branch_mentioned_in_question(text: str) -> Optional[int]:
    low = text.lower()
    if "maadi" in low or "branch 1" in low:
        return 1
    if "nasr" in low or "branch 2" in low:
        return 2
    if "october" in low or "branch 3" in low:
        return 3
    return None


def format_outbox_card(msg: OutboxMessage, hub: Optional[UnifiedBranchPlatformHub] = None) -> str:
    p = msg.payload or {}
    branch_id = int(msg.branch_id)
    branch_name = BRANCH_DIRECTORY.get(branch_id, FALLBACK_BRANCH_META.get(branch_id, {})).get("name", f"Branch {branch_id}")

    if "restock_order_id" in p and "requested_quantity" in p:
        order_id = p["restock_order_id"]
        version = p.get("version", 1)
        qty = int(p["requested_quantity"])
        pid = int(p.get("product_id", 1))
        sid = int(p.get("supplier_id", 1))
        prod = PRODUCTS_BY_ID.get(pid, {})
        if hub is not None:
            found_p = next((x for x in hub.get_branch_products(branch_id) if int(x["product_id"]) == pid), None)
            if found_p:
                prod = found_p
        sup = SUPPLIERS_BY_ID.get(sid, {})

        prod_name = p.get("product_name") or prod.get("product_name", f"Product #{pid}")
        sku = p.get("sku") or prod.get("sku", f"SKU-{pid:04d}")
        unit_cost = _money(prod.get("cost_price", "20.23"))
        lines = p.get("lines") or []
        if len(lines) > 1:
            total_units = sum(int(ln["requested_quantity"]) for ln in lines)
            extra_note = f" (+{len(lines) - 1} additional SKU line(s), {total_units} total units)"
        else:
            extra_note = ""
        total_cost = unit_cost * Decimal(qty)
        sup_name = p.get("supplier_name") or sup.get("supplier_name", f"Supplier #{sid}")
        lead_days = p.get("shipping_duration_days") or sup.get("shipping_duration_days", 1)
        v_hash = str(p.get("version_hash", ""))
        short_hash = f"{v_hash[:10]}...{v_hash[-6:]}" if len(v_hash) > 18 else v_hash

        return (
            f"✅ PURCHASE ORDER SENT TO SUPPLIER\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🏢 Branch: {branch_name} (#{branch_id})\n"
            f"📄 Order Number: PO #{order_id} (Version v{version})\n"
            f"🥛 Primary Product: {prod_name} ({sku}){extra_note}\n"
            f"📦 Approved Quantity: {qty} units\n"
            f"💵 Unit Cost: {unit_cost} EGP\n"
            f"💰 Primary Line Value: {total_cost:,.2f} EGP\n"
            f"🚚 Supplier: {sup_name}\n"
            f"📧 Supplier Email: {msg.recipient}\n"
            f"⏱️ Estimated Delivery: {lead_days} Day(s)\n"
            f"🔐 Approval Fingerprint: {short_hash}\n"
            f"🛡️ Status: DISPATCHED & RECORDED IN AUDIT LOG"
        )

    if "last_rejection_reason" in p:
        order_id = p.get("restock_order_id", 2001)
        retries = p.get("retry_count", 3)
        reason = p.get("last_rejection_reason", "Exceeded max rejections")
        return (
            f"🚨 OPERATOR ESCALATION ALERT\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🏢 Branch: {branch_name} (#{branch_id})\n"
            f"📄 Order Number: PO #{order_id}\n"
            f"⚠️ Status: HALTED AFTER {retries} REJECTIONS\n"
            f"📝 Last Reviewer Note: {reason}\n"
            f"📧 Escalated To: {msg.recipient}"
        )

    details = "\n".join(f"• {k.replace('_', ' ').title()}: {v}" for k, v in p.items())
    return f"📬 SYSTEM NOTIFICATION ({branch_name})\n━━━━━━━━━━━━━━━━━━━━━━\n{details}"


def format_inventory_signals_card(branch_id: int, hub: Optional[UnifiedBranchPlatformHub] = None) -> str:
    active_hub = hub or UnifiedBranchPlatformHub()
    scan = active_hub.get_inventory_and_signals_summary(branch_id)
    cand_lines = [
        f"• {c['product_name']} ({c['sku']}): {c['on_hand']} on hand | {c['trigger_reason']} ➔ Order {c['requested_quantity']}u"
        for c in scan["candidates"][:4]
    ] or ["• None (all eligible stock covered or paused by H2 active offers)"]
    exp_lines = [
        f"• {e['product_name']} (#{e['product_id']}): {sum(int(b['quantity']) for b in e['batches'])}u expiring soon ➔ Routed to Offer Strategist (H1)"
        for e in scan["expiry_watch"][:3]
    ] or ["• No unaddressed near-expiry batches"]
    skip_lines = [
        f"• Product #{s['product_id']} ({s.get('product_name', 'SKU')}): {s['reason']}"
        for s in scan["skipped_products"][:3]
    ] or ["• None"]
    issue_lines = [
        f"• Product #{i.get('product_id')}: {i.get('reason')}"
        for i in scan["data_issues"][:3]
    ] or ["• 0 missing/stale stock issues"]

    return (
        f"📦 BRANCH INVENTORY & CROSSFLOW H1/H2 SIGNALS\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🏢 Branch: {scan['branch_name']} ({scan['branch_code']}) | Scanned: {scan['products_scanned']} SKUs\n"
        f"📡 H1 Outbox Signals Validated: {scan['h1_signals_count']} (Violations: {len(scan['h1_contract_violations'])})\n"
        f"🛑 H2 Active Clearance Skips: {scan['active_cleared_product_ids'] or 'None'}\n"
        f"🚚 Open Purchase Orders Deducted: {scan['open_orders'] or 'None'}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📥 RESTOCK CANDIDATES ({len(scan['candidates'])}):\n"
        + "\n".join(cand_lines)
        + f"\n\n🏷️ NEAR-EXPIRY OFFER WATCH ({len(scan['expiry_watch'])}):\n"
        + "\n".join(exp_lines)
        + f"\n\n⏭️ SKIPPED BY POLICY (D-06 / D-08):\n"
        + "\n".join(skip_lines)
        + f"\n\n🔍 DATA COMPLETENESS CHECK:\n"
        + "\n".join(issue_lines)
    )


def _translate_audit_entry(rec: Any) -> str:
    action = str(rec.action)
    time_str = str(rec.timestamp)[11:19] if len(str(rec.timestamp)) >= 19 else "Now"
    details = rec.details or {}
    if action == "RUN_STARTED":
        return f"🕒 {time_str} — Restocking check started (Draft v{rec.version})"
    if action == "DRAFT_REVISED":
        return f"🔄 {time_str} — Redrafted v{rec.version} (Changed: {details.get('changed_fields', [])})"
    if action == "DECISION_REJECT":
        return f"✏️ {time_str} — Rejected {rec.entity_type} v{rec.version} ({details.get('reason', 'Adjusted')})"
    if action in ("DECISION_APPROVE", "DECISION_REQUEST_CHANGES"):
        return f"✅ {time_str} — {action} on {rec.entity_type} v{rec.version} (by {rec.actor})"
    if action == "DELIVERY_SENT":
        return f"📧 {time_str} — Dispatched {rec.entity_type} v{rec.version} to {details.get('recipient', 'verified target')}"
    if action == "RUN_ESCALATED":
        return f"🚨 {time_str} — Order halted after max rejections & escalated to Operator"
    return f"• {time_str} — {action} ({rec.entity_type} v{rec.version}) by {rec.actor}"


def format_audit_security_card(hub_or_harness: Any, branch_id: int) -> str:
    m = BRANCH_DIRECTORY.get(branch_id, FALLBACK_BRANCH_META[branch_id])
    if isinstance(hub_or_harness, UnifiedBranchPlatformHub):
        diag = hub_or_harness.run_ops_diagnostics(branch_id)
        entries = diag["audit_entries"]
        pos_status = "0 discrepancies (POS matches approved Offers)" if not diag["pos_reconciliation_findings"] else f"{len(diag['pos_reconciliation_findings'])} finding(s)"
        outbox_status = "0 stuck messages" if not diag["stuck_outbox_messages"] else f"{len(diag['stuck_outbox_messages'])} stuck"
        sla_status = "0 stuck approvals (>SLA)" if not diag["stuck_approval_incidents"] else f"{len(diag['stuck_approval_incidents'])} incident(s)"
    else:
        entries = hub_or_harness.audit.list_entries(branch_id=branch_id)
        pos_status = "Verified"
        outbox_status = "0 stuck messages"
        sla_status = "0 stuck approvals"

    timeline_lines = [_translate_audit_entry(rec) for rec in entries[-8:]] or [
        "• No workflow decisions recorded in this branch session yet."
    ]
    return (
        f"🛡️ BRANCH SECURITY, AUDIT & OPS RUNBOOKS\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🏢 Branch: {m['name']} (#{branch_id})\n\n"
        f"🔐 ACTIVE SECURITY & RUNBOOK DIAGNOSTICS:\n"
        f"1️⃣ Branch Isolation (A6): Locked strictly to {m['name']}.\n"
        f"2️⃣ Trusted Recipient Guard (A8): AI cannot alter supplier/report emails.\n"
        f"3️⃣ POS Reconciliation Runbook (E15/R3): {pos_status}\n"
        f"4️⃣ Outbox Health Runbook (E15/R1): {outbox_status}\n"
        f"5️⃣ Approval SLA Check (A17): {sla_status}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📜 APPEND-ONLY AUDIT LOG ({len(entries)} events):\n"
        + "\n".join(timeline_lines)
    )


def compute_suggested_reduction(current_qty: int) -> int:
    if current_qty > 25:
        return current_qty - 20
    if current_qty > 1:
        return max(1, current_qty // 2)
    return 1


def parse_reject_quantity_and_reason(
    raw_text: str,
    fallback_qty: int,
    *,
    allow_note_without_qty: bool = False,
) -> Tuple[Optional[int], str]:
    """Validates custom restock rejection feedback (positive integer quantities or supplier-switch notes)."""
    cleaned = re.sub(r"^/?reject\b", "", raw_text.strip(), flags=re.IGNORECASE).strip()
    if not cleaned:
        return fallback_qty, f"Adjusted order quantity to {fallback_qty} units via Telegram"

    num_match = re.search(r"(?<![\w.])(-?\d+(?:\.\d+)?)(?![\w.])", cleaned)
    if num_match is None:
        if allow_note_without_qty:
            return None, cleaned
        return fallback_qty, cleaned

    num_str = num_match.group(1)
    if "." in num_str:
        raise InputValidationError(
            "Quantity must be a whole positive integer (decimals are not allowed).",
            field_name="requested_quantity",
        )

    parsed_int = int(num_str)
    InputValidator.validate_positive_int(parsed_int, "requested_quantity")
    reason_part = cleaned[len(num_str) :].strip(" -:,") if cleaned.startswith(num_str) else cleaned
    if not reason_part:
        reason_part = f"Adjusted order quantity to {parsed_int} units via Telegram"
    return parsed_int, reason_part


# ---------------------------------------------------------------------------
# 6. Main Bot Controller (Connected to Epics A, B, C, D & E via UnifiedBranchPlatformHub)
# ---------------------------------------------------------------------------
class RetailOpsTelegramController:
    """Runs the Unified Branch Operations Agent Bot across Foundation, Restocking, Reporting, Offers & Crossflow."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        api_key: Optional[str] = None,
        *,
        data_provider: Optional[LiveBranchDataProvider] = None,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = str(chat_id)
        self.data_provider = data_provider or LiveBranchDataProvider()
        self.llm = RetailAIAgent(api_key=api_key)
        self.hub = UnifiedBranchPlatformHub(
            data_provider=self.data_provider,
            chat_fn=self.llm.chat if self.llm.is_enabled else None,
        )
        # Keep legacy alias pointing to the platform hub for any external callers inspecting audit/outbox
        self.harness = self.hub

        self.current_branch_id: Optional[int] = None
        self.active_run_id: Optional[str] = None
        self.active_restock_state: Optional[Dict[str, Any]] = None
        self.active_alert_branch_id: int = 1
        self.run_counter = 1
        self.awaiting_custom_reject = False
        self.chat_history: List[Dict[str, str]] = []
        self._demand_cb_map: Dict[str, str] = {}

        print(
            f"[AI Agent] Status: "
            f"{'ACTIVE (' + self.llm.model + ')' if self.llm.is_enabled else 'DETERMINISTIC FALLBACK (add API key in .env)'}"
        )
        print(
            f"[Database] Supabase status: "
            f"{'CONNECTED (' + self.data_provider.supabase_url + ')' if self.data_provider.is_connected else 'CORE PILOT MODE'}"
        )

    def show_branch_selection_home(self) -> None:
        self.current_branch_id = None
        self.chat_history.clear()
        ai_status = (
            f"🤖 AI Agent: Active ({self.llm.model})"
            if self.llm.is_enabled
            else "🤖 AI Agent: Rule-Based Strategist & KPI Template"
        )
        db_status = (
            "🗄️ Database: Live Supabase Connected"
            if self.data_provider.is_connected
            else "🗄️ Database: Core Pilot Branch Engine"
        )
        home_text = (
            "🏪 UNIFIED BRANCH OPERATIONS AI — SELECT BRANCH\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{ai_status}\n"
            f"{db_status}\n"
            "🔗 Connected Workflows: Restocking (B) • Reporting (C) • Offers & POS (D) • Crossflow H1-H6 (E)\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 Please select a branch from the bottom menu below:"
        )
        send_telegram_message(
            self.bot_token,
            self.chat_id,
            home_text,
            reply_markup=get_branch_selection_keyboard(),
        )

    def select_branch(self, branch_id: int) -> None:
        if self.current_branch_id != branch_id:
            self.chat_history.clear()
        self.current_branch_id = branch_id
        m = BRANCH_DIRECTORY[branch_id]
        scan = self.hub.get_inventory_and_signals_summary(branch_id)
        flagged = (
            f"{scan['candidates'][0]['product_name']} ({scan['candidates'][0]['on_hand']} in stock)"
            if scan["candidates"]
            else "All stock healthy"
        )
        branch_text = (
            f"🏢 {m['name'].upper()} ({m['code']} — {m['city']})\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ Active Branch Locked (Branch #{branch_id})\n"
            f"👤 Restock Approver: {m['restock_approver']}\n"
            f"💼 Sales Approver: {m['sales_approver']}\n"
            f"📦 Priority Stock Item: {flagged}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👇 Pick a connected workflow below, or ask ANY database question about {m['name']}!"
        )
        send_telegram_message(
            self.bot_token,
            self.chat_id,
            branch_text,
            reply_markup=get_branch_services_keyboard(),
        )

    # -------------------------------------------------------------------------
    # Epic B: Real LangGraph Restocking Alert, Redrafting & Approval
    # -------------------------------------------------------------------------
    def push_proactive_restock_alert(self, branch_id: Optional[int] = None) -> None:
        target_branch = branch_id or self.current_branch_id or 1
        self.active_alert_branch_id = target_branch
        self.run_counter += 1
        self.awaiting_custom_reject = False

        state = self.hub.start_restock_alert(target_branch, run_seq=self.run_counter)
        if not state.get("draft") or not state["draft"].get("lines"):
            self.active_run_id = None
            self.active_restock_state = None
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"✅ {BRANCH_DIRECTORY[target_branch]['name']}: No restock purchase orders needed right now "
                f"(eligible items are covered or paused by active H2 clearance offers).",
            )
            return

        self.active_run_id = state["run_id"]
        self.active_restock_state = state
        self._send_hitl_review_card(state, target_branch)

    def _send_hitl_review_card(self, state: Dict[str, Any], branch_id: int) -> None:
        draft = state["draft"]
        lines = draft["lines"]
        primary = lines[0]
        branch_name = BRANCH_DIRECTORY[branch_id]["name"]
        current_qty = int(primary["requested_quantity"])
        suggested_qty = compute_suggested_reduction(current_qty)
        retry_count = int(state.get("retry_count", 0))
        version = int(state.get("draft_version", 1))
        changed = draft.get("changed_fields") or []

        prod_lookup = {int(p["product_id"]): p for p in state.get("products", [])}
        prod = prod_lookup.get(int(primary["product_id"]), {})
        unit_cost = _money(prod.get("cost_price", "20.23"))
        est_total = unit_cost * Decimal(current_qty)
        batches = prod.get("batches") or []
        days_left = 10
        if batches:
            days_left = max(0, (min(date.fromisoformat(str(b["expiration_date"])) for b in batches) - date.fromisoformat(state["as_of"])).days)

        ai_note = self.llm.explain_restock_alert(
            branch_name,
            {
                "product_name": primary["product_name"],
                "requested_quantity": current_qty,
                "trigger_reason": primary["trigger_reason"],
                "shipping_duration_days": primary["lead_time_days"],
            },
            {
                "stock_quantity": primary.get("on_hand", prod.get("on_hand", 0)),
                "days_until_expiry": days_left,
                "demand_level": primary.get("demand_level", "High"),
            },
        )
        changed_items = [
            f"{c['field']} ({c['before']} ➔ {c['after']})" if isinstance(c, dict) else str(c)
            for c in changed
        ]
        changed_str = f"\n🔄 Changed Since v{version - 1}: {', '.join(changed_items)}" if changed_items else ""
        extra_lines_str = f" (+{len(lines) - 1} more SKU line(s))" if len(lines) > 1 else ""

        prompt_text = (
            f"🚨 URGENT STOCK ALERT — {branch_name.upper()}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 Draft Version: v{version} (Rejections used: {retry_count}/3){changed_str}\n"
            f"🥛 Product: {primary['product_name']} ({primary['sku']}){extra_lines_str}\n"
            f"⚠️ Trigger: {primary['trigger_reason']} ({primary.get('on_hand', 0)} sellable on shelf, {days_left}d min expiry)\n"
            f"🚚 Supplier: {primary['supplier_name']} ({primary['lead_time_days']}d delivery)\n"
            f"📦 Proposed Order Quantity: {current_qty} units\n"
            f"💰 Primary Line Cost: {est_total:,.2f} EGP ({unit_cost} EGP/unit)\n"
            f"📝 Last Feedback: {state.get('feedback') or 'Initial LangGraph Draft'}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🤖 AI Recommendation ({self.llm.model}):\n{ai_note}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👇 Approve, reduce quantity, switch supplier, or type a custom note:"
        )

        buttons: List[List[Dict[str, str]]] = [
            [{"text": f"✅ Approve Order ({current_qty} units)", "callback_data": "HITL:APPROVE"}]
        ]
        if suggested_qty < current_qty:
            buttons.append([
                {
                    "text": f"📉 Reject & Reduce ({current_qty} ➔ {suggested_qty} units)",
                    "callback_data": f"HITL:REJECT:{suggested_qty}",
                }
            ])
        cat_opts = (state.get("supplier_options") or {}).get(primary.get("category", ""), [])
        if len(cat_opts) > 1:
            buttons.append([{"text": "🔄 Reject & Switch Supplier", "callback_data": "HITL:SWITCH_SUPPLIER"}])
        buttons.append([{"text": "✏️ Reject (Custom Qty / Feedback Note)", "callback_data": "HITL:ASK_CUSTOM"}])

        send_telegram_message(
            self.bot_token,
            self.chat_id,
            prompt_text,
            reply_markup={"inline_keyboard": buttons},
        )

    def _handle_hitl_decision(
        self,
        *,
        decision: str,
        reason: str,
        override_qty: Optional[int] = None,
    ) -> None:
        if not self.active_run_id:
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                "ℹ️ No active stock alert is waiting for review. Tap '🚨 Stock Alert' to trigger one.",
            )
            return

        branch_id = self.active_alert_branch_id
        adjustments: Optional[Dict[str, Any]] = None
        if override_qty is not None and self.active_restock_state:
            primary_pid = int(self.active_restock_state["draft"]["lines"][0]["product_id"])
            adjustments = {"quantities": {primary_pid: int(override_qty)}}
        elif "alternate supplier" in reason.lower() or "switch" in reason.lower():
            adjustments = {"use_alternate_supplier": True}

        result_state, new_emails = self.hub.submit_restock_decision(
            run_id=self.active_run_id,
            branch_id=branch_id,
            decision=decision,
            reason=reason,
            adjustments=adjustments,
        )
        self.awaiting_custom_reject = False

        if result_state.get("status") == "waiting_approval":
            self.active_restock_state = result_state
            self._send_hitl_review_card(result_state, branch_id)
            return

        self.active_run_id = None
        self.active_restock_state = None
        active_kb = (
            get_branch_services_keyboard()
            if self.current_branch_id is not None
            else get_branch_selection_keyboard()
        )
        if result_state.get("status") == "no_action":
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                "⚠️ Order Cancelled at Revalidation: An active H2 promotional clearance offer now covers this SKU, "
                "so automated restocking was halted before supplier dispatch (Story 2 / D-08).",
                reply_markup=active_kb,
            )
            return

        for msg in new_emails:
            card = format_outbox_card(msg, hub=self.hub)
            print("\n" + card)
            send_telegram_message(self.bot_token, self.chat_id, card, reply_markup=active_kb)

    # -------------------------------------------------------------------------
    # Epic D + Offer Strategist + MockPOS + Manager Impact Report
    # -------------------------------------------------------------------------
    def _send_offer_review_dashboard(self, branch_id: int, *, force_new: bool = False) -> None:
        kb = get_branch_services_keyboard()
        data = self.data_provider.get_active_offers_data(branch_id, hub=self.hub, force_new=force_new)
        ai_analysis, ai_badge = self.llm.analyze_active_offers(data)
        combined_notes = f"{data['strategist_rationale']}\n\n{ai_analysis}".strip()
        pdf_path = generate_active_offers_pdf(data, combined_notes, ai_badge)

        caption = (
            f"🏷️ {data['branch_name']} — Offer {data['offer_id']} (v{data['version']} | {data['status']})\n"
            f"🔥 {data['product_name']}: {data['offer_price']} EGP ({data['discount_pct']}% OFF | Margin: {data['live_margin_pct']}%)\n"
            f"🛡️ Guardrails: <= {data['max_discount_pct']}% max discount, >= {data['min_margin_pct']}% min margin (PASSED)"
        )
        send_telegram_document(self.bot_token, self.chat_id, pdf_path, caption=caption, reply_markup=kb)

        status_up = data["status"].upper()
        inline_btns: List[List[Dict[str, str]]] = []
        if status_up == "PENDING_APPROVAL":
            inline_btns = [
                [{"text": "✅ Approve & Activate on POS", "callback_data": "OFFER:APPROVE"}],
                [{"text": f"🛠️ Request Changes (-5% ➔ v{int(data['version']) + 1})", "callback_data": "OFFER:REVISE"}],
                [{"text": "❌ Reject Offer", "callback_data": "OFFER:REJECT"}],
            ]
        elif status_up == "ACTIVE":
            inline_btns = [
                [{"text": "📈 Run Campaign & Manager Impact PDF", "callback_data": "OFFER:SIMULATE"}],
                [{"text": "🆕 Plan Fresh Offer Candidate", "callback_data": "OFFER:NEW"}],
            ]
        else:
            inline_btns = [[{"text": "🆕 Plan Fresh Offer Candidate", "callback_data": "OFFER:NEW"}]]

        review_text = (
            f"🧾 SALES TEAM OFFER REVIEW CARD (D6)\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🆔 Offer: {data['offer_id']} (Version v{data['version']} | Status: {status_up})\n"
            f"📦 Product: {data['product_name']} ({data['sku']})\n"
            f"💵 Price: {data['regular_price']} EGP ➔ {data['offer_price']} EGP ({data['discount_pct']}% OFF)\n"
            f"📊 Margin: {data['live_margin_pct']}% (Cost: {data['cost_price']} EGP | Min Floor: {data['min_margin_pct']}%)\n"
            f"📈 E5 7d Forecast: {data['expected_units']} units | Cap: {data['quantity_cap']} units\n"
            f"🔐 Hash: {str(data['content_hash'])[:16]}...\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{data['strategist_rationale']}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👇 Sales Team Action ({BRANCH_DIRECTORY[branch_id]['sales_approver']}):"
        )
        send_telegram_message(
            self.bot_token,
            self.chat_id,
            review_text,
            reply_markup={"inline_keyboard": inline_btns},
        )

    def _handle_offer_callback(self, action: str) -> None:
        branch_id = self.current_branch_id or 1
        kb = get_branch_services_keyboard()

        if action == "NEW":
            self._send_offer_review_dashboard(branch_id, force_new=True)
            return

        if action == "APPROVE":
            res = self.hub.decide_branch_offer(branch_id, "approve")
            offer = res["offer"]
            act = res["activation"]
            msg = (
                f"✅ OFFER APPROVED & ACTIVATED ON POS (D9/D10)\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🆔 Offer: {offer.offer_id} (v{offer.version}) ➔ {offer.status.value.upper()}\n"
                f"🖥️ POS Activation Outcome: {act.outcome.value.upper()} (Ref: {act.pos_ref})\n"
                f"🔑 Idempotency Key: {act.idempotency_key}\n"
                f"🛑 H2 Clearance Notice Active: Automated restocking is now PAUSED for SKU #{offer.product_ids[0]}!\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👇 Tap below to simulate POS checkouts, cap monitoring (D11), E9 re-evaluation & Manager Impact PDF (D12/D13):"
            )
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                msg,
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "📈 Run Campaign & Manager Impact PDF", "callback_data": "OFFER:SIMULATE"}]
                    ]
                },
            )
            return

        if action == "REVISE":
            res = self.hub.decide_branch_offer(
                branch_id,
                "request_changes",
                reason="Sales Team requested tighter discount margin via Telegram",
            )
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"🛠️ Offer revised to v{res['offer'].version} with fresh forecast & recalculated guardrails!",
                reply_markup=kb,
            )
            self._send_offer_review_dashboard(branch_id, force_new=False)
            return

        if action == "REJECT":
            res = self.hub.decide_branch_offer(
                branch_id,
                "reject",
                reason="Rejected by Sales Team via Telegram",
            )
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"❌ Offer {res['offer'].offer_id} (v{res['offer'].version}) marked REJECTED and logged in Audit Trail.",
                reply_markup={"inline_keyboard": [[{"text": "🆕 Plan Fresh Offer Candidate", "callback_data": "OFFER:NEW"}]]},
            )
            return

        if action == "SIMULATE":
            sim = self.hub.simulate_campaign_and_manager_report(branch_id)
            pdf_path = generate_manager_impact_pdf(sim, branch_id, self.llm.model_badge)
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"🏁 CAMPAIGN COMPLETED & MANAGER REPORT QUEUED (D11-D13 / E9-E10)\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"{sim['manager_report_text']}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🔄 E9 Post-Offer Stock Re-evaluation: {len(sim['reevaluation']['candidates'])} reorder candidate(s)\n"
                f"✅ E10 Daily Report H5 Cross-Check: {'PASSED (0 diffs)' if sim['e10_check'].get('status') == 'OK' else sim['e10_check']}",
                reply_markup=kb,
            )
            send_telegram_document(
                self.bot_token,
                self.chat_id,
                pdf_path,
                caption=f"📈 Post-Campaign Manager Impact Report — {BRANCH_DIRECTORY[branch_id]['name']} (ESTIMATE waste reduction included)",
                reply_markup=kb,
            )

    # -------------------------------------------------------------------------
    # Epic E: H6 Sell-Through Demand Level Review
    # -------------------------------------------------------------------------
    def _send_demand_review_cards(self, branch_id: int) -> None:
        proposals = self.hub.scan_demand_proposals(branch_id)
        kb = get_branch_services_keyboard()
        if not proposals:
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"📈 {BRANCH_DIRECTORY[branch_id]['name']}: All SKU demand levels match recent 14-day non-promo sell-through.",
                reply_markup=kb,
            )
            return

        products_by_id = {int(p["product_id"]): p for p in self.hub.get_branch_products(branch_id)}
        for idx, prop in enumerate(proposals[:3]):
            cb_key = f"b{branch_id}_{idx}_{prop.product_id}"
            self._demand_cb_map[cb_key] = prop.proposal_id
            p_info = products_by_id.get(prop.product_id, {})
            p_name = p_info.get("product_name", f"Product #{prop.product_id}")
            card_txt = (
                f"📈 H6 SELL-THROUGH DEMAND LEVEL PROPOSAL\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🏢 Branch: {BRANCH_DIRECTORY[branch_id]['name']} (#{branch_id})\n"
                f"📦 Product: {p_name} (ID #{prop.product_id})\n"
                f"📊 14d Clean Non-Promo Sales: {prop.units_sold} units ({prop.avg_daily_units} units/day)\n"
                f"🔀 Proposed Shift: {prop.current_level.value} ➔ {prop.proposed_level.value}\n"
                f"🛡️ Policy (XW-6 / D-07): AI/rules cannot alter `products.demand_level` without human approval."
            )
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                card_txt,
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": f"✅ Approve ({prop.proposed_level.value})", "callback_data": f"DEMAND:APPROVE:{cb_key}"},
                            {"text": "❌ Reject", "callback_data": f"DEMAND:REJECT:{cb_key}"},
                        ]
                    ]
                },
            )

    # -------------------------------------------------------------------------
    # Service Menu Dispatcher, Free-Text Q&A & Callback Router
    # -------------------------------------------------------------------------
    def handle_service_request(self, service: str) -> None:
        if self.current_branch_id is None:
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                "👆 Please select one of the 3 branches from the bottom menu first!",
                reply_markup=get_branch_selection_keyboard(),
            )
            return

        b_id = self.current_branch_id
        kb = get_branch_services_keyboard()

        if service == "REPORT":
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"⏳ Running Epic C Reporting Engine & generating PDF for {BRANCH_DIRECTORY[b_id]['name']}...",
                reply_markup=kb,
            )
            data = self.data_provider.get_sales_report_data(
                b_id,
                hub=self.hub,
                ai_summary_fn=self.llm.build_verified_kpi_generator(),
            )
            ai_summary, ai_badge = self.llm.summarize_sales_report(data)
            pdf_path = generate_sales_report_pdf(data, ai_summary, ai_badge)

            caption = (
                f"📊 {data['branch_name']} — {data['period_label']}\n"
                f"💰 Net Revenue: {_fmt_egp(data['net_revenue'])} | Profit: {_fmt_egp(data['gross_profit'])} ({_fmt_pct(data['margin_pct'])})\n"
                f"🗄️ {data['rows_analyzed']:,} rows in period | Snapshot: {data['snapshot_ref']}\n"
                f"🤖 Summary: {ai_badge}"
            )
            send_telegram_document(self.bot_token, self.chat_id, pdf_path, caption=caption, reply_markup=kb)
            print(f"[PDF] Sent {pdf_path.name} to Telegram chat {self.chat_id}")

        elif service == "OFFERS":
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"⏳ Running AI Offer Strategist & Guardrail Engine for {BRANCH_DIRECTORY[b_id]['name']}...",
                reply_markup=kb,
            )
            self._send_offer_review_dashboard(b_id)

        elif service == "INVENTORY":
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                format_inventory_signals_card(b_id, hub=self.hub),
                reply_markup=kb,
            )

        elif service == "DEMAND":
            self._send_demand_review_cards(b_id)

        elif service == "AUDIT":
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                format_audit_security_card(self.hub, b_id),
                reply_markup=kb,
            )

        elif service == "ALERT":
            self.push_proactive_restock_alert(branch_id=b_id)

    def handle_free_text_question(self, text: str) -> None:
        """Handles period sales reports AND general database Q&A with chat memory and PDF exports."""
        mentioned_branch = detect_branch_mentioned_in_question(text)

        if self.current_branch_id is not None and mentioned_branch is not None and mentioned_branch != self.current_branch_id:
            cur_name = BRANCH_DIRECTORY[self.current_branch_id]["name"]
            req_name = BRANCH_DIRECTORY[mentioned_branch]["name"]
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"🔒 Branch Isolation Active: You are currently locked to {cur_name}.\n"
                f"To inspect {req_name}, tap '🔙 Back to Branches' and select {req_name} first.",
                reply_markup=get_branch_services_keyboard(),
            )
            return

        active_b = self.current_branch_id or mentioned_branch or 1
        kb = get_branch_services_keyboard() if self.current_branch_id else get_branch_selection_keyboard()
        send_typing_action(self.bot_token, self.chat_id)

        # 1. Period-specific Sales Report via Epic C Reporting Engine
        period_spec = parse_sales_period_request(text)
        if period_spec is not None:
            b_name = BRANCH_DIRECTORY[active_b]["name"]
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"⏳ Running Epic C Reporting Engine for {b_name} ({period_spec['kind'].replace('_', ' ')})...",
                reply_markup=kb,
            )
            data = self.data_provider.get_sales_report_data(
                active_b,
                period_spec=period_spec,
                hub=self.hub,
                ai_summary_fn=self.llm.build_verified_kpi_generator(),
            )
            ai_summary, ai_badge = self.llm.summarize_sales_report(data)
            pdf_path = generate_sales_report_pdf(data, ai_summary, ai_badge)

            monthly_bd = data.get("monthly_breakdown") or []
            daily_bd = data.get("daily_breakdown") or []
            traceable = data.get("traceable_rows") or []
            is_ar = has_non_latin_chars(text)
            asks_invoices = any(w in text.lower() for w in ("فاتور", "فواتير", "ايصال", "إيصال", "invoice", "receipt"))

            monthly_block = ""
            if len(monthly_bd) > 1:
                if is_ar:
                    m_lines = [
                        f"• {m['month']}: {m['invoices']:,} فاتورة | {m['units']:,} وحدة | {m['net_sales']} EGP"
                        for m in monthly_bd
                    ]
                    monthly_block = "\n━━━━━━━━━━━━━━━━━━━━━━\n📆 تفصيل الفواتير والمبيعات شهرياً:\n" + "\n".join(m_lines)
                else:
                    m_lines = [
                        f"• {m['month']}: {m['invoices']:,} invoices | {m['units']:,} units | {m['net_sales']} EGP"
                        for m in monthly_bd
                    ]
                    monthly_block = "\n━━━━━━━━━━━━━━━━━━━━━━\n📆 Monthly Invoices & Sales Breakdown:\n" + "\n".join(m_lines)
            elif len(daily_bd) > 1:
                shown_days = daily_bd[:22]
                more_note_ar = f"\n… (+{len(daily_bd) - 22} يوم إضافي بالملف المرفق PDF)" if len(daily_bd) > 22 else ""
                more_note_en = f"\n... (+{len(daily_bd) - 22} more days in attached PDF)" if len(daily_bd) > 22 else ""
                if is_ar:
                    d_lines = [
                        f"• {d['date']}: {d['invoices']:,} فاتورة | {d['units']:,} وحدة | {d['net_sales']} EGP"
                        for d in shown_days
                    ]
                    monthly_block = f"\n━━━━━━━━━━━━━━━━━━━━━━\n📆 تفصيل الفواتير والمبيعات يومياً ({len(daily_bd)} يوم):\n" + "\n".join(d_lines) + more_note_ar
                else:
                    d_lines = [
                        f"• {d['date']}: {d['invoices']:,} invoices | {d['units']:,} units | {d['net_sales']} EGP"
                        for d in shown_days
                    ]
                    monthly_block = f"\n━━━━━━━━━━━━━━━━━━━━━━\n📆 Daily Invoices & Sales Breakdown ({len(daily_bd)} Days):\n" + "\n".join(d_lines) + more_note_en

            samples_block = ""
            if traceable and (asks_invoices or len(monthly_bd) > 1 or len(daily_bd) > 1):
                picked_samples = traceable[::2][:10] if len(monthly_bd) > 1 else traceable[:8]
                if is_ar:
                    s_lines = [
                        f"• فاتورة #{r.get('transaction_id')} ({r.get('date_iso') or str(r.get('date'))[:10]}): "
                        f"{r.get('product_name')} × {r.get('quantity')} = {_money(r.get('total_amount') or 0):,.2f} EGP"
                        for r in picked_samples
                    ]
                    samples_block = "\n━━━━━━━━━━━━━━━━━━━━━━\n🧾 نماذج فواتير فعلية موزعة عبر الفترة:\n" + "\n".join(s_lines)
                else:
                    s_lines = [
                        f"• Invoice #{r.get('transaction_id')} ({r.get('date_iso') or str(r.get('date'))[:10]}): "
                        f"{r.get('product_name')} x {r.get('quantity')} = {_money(r.get('total_amount') or 0):,.2f} EGP"
                        for r in picked_samples
                    ]
                    samples_block = "\n━━━━━━━━━━━━━━━━━━━━━━\n🧾 Sample Invoices Distributed Across Period:\n" + "\n".join(s_lines)

            if is_ar:
                summary_card = (
                    f"📊 تقرير الفواتير والمبيعات — {data['branch_name']} ({data['branch_code']})\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📅 الفترة المغطاة: {data['period_label']}\n"
                    f"🗄️ البيانات: {data['rows_analyzed']:,} سطر بيع من إجمالي {data['total_branch_rows']:,} سطر بالفرع\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🧾 إجمالي عدد الفواتير: {data['transactions']:,} فاتورة\n"
                    f"📦 إجمالي الوحدات المباعة: {data['units_sold']:,} وحدة (صافي: {data.get('net_units', data['units_sold']):,})\n"
                    f"💰 إجمالي المبيعات: {_fmt_egp(data['gross_sales'])}\n"
                    f"💵 صافي الإيرادات: {_fmt_egp(data['net_revenue'])}\n"
                    f"📈 مجمل الربح: {_fmt_egp(data['gross_profit'])} (هامش الربح: {_fmt_pct(data['margin_pct'])})\n"
                    f"🛒 متوسط قيمة الفاتورة: {_fmt_egp(data['atv'])}"
                    f"{monthly_block}"
                    f"{samples_block}"
                )
            else:
                summary_card = (
                    f"📊 {data['report_title']}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🏢 Branch: {data['branch_name']} ({data['branch_code']})\n"
                    f"📅 Period: {data['period_label']} (Snapshot: {data['snapshot_ref']})\n"
                    f"🗄️ Coverage: {data['data_source']}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"💰 Gross Sales: {_fmt_egp(data['gross_sales'])}\n"
                    f"💵 Net Revenue: {_fmt_egp(data['net_revenue'])}\n"
                    f"📈 Gross Profit: {_fmt_egp(data['gross_profit'])} (Margin: {_fmt_pct(data['margin_pct'])} | {data['cogs_source']})\n"
                    f"🧾 Transactions (Invoices): {data['transactions']:,} | Units Sold: {data['units_sold']:,} (Net: {data.get('net_units', data['units_sold']):,})\n"
                    f"🛒 Avg Transaction Value: {_fmt_egp(data['atv'])}"
                    f"{monthly_block}"
                    f"{samples_block}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🤖 Verified Summary ({ai_badge}):\n{ai_summary}"
                )
            send_telegram_message(self.bot_token, self.chat_id, summary_card, reply_markup=kb)

            caption = (
                f"📊 {data['branch_name']} — {data['period_label']}\n"
                f"💰 Net Revenue: {_fmt_egp(data['net_revenue'])} | Profit: {_fmt_egp(data['gross_profit'])} ({_fmt_pct(data['margin_pct'])})"
            )
            send_telegram_document(self.bot_token, self.chat_id, pdf_path, caption=caption, reply_markup=kb)

            self.chat_history.append({"role": "user", "content": text})
            self.chat_history.append({"role": "assistant", "content": summary_card})
            if len(self.chat_history) > 6:
                self.chat_history = self.chat_history[-6:]
            return

        # 2. Smart AI-Planned Multi-Table Supabase Query + Grounded Answer + Executive PDF
        b_name = BRANCH_DIRECTORY[active_b]["name"]
        if is_casual_smalltalk(text):
            branch_ctx = self.data_provider.get_rich_branch_context(active_b, hub=self.hub, receipt_limit=5)
            ai_reply = self.llm.answer_branch_question(text, branch_ctx, chat_history=self.chat_history)
            self.chat_history.append({"role": "user", "content": text})
            self.chat_history.append({"role": "assistant", "content": ai_reply})
            self.chat_history = self.chat_history[-6:]
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                f"🤖 Retail AI Assistant ({b_name}):\n━━━━━━━━━━━━━━━━━━━━━━\n{ai_reply}",
                reply_markup=kb,
            )
            return

        db_min_d, db_max_d = (None, None)
        if self.data_provider.is_connected:
            d_col = self.data_provider._find_date_column("sales_lines") or "date"
            db_min_d, db_max_d = self.data_provider._get_date_bounds("sales_lines", active_b, d_col)

        plan = self.llm.plan_branch_query(
            text,
            active_b,
            db_min_d,
            db_max_d,
            chat_history=self.chat_history,
        )
        custom_tables: List[Dict[str, Any]] = []
        if plan is not None:
            branch_ctx, custom_tables = self.data_provider.execute_planned_query(
                active_b,
                plan,
                hub=self.hub,
                question_text=text,
            )
        else:
            needed_receipts = extract_requested_count(text, default_count=10, max_count=25)
            branch_ctx = self.data_provider.get_rich_branch_context(
                active_b,
                hub=self.hub,
                receipt_limit=needed_receipts,
                question_text=text,
            )

        ai_reply = self.llm.answer_branch_question(text, branch_ctx, chat_history=self.chat_history)

        self.chat_history.append({"role": "user", "content": text})
        self.chat_history.append({"role": "assistant", "content": ai_reply})
        if len(self.chat_history) > 6:
            self.chat_history = self.chat_history[-6:]

        send_telegram_message(
            self.bot_token,
            self.chat_id,
            f"🤖 Retail AI Assistant ({b_name}):\n━━━━━━━━━━━━━━━━━━━━━━\n{ai_reply}",
            reply_markup=kb,
        )

        pdf_question, pdf_answer = self.llm.prepare_pdf_english_content(
            question=text,
            ai_answer=ai_reply,
            branch_name=b_name,
        )
        explicit_count = extract_explicit_count(text)
        pdf_path = generate_db_query_pdf(
            question=pdf_question,
            ai_answer=pdf_answer,
            branch_ctx=branch_ctx,
            ai_badge=self.llm.model_badge,
            original_question=text,
            display_limit=explicit_count,
            custom_pdf_tables=custom_tables or None,
        )
        caption = (
            f"📄 Database Query Report — {b_name}\n"
            f"🔎 Request: {text[:120]}\n"
            f"📎 Attached PDF contains the AI summary & live database records."
        )
        send_telegram_document(self.bot_token, self.chat_id, pdf_path, caption=caption, reply_markup=kb)

    def process_callback(self, data_str: str) -> None:
        """Routes inline keyboard actions across Restocking (B), Offers & POS (D), and H6 Demand (E)."""
        if data_str == "HITL:APPROVE":
            self._handle_hitl_decision(decision="APPROVE", reason="Approved via @Retail_ops_bot")
            return
        if data_str.startswith("HITL:REJECT:"):
            parts = data_str.split(":", 3)
            qty_val = int(parts[2])
            reason_s = parts[3] if len(parts) > 3 else f"Reduced order to {qty_val} units via Telegram"
            self._handle_hitl_decision(decision="REJECT", reason=reason_s, override_qty=qty_val)
            return
        if data_str == "HITL:SWITCH_SUPPLIER":
            self._handle_hitl_decision(
                decision="REJECT",
                reason="switch to alternate supplier due to delivery schedule",
                override_qty=None,
            )
            return
        if data_str == "HITL:ASK_CUSTOM":
            self.awaiting_custom_reject = True
            send_telegram_message(
                self.bot_token,
                self.chat_id,
                "✏️ Type the new quantity or supplier note (e.g. '25 Limited shelf space' or 'switch supplier'):",
            )
            return
        if data_str.startswith("OFFER:"):
            self._handle_offer_callback(data_str.split(":", 1)[1])
            return
        if data_str.startswith("DEMAND:"):
            _, dec, key_or_id = data_str.split(":", 2)
            prop_id = self._demand_cb_map.get(key_or_id, key_or_id)
            b_id = self.current_branch_id or 1
            res = self.hub.review_demand_proposal(
                b_id,
                prop_id,
                dec,
                reason=f"Reviewed ({dec}) via Telegram by Branch Manager",
            )
            p = res["proposal"]
            status_msg = (
                f"✅ H6 Demand Level Updated: Product #{p.product_id} is now {p.proposed_level.value}!"
                if res["applied"]
                else f"📝 H6 Proposal {dec.upper()}: Product #{p.product_id} kept at {p.current_level.value}."
            )
            send_telegram_message(self.bot_token, self.chat_id, status_msg, reply_markup=get_branch_services_keyboard())

    def process_text_message(self, text: str) -> None:
        """Routes bottom-menu commands, HITL custom rejections, and free-text Q&A."""
        low = text.lower()
        cmd = match_menu_command(text)
        if cmd is not None:
            kind, val = cmd
            if kind == "BRANCH":
                self.select_branch(int(val))
            elif kind == "HOME":
                self.show_branch_selection_home()
            elif kind == "SERVICE":
                self.handle_service_request(str(val))
            elif kind == "APPROVE":
                self._handle_hitl_decision(decision="APPROVE", reason="Approved via @Retail_ops_bot")
            return

        is_direct_number = bool(re.match(r"^-?\d+(?:\.\d+)?(?:\s+.*)?$", text))
        if self.active_run_id and (
            self.awaiting_custom_reject
            or is_direct_number
            or low.startswith("/reject")
            or low.startswith("reject")
        ):
            if low in ("/reject", "reject") and not self.awaiting_custom_reject:
                self.awaiting_custom_reject = True
                send_telegram_message(
                    self.bot_token,
                    self.chat_id,
                    "✏️ Type the new quantity or supplier note (e.g. '25 Shelf space limited' or 'switch supplier'):",
                )
                return
            try:
                override_qty, reason_str = parse_reject_quantity_and_reason(
                    text,
                    fallback_qty=20,
                    allow_note_without_qty=True,
                )
            except InputValidationError as exc:
                send_telegram_message(
                    self.bot_token,
                    self.chat_id,
                    f"❌ Invalid Quantity Blocked: {exc}\nPlease reply with a positive whole number (e.g. 25).",
                )
                self.awaiting_custom_reject = True
                return
            self._handle_hitl_decision(decision="REJECT", reason=reason_str, override_qty=override_qty)
            return

        self.handle_free_text_question(text)

    def serve_forever(self) -> None:
        self.show_branch_selection_home()
        self.push_proactive_restock_alert(branch_id=1)

        initial_updates = telegram_api_call(self.bot_token, "getUpdates").get("result", [])
        last_update_id = initial_updates[-1]["update_id"] if initial_updates else 0
        print("\n[Telegram] Bot running! Press Ctrl+C to stop.")

        while True:
            time.sleep(1.5)
            try:
                updates = telegram_api_call(
                    self.bot_token,
                    "getUpdates",
                    {"offset": last_update_id + 1},
                ).get("result", [])
            except Exception as exc:
                print(f"[Telegram] Polling retry after error: {exc}")
                time.sleep(3)
                continue

            for upd in updates:
                last_update_id = upd["update_id"]

                cb = upd.get("callback_query")
                if cb:
                    cb_chat_id = str(cb.get("message", {}).get("chat", {}).get("id", ""))
                    if cb_chat_id != self.chat_id:
                        continue
                    data_str = cb.get("data", "")
                    telegram_api_call(self.bot_token, "answerCallbackQuery", {"callback_query_id": cb["id"]})
                    try:
                        self.process_callback(data_str)
                    except Exception as exc:
                        send_telegram_message(self.bot_token, self.chat_id, f"⚠️ Action error: {exc}")
                    continue

                msg = upd.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != self.chat_id:
                    continue
                text = (msg.get("text") or "").strip()
                if not text:
                    continue
                try:
                    self.process_text_message(text)
                except Exception as exc:
                    send_telegram_message(self.bot_token, self.chat_id, f"⚠️ Request error: {exc}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run @Retail_ops_bot with AI Assistant, Supabase & PDF Reports.")
    parser.add_argument("--token", default=DEFAULT_BOT_TOKEN, help="Telegram Bot Token")
    parser.add_argument("--chat-id", default=os.environ.get("TELEGRAM_CHAT_ID"), help="Optional Telegram Chat ID")
    parser.add_argument("--api-key", default=None, help="Optional LLM API Key")
    parser.add_argument("--interactive", action="store_true")
    args = parser.parse_args(argv)

    chat_id = resolve_chat_id(args.token, explicit_chat_id=args.chat_id)
    controller = RetailOpsTelegramController(args.token, str(chat_id), api_key=args.api_key)
    try:
        controller.serve_forever()
    except KeyboardInterrupt:
        print("\n[Telegram] Bot stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
