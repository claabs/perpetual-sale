"""Fetch VueScan pricing via FlareSolverr, dump HTML, and record pricing/sale data to CSV."""

from __future__ import annotations

import csv
import os
import re
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag

TARGET_URL = "https://www.hamrick.com/purchase-vuescan.html"
FLARESOLVERR_URL = os.getenv("FLARESOLVERR_URL", "http://172.17.0.1:8191/v1")
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/data"))

PT_TZ = ZoneInfo("America/Los_Angeles")
MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

FIELDNAMES = [
    "fetched_at_utc",
    "std_annual_list_price",
    "std_annual_actual_price",
    "pro_annual_list_price",
    "pro_annual_actual_price",
    "std_onetime_list_price",
    "std_onetime_actual_price",
    "pro_onetime_list_price",
    "pro_onetime_actual_price",
    "sub_sale_header",
    "onetime_sale_header",
    "sub_time_remaining_text",
    "onetime_time_remaining_text",
    "sub_sale_ends_at",
    "onetime_sale_ends_at",
    "html_dump",
]


def fetch_via_flaresolverr(url: str, flaresolverr_url: str, timeout_ms: int = 60000) -> str:
    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": timeout_ms,
    }
    resp = requests.post(flaresolverr_url, json=payload, timeout=timeout_ms / 1000 + 15)
    resp.raise_for_status()
    data: dict[str, Any] = resp.json()

    if data.get("status") != "ok":
        raise RuntimeError(f"FlareSolverr error: {data.get('message', 'unknown error')}")

    html = data.get("solution", {}).get("response", "")
    if not html:
        raise RuntimeError("FlareSolverr returned empty HTML response")
    return html


def save_html_dump(html: str, out_dir: Path, fetched_at_utc: datetime) -> Path:
    html_dir = out_dir / "html"
    html_dir.mkdir(parents=True, exist_ok=True)
    stamp = fetched_at_utc.strftime("%Y%m%dT%H%M%SZ")
    filepath = html_dir / f"purchase-vuescan_{stamp}.html"
    filepath.write_text(html, encoding="utf-8")
    return filepath


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def extract_banner_header(soup: BeautifulSoup, mode: str) -> str:
    """Return banner header for 'subscription' (selected != 0) or 'onetime' (selected == 0)."""
    container = soup.select_one("div.bg-royal-blue-600 div.text-center > span")
    if not container:
        return ""

    tokens: list[str] = []
    for child in container.children:
        if isinstance(child, str):
            s = child.strip()
            if s:
                tokens.append(s)
        elif isinstance(child, Tag):
            expr = (child.get("x-show") or "").replace(" ", "")
            if expr:
                keep = (mode == "onetime" and "selected==0" in expr) or (
                    mode == "subscription" and "selected!=0" in expr
                )
                if keep:
                    tokens.append(clean_text(child.get_text(" ", strip=True)))
            else:
                txt = clean_text(child.get_text(" ", strip=True))
                if txt:
                    tokens.append(txt)

    header = " ".join(tokens)
    return re.sub(r"\s+-\s+", " - ", header)


def extract_countdown_text(soup: BeautifulSoup, mode: str) -> str:
    """Return time remaining text for 'subscription' or 'onetime'."""
    timer_span = soup.select_one("[data-urgency-timer]")
    if not timer_span:
        return ""

    parent_span = timer_span.find_parent("span")
    if not parent_span:
        return clean_text(timer_span.get_text(" ", strip=True))

    tokens: list[str] = []
    for child in parent_span.children:
        if isinstance(child, str):
            s = child.strip()
            if s:
                tokens.append(s)
        elif isinstance(child, Tag):
            expr = (child.get("x-show") or "").replace(" ", "")
            if expr:
                keep = (mode == "onetime" and "selected==0" in expr) or (
                    mode == "subscription" and "selected!=0" in expr
                )
                if keep:
                    tokens.append(clean_text(child.get_text(" ", strip=True)))
            elif child.has_attr("data-urgency-timer"):
                val = clean_text(child.get_text(" ", strip=True))
                if val:
                    tokens.append(val)
            else:
                txt = clean_text(child.get_text(" ", strip=True))
                if txt:
                    tokens.append(txt)

    text = " ".join(tokens)
    return re.sub(r"\s+-\s+", " - ", text)


def parse_sale_end_timestamp(countdown_text: str, html: str, reference_utc: datetime) -> str:
    """Parse sale end date/time into ISO-8601 timestamp (PT), with script fallback."""
    m = re.search(
        r"ends\s+(?:[A-Za-z]+,\s+)?([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s+at\s+(midnight|noon|\d{1,2}(?::\d{2})?\s*(?:AM|PM)?)\s*(PT|PST|PDT)?",
        countdown_text,
        re.IGNORECASE,
    )
    if m:
        month_name, day_str, time_part, _tz_abbr = m.groups()
        month = MONTHS.get(month_name.lower())
        day = int(day_str)
        if month:
            ref_pt = reference_utc.astimezone(PT_TZ)
            year = ref_pt.year
            if month == 1 and ref_pt.month == 12:
                year += 1

            t_low = time_part.strip().lower()
            if t_low == "midnight":
                parsed_time = time(23, 59, 59)
            elif t_low == "noon":
                parsed_time = time(12, 0, 0)
            else:
                tm = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", t_low)
                hour = int(tm.group(1)) if tm else 0
                minute = int(tm.group(2)) if (tm and tm.group(2)) else 0
                ampm = tm.group(3) if tm else None
                if ampm == "pm" and hour < 12:
                    hour += 12
                elif ampm == "am" and hour == 12:
                    hour = 0
                parsed_time = time(hour, minute, 0)

            dt_pt = datetime(
                year, month, day, parsed_time.hour, parsed_time.minute, parsed_time.second, tzinfo=PT_TZ
            )
            return dt_pt.isoformat()

    script_match = re.search(r"new Date\('([^']+)'\)", html)
    if script_match:
        return script_match.group(1)

    return ""


def parse_price_pair(soup: BeautifulSoup, edition_code: str) -> tuple[str, str]:
    """Return (list_price, actual_price) for a given Stripe edition code."""
    btn = soup.select_one(f"button[data-stripe-edition='{edition_code}']")
    card = btn.find_parent(class_=re.compile(r"\bvss-reg-edition-box(-highlighted)?\b")) if btn else None
    if not card:
        return "", ""

    disc_el = card.select_one(".vss-reg-price-discounted")
    act_el = card.select_one(".vss-reg-price-actual")

    list_price = clean_text(disc_el.get_text("", strip=True)) if disc_el else ""
    actual_price = clean_text(act_el.get_text("", strip=True)) if act_el else ""
    return list_price, actual_price


def build_row(html: str, fetched_at_utc: datetime, html_path: Path) -> dict[str, str]:
    soup = BeautifulSoup(html, "html.parser")

    std_a_list, std_a_act = parse_price_pair(soup, "STD-A")
    pro_a_list, pro_a_act = parse_price_pair(soup, "PRO-A")
    std_list, std_act = parse_price_pair(soup, "STD")
    pro_list, pro_act = parse_price_pair(soup, "PRO")

    sub_header = extract_banner_header(soup, "subscription")
    onetime_header = extract_banner_header(soup, "onetime")
    sub_countdown = extract_countdown_text(soup, "subscription")
    onetime_countdown = extract_countdown_text(soup, "onetime")

    sub_end_ts = parse_sale_end_timestamp(sub_countdown, html, fetched_at_utc)
    onetime_end_ts = parse_sale_end_timestamp(onetime_countdown, html, fetched_at_utc)

    return {
        "fetched_at_utc": fetched_at_utc.isoformat(),
        "std_annual_list_price": std_a_list,
        "std_annual_actual_price": std_a_act,
        "pro_annual_list_price": pro_a_list,
        "pro_annual_actual_price": pro_a_act,
        "std_onetime_list_price": std_list,
        "std_onetime_actual_price": std_act,
        "pro_onetime_list_price": pro_list,
        "pro_onetime_actual_price": pro_act,
        "sub_sale_header": sub_header,
        "onetime_sale_header": onetime_header,
        "sub_time_remaining_text": sub_countdown,
        "onetime_time_remaining_text": onetime_countdown,
        "sub_sale_ends_at": sub_end_ts,
        "onetime_sale_ends_at": onetime_end_ts,
        "html_dump": str(html_path),
    }


def append_csv(row: dict[str, str], csv_path: Path) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = csv_path.exists() and csv_path.stat().st_size > 0
    with csv_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def main() -> None:
    fetched_at_utc = datetime.now(UTC)
    html = fetch_via_flaresolverr(TARGET_URL, FLARESOLVERR_URL)
    html_path = save_html_dump(html, OUTPUT_DIR, fetched_at_utc)
    row = build_row(html, fetched_at_utc, html_path)
    csv_path = OUTPUT_DIR / "vuescan_pricing.csv"
    append_csv(row, csv_path)
    print(f"Saved HTML: {html_path}")
    print(f"Wrote 1 row to: {csv_path}")


if __name__ == "__main__":
    main()