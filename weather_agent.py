#!/usr/bin/env python3
"""
Daily Weather & News Digest
---------------------------
1. Fetches live weather + air quality for configured coordinates (Open-Meteo).
2. Fetches the top 2 International news and top 2 Indian news stories via RSS.
3. Builds a clean, table-based HTML + plain-text email and sends it via SMTP.

Designed to run headlessly in GitHub Actions (or locally via environment variables).
"""

import argparse
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from html import escape, unescape
import os
import re
import smtplib
import ssl
import sys
import xml.etree.ElementTree as ET

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def _load_dotenv(path=".env"):
    """Load key=value pairs from a local .env file without overriding existing env vars."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                os.environ.setdefault(k, v)


def _env(name, default=""):
    val = os.environ.get(name)
    return val.strip() if val and val.strip() else default


_load_dotenv()


# ----------------------------------------------------------------------------
# CONFIG (override via environment variables / GitHub Actions secrets & vars)
# ----------------------------------------------------------------------------
LATITUDE = float(_env("LATITUDE", "11.0168"))
LONGITUDE = float(_env("LONGITUDE", "76.9558"))
PLACE_NAME = _env("PLACE_NAME", "My Location")
TIMEZONE = _env("TIMEZONE", "auto")

SMTP_HOST = _env("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(_env("SMTP_PORT", "465"))
SMTP_USER = _env("SMTP_USER", "")
SMTP_PASSWORD = _env("SMTP_PASSWORD", "")
MAIL_TO = _env("MAIL_TO", SMTP_USER)

NEWS_LIMIT = 2
NEWS_FEEDS = {
    "international": [
        ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml"),
        ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
        (
            "Google News World",
            "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-IN&gl=IN&ceid=IN:en",
        ),
    ],
    "india": [
        ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
        ("Indian Express", "https://indianexpress.com/section/india/feed/"),
        (
            "Google News India",
            "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-IN&gl=IN&ceid=IN:en",
        ),
    ],
}

WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Dense drizzle",
    56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Light showers", 81: "Showers", 82: "Violent showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm, hail", 99: "Thunderstorm, heavy hail",
}


def wmo(code):
    return WMO_CODES.get(int(code), "Unknown") if code is not None else "Unknown"


def _http_session():
    session = requests.Session()
    session.headers.update({"User-Agent": "DailyWeatherNewsDigest/1.0"})
    retry = Retry(
        total=3,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# ----------------------------------------------------------------------------
# 1. WEATHER (Open-Meteo)
# ----------------------------------------------------------------------------
def fetch_weather(session):
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "timezone": TIMEZONE,
        "current": ",".join([
            "temperature_2m", "relative_humidity_2m", "apparent_temperature",
            "precipitation", "weather_code", "cloud_cover", "pressure_msl",
            "wind_speed_10m", "wind_gusts_10m", "is_day",
        ]),
    }
    r = session.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=25)
    r.raise_for_status()
    data = r.json()

    # Air quality is optional: don't fail the whole run if it is unavailable.
    air = {}
    try:
        a = session.get(
            "https://air-quality-api.open-meteo.com/v1/air-quality",
            params={
                "latitude": LATITUDE,
                "longitude": LONGITUDE,
                "timezone": TIMEZONE,
                "current": "us_aqi,pm2_5,pm10",
            },
            timeout=25,
        )
        a.raise_for_status()
        air = a.json().get("current", {})
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] air quality unavailable: {exc}", file=sys.stderr)

    return data, air


def build_weather_payload(data, air):
    c = data["current"]
    return {
        "location": {"name": PLACE_NAME, "lat": LATITUDE, "lon": LONGITUDE},
        "local_time": c["time"],
        "now": {
            "temp_c": c["temperature_2m"],
            "feels_like_c": c["apparent_temperature"],
            "humidity_pct": c["relative_humidity_2m"],
            "precip_mm": c["precipitation"],
            "cloud_cover_pct": c["cloud_cover"],
            "pressure_hpa": c["pressure_msl"],
            "wind_kmh": c["wind_speed_10m"],
            "gust_kmh": c["wind_gusts_10m"],
            "condition": wmo(c["weather_code"]),
            "is_day": bool(c["is_day"]),
        },
        "air_quality": {
            "us_aqi": air.get("us_aqi"),
            "pm2_5": air.get("pm2_5"),
            "pm10": air.get("pm10"),
        },
    }


# ----------------------------------------------------------------------------
# 2. NEWS (RSS)
# ----------------------------------------------------------------------------
def _clean_text(raw, max_len=200):
    if not raw:
        return ""
    text = unescape(raw)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 1].rsplit(" ", 1)[0].rstrip(".,;:")
    return f"{cut}..."


def _fmt_pubdate(raw):
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw.strip())
        return dt.strftime("%d %b, %I:%M %p").lstrip("0")
    except Exception:  # noqa: BLE001
        return ""


def _safe_url(url):
    url = (url or "").strip()
    return url if url.startswith(("http://", "https://")) else ""


def _parse_feed_items(xml_bytes, source_name, limit):
    root = ET.fromstring(xml_bytes)
    items = []
    seen_titles = set()

    # RSS 2.0 (<item>) or Atom (<entry>)
    nodes = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for node in nodes:
        title = _clean_text(
            node.findtext("title") or node.findtext("{http://www.w3.org/2005/Atom}title"),
            max_len=160,
        )
        if not title or title.lower() in seen_titles:
            continue

        link = node.findtext("link")
        if not link:
            atom_link = node.find("{http://www.w3.org/2005/Atom}link")
            link = atom_link.attrib.get("href", "") if atom_link is not None else ""
        link = _safe_url(link)

        raw_desc = (
            node.findtext("description")
            or node.findtext("{http://www.w3.org/2005/Atom}summary")
            or node.findtext("{http://www.w3.org/2005/Atom}content")
            or ""
        )
        summary = _clean_text(raw_desc, max_len=200)
        if summary == title:
            summary = ""

        pub = _fmt_pubdate(
            node.findtext("pubDate")
            or node.findtext("{http://www.w3.org/2005/Atom}updated")
            or node.findtext("{http://www.w3.org/2005/Atom}published")
        )

        seen_titles.add(title.lower())
        items.append({
            "title": title,
            "link": link,
            "summary": summary,
            "source": source_name,
            "published": pub,
        })
        if len(items) >= limit:
            break

    return items


def fetch_top_news(session, feeds, limit=NEWS_LIMIT):
    """Try RSS feeds in order until one returns at least one news item."""
    for source_name, url in feeds:
        try:
            r = session.get(url, timeout=20)
            r.raise_for_status()
            items = _parse_feed_items(r.content, source_name, limit)
            if items:
                return items
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] news feed failed ({source_name}): {exc}", file=sys.stderr)
    return []


# ----------------------------------------------------------------------------
# 3. EMAIL TEMPLATE (clean, table-based, soft low-contrast palette)
# ----------------------------------------------------------------------------
C = {
    "page": "#eef0f3",
    "card": "#f7f8fa",
    "band": "#e6e9ed",
    "line": "#dde1e6",
    "text": "#4f5b66",
    "muted": "#7f8a95",
    "head": "#5b6b7a",
}
FONT = "font-family:Segoe UI,Helvetica,Arial,sans-serif;"


def _fmt_time(iso, fmt="%I %p"):
    try:
        return datetime.fromisoformat(iso).strftime(fmt).lstrip("0")
    except Exception:  # noqa: BLE001
        return iso


def _num(v, unit="", nd=1):
    if v is None:
        return "-"
    if isinstance(v, float):
        v = round(v, nd)
        if v == int(v):
            v = int(v)
    return f"{v}{unit}"


def _section(title, inner):
    return f"""
<tr><td style="padding:18px 24px 0 24px;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0"
         style="border:1px solid {C['line']};border-radius:6px;border-collapse:separate;">
    <tr><td style="background:{C['band']};padding:9px 14px;color:{C['head']};font-size:12px;
                   letter-spacing:.08em;text-transform:uppercase;{FONT}">{escape(title)}</td></tr>
    <tr><td style="padding:0;">{inner}</td></tr>
  </table>
</td></tr>"""


def _kv_table(rows):
    """rows: list of (label, html_value)."""
    out = ['<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">']
    for i, (k, v) in enumerate(rows):
        border = f"border-top:1px solid {C['line']};" if i else ""
        out.append(
            f'<tr><td width="34%" valign="top" style="padding:10px 14px;{border}color:{C["muted"]};'
            f'font-size:13px;{FONT}">{escape(k)}</td>'
            f'<td valign="top" style="padding:10px 14px;{border}color:{C["text"]};font-size:14px;'
            f'line-height:1.5;{FONT}">{v}</td></tr>'
        )
    out.append("</table>")
    return "".join(out)


def _news_table(items):
    if not items:
        return (
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">'
            f'<tr><td style="padding:12px 14px;color:{C["muted"]};font-size:13px;{FONT}">'
            "News unavailable right now.</td></tr></table>"
        )

    out = ['<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">']
    for i, item in enumerate(items):
        border = f"border-top:1px solid {C['line']};" if i else ""
        title_html = escape(item["title"])
        if item["link"]:
            title_html = (
                f'<a href="{escape(item["link"])}" target="_blank" rel="noopener noreferrer" '
                f'style="color:{C["head"]};text-decoration:none;font-weight:600;">{title_html}</a>'
            )
        summary_html = (
            f'<div style="margin-top:4px;color:{C["text"]};font-size:13px;line-height:1.5;{FONT}">'
            f'{escape(item["summary"])}</div>'
            if item["summary"]
            else ""
        )
        meta_parts = [escape(p) for p in (item["source"], item["published"]) if p]
        if item["link"]:
            meta_parts.append(
                f'<a href="{escape(item["link"])}" target="_blank" rel="noopener noreferrer" '
                f'style="color:{C["head"]};text-decoration:underline;">Read more &rarr;</a>'
            )
        meta_html = (
            f'<div style="margin-top:6px;color:{C["muted"]};font-size:12px;{FONT}">'
            f'{" &middot; ".join(meta_parts)}</div>'
            if meta_parts
            else ""
        )
        out.append(
            f'<tr><td width="24" valign="top" style="padding:12px 0 12px 14px;{border}'
            f'color:{C["muted"]};font-size:13px;font-weight:600;{FONT}">{i + 1}.</td>'
            f'<td style="padding:12px 14px 12px 6px;{border}font-size:14px;line-height:1.45;{FONT}">'
            f'{title_html}{summary_html}{meta_html}</td></tr>'
        )
    out.append("</table>")
    return "".join(out)


def build_html(payload, intl_news, india_news):
    n, aq = payload["now"], payload["air_quality"]

    now_rows = [
        ("Condition", escape(n["condition"])),
        (
            "Temperature",
            f'{_num(n["temp_c"], "&deg;C")} <span style="color:{C["muted"]}">'
            f'(feels like {_num(n["feels_like_c"], "&deg;C")})</span>',
        ),
        ("Humidity", _num(n["humidity_pct"], "%")),
        (
            "Wind",
            f'{_num(n["wind_kmh"], " km/h")} <span style="color:{C["muted"]}">'
            f'(gusts {_num(n["gust_kmh"], " km/h")})</span>',
        ),
        ("Cloud cover", _num(n["cloud_cover_pct"], "%")),
        ("Pressure", _num(n["pressure_hpa"], " hPa")),
        (
            "Air quality (US AQI)",
            _num(aq.get("us_aqi"))
            + (
                f' <span style="color:{C["muted"]}">PM2.5 {_num(aq.get("pm2_5"))} &micro;g/m&sup3;</span>'
                if aq.get("pm2_5") is not None
                else ""
            ),
        ),
    ]

    sections = [
        _section("Weather now", _kv_table(now_rows)),
        _section("International news (top 2)", _news_table(intl_news)),
        _section("Indian news (top 2)", _news_table(india_news)),
    ]

    now_label = _fmt_time(payload["local_time"], "%A, %d %B %Y, %I:%M %p")
    headline = f'{n["condition"]}, {_num(n["temp_c"], "°C")}'
    summary_parts = [
        f'Feels like {_num(n["feels_like_c"], "°C")}',
        f'Humidity {_num(n["humidity_pct"], "%")}',
        f'Wind {_num(n["wind_kmh"], " km/h")}',
    ]
    if aq.get("us_aqi") is not None:
        summary_parts.append(f'US AQI {_num(aq.get("us_aqi"))}')

    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Daily Weather &amp; News</title></head>
<body style="margin:0;padding:0;background:{C['page']};">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background:{C['page']};">
<tr><td align="center" style="padding:24px 10px;">
 <table role="presentation" width="640" cellspacing="0" cellpadding="0" border="0"
        style="width:100%;max-width:640px;background:{C['card']};border:1px solid {C['line']};border-radius:8px;border-collapse:separate;">
  <tr><td style="background:{C['band']};padding:22px 24px;border-radius:8px 8px 0 0;">
     <div style="color:{C['muted']};font-size:12px;letter-spacing:.08em;text-transform:uppercase;{FONT}">Daily weather &amp; news</div>
     <div style="color:{C['head']};font-size:22px;margin-top:4px;{FONT}">{escape(payload['location']['name'])}</div>
     <div style="color:{C['muted']};font-size:13px;margin-top:4px;{FONT}">{escape(now_label)} &middot; {payload['location']['lat']}, {payload['location']['lon']}</div>
  </td></tr>
  <tr><td style="padding:20px 24px 0 24px;">
     <div style="color:{C['head']};font-size:17px;{FONT}">{escape(headline)}</div>
     <div style="color:{C['text']};font-size:14px;line-height:1.6;margin-top:6px;{FONT}">{escape(" · ".join(summary_parts))}</div>
  </td></tr>
  {''.join(sections)}
  <tr><td style="padding:20px 24px 22px 24px;color:{C['muted']};font-size:11px;line-height:1.6;{FONT}">
     Weather data: Open-Meteo &middot; News: RSS feeds.
  </td></tr>
 </table>
</td></tr></table>
</body></html>"""


def _format_news_text(title, items):
    lines = ["", f"{title}:"]
    if not items:
        lines.append("- News unavailable right now.")
        return lines
    for i, item in enumerate(items, 1):
        lines.append(f"{i}. {item['title']}")
        if item["summary"]:
            lines.append(f"   {item['summary']}")
        if item["link"]:
            lines.append(f"   Read more: {item['link']}")
    return lines


def build_text(payload, intl_news, india_news):
    n, aq = payload["now"], payload["air_quality"]
    lines = [
        f"Daily weather & news - {payload['location']['name']}",
        f"Time: {payload['local_time']}",
        "",
        f"Now: {n['condition']}, {n['temp_c']} C (feels like {n['feels_like_c']} C), "
        f"humidity {n['humidity_pct']}%, wind {n['wind_kmh']} km/h (gusts {n['gust_kmh']} km/h), "
        f"US AQI {aq.get('us_aqi') if aq.get('us_aqi') is not None else '-'}",
    ]
    lines += _format_news_text("International news (top 2)", intl_news)
    lines += _format_news_text("Indian news (top 2)", india_news)
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# 4. SEND
# ----------------------------------------------------------------------------
def send_email(subject, html, text):
    if not (SMTP_USER and SMTP_PASSWORD and MAIL_TO):
        raise RuntimeError("Missing SMTP_USER, SMTP_PASSWORD, or MAIL_TO environment variable.")

    recipients = [addr.strip() for addr in MAIL_TO.split(",") if addr.strip()]
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))

    ctx = ssl.create_default_context()
    if SMTP_PORT == 587:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
            s.starttls(context=ctx)
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.sendmail(SMTP_USER, recipients, msg.as_string())
    else:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=ctx) as s:
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.sendmail(SMTP_USER, recipients, msg.as_string())


def main():
    ap = argparse.ArgumentParser(description="Daily weather and news email digest")
    ap.add_argument("--dry-run", action="store_true", help="write preview.html instead of emailing")
    args = ap.parse_args()
    dry_run = args.dry_run or _env("DRY_RUN").lower() in ("1", "true", "yes")

    with _http_session() as session:
        data, air = fetch_weather(session)
        payload = build_weather_payload(data, air)
        intl_news = fetch_top_news(session, NEWS_FEEDS["international"])
        india_news = fetch_top_news(session, NEWS_FEEDS["india"])

    html = build_html(payload, intl_news, india_news)
    text = build_text(payload, intl_news, india_news)
    subject = (
        f"Weather & News: {payload['now']['condition']}, "
        f"{_num(payload['now']['temp_c'], '°C')} ({payload['location']['name']})"
    )

    if dry_run:
        with open("preview.html", "w", encoding="utf-8") as f:
            f.write(html)
        print("Saved preview.html")
    else:
        send_email(subject, html, text)
        print(f"Email sent to {MAIL_TO}")


if __name__ == "__main__":
    main()
