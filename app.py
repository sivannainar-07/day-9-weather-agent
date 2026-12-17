#!/usr/bin/env python3
"""
Weather and News Agent (GitHub Actions ready)

Fetches weather from Open-Meteo and the latest international and Indian
headlines from Currents API, then emails one report.

Secrets come from environment variables. On GitHub Actions they are passed in
from repository secrets; for local runs they can live in a .env file beside
this script. The default location is Coimbatore.

Required: NEWS_API_KEY, SMTP_EMAIL, SMTP_APP_PASSWORD, SMTP_RECEIVERS
Optional: DRY_RUN=true  (print the report, send no email)

Install: pip install -r requirements.txt
Run:     python app.py
"""

import html
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
import textwrap
import time
import unicodedata
from datetime import datetime
from email.message import EmailMessage

try:
    import requests
    from dotenv import load_dotenv
except ImportError:
    sys.exit("Missing packages. Run: pip install -r requirements.txt")

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
CURRENTS_API_URL = "https://api.currentsapi.services/v1/latest-news"
LOCATION = {"lat": 11.0168, "lon": 76.9558, "place": "Coimbatore"}

WEATHER_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Light showers", 81: "Showers", 82: "Violent showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail",
    99: "Severe thunderstorm with hail",
}

# ---------------------------------------------------------------- helpers

def log(message):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def warn(message):
    """Log a line that GitHub Actions shows as a warning annotation."""
    prefix = "::warning::" if os.getenv("GITHUB_ACTIONS") == "true" else "WARNING: "
    print(prefix + " ".join(str(message).split()), flush=True)


def get_json(url, **kwargs):
    """GET with three attempts; client errors other than 429 fail at once."""
    for attempt in range(1, 4):
        try:
            response = requests.get(url, timeout=30, **kwargs)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            permanent = status is not None and 400 <= status < 500 and status != 429
            if attempt == 3 or permanent:
                raise
            log(f"Request failed ({exc}). Retrying.")
            time.sleep(5 * attempt)


def clean(text):
    """Remove emoji, pictographs and extra whitespace."""
    kept = "".join(
        ch for ch in str(text)
        if unicodedata.category(ch) not in ("So", "Cs", "Co", "Cn")
        and ch not in "️︎‍⃣"
    )
    return " ".join(kept.split())


def num(value, unit=""):
    return "n/a" if value is None else f"{value:g}{unit}"


# ---------------------------------------------------------------- input


def valid_email(value):
    return value if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) else None


def valid_emails(value):
    addresses = [address.strip() for address in re.split(r"[,;]", value)]
    if addresses and all(valid_email(address) for address in addresses):
        return list(dict.fromkeys(addresses))
    return None


def collect_settings():
    load_dotenv(Path(__file__).resolve().with_name(".env"), override=False)

    dry_run = os.getenv("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    required = ["NEWS_API_KEY"]
    if not dry_run:
        required += ["SMTP_EMAIL", "SMTP_APP_PASSWORD", "SMTP_RECEIVERS"]
    missing = [name for name in required if not os.getenv(name, "").strip()]
    if missing:
        raise ValueError("Missing environment variables: " + ", ".join(missing))

    cfg = {
        **LOCATION,
        "news_api_key": os.environ["NEWS_API_KEY"].strip(),
        "dry_run": dry_run,
    }
    if dry_run:
        return cfg

    sender = os.environ["SMTP_EMAIL"].strip()
    if not valid_email(sender):
        raise ValueError("SMTP_EMAIL is not a valid email address.")
    receivers = valid_emails(os.environ["SMTP_RECEIVERS"])
    if not receivers:
        raise ValueError("SMTP_RECEIVERS contains an invalid email address.")

    cfg.update(
        sender=sender,
        password=os.environ["SMTP_APP_PASSWORD"].replace(" ", ""),
        receivers=receivers,
    )
    return cfg


# ---------------------------------------------------------------- weather

def fetch_weather(lat, lon):
    params = {
        "latitude": lat,
        "longitude": lon,
        "timezone": "auto",
        "forecast_days": 2,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "precipitation,weather_code,wind_speed_10m,wind_gusts_10m",
        "hourly": "temperature_2m,precipitation_probability,precipitation,"
                  "weather_code,wind_speed_10m,visibility",
    }
    return get_json(OPEN_METEO_URL, params=params)


def upcoming_hours(data, count=24):
    """Hourly rows starting from the current hour at the location."""
    hourly = data["hourly"]
    now_hour = data["current"]["time"][:13]
    rows = [
        {key: values[i] for key, values in hourly.items()}
        for i, stamp in enumerate(hourly["time"])
        if stamp[:13] >= now_hour
    ]
    return rows[:count]


# ---------------------------------------------------------------- report

def fetch_top_news(api_key, country=None):
    params = {"language": "en", "page_size": 20}
    if country:
        params["country"] = country
    payload = get_json(
        CURRENTS_API_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        params=params,
    )
    articles = payload.get("news")
    if not isinstance(articles, list):
        raise ValueError("Currents API response did not contain a news list.")

    headlines = []
    for article in articles:
        title = article.get("title")
        link = article.get("url")
        if title and link:
            headlines.append([clean(title), clean(link)])
        if len(headlines) == 2:
            break
    return headlines


def news_rows(label, api_key, country=None):
    """Headlines for one section; a news outage must not block the weather."""
    try:
        rows = fetch_top_news(api_key, country)
    except Exception as exc:
        warn(f"{label} news fetch failed: {exc}")
        rows = []
    return rows or [["News unavailable for this run", ""]]


def build_sections(data, cfg):
    """Return report sections containing weather and top news."""
    cur = data["current"]
    international = news_rows("International", cfg["news_api_key"])
    indian = news_rows("Indian", cfg["news_api_key"], country="IN")

    sections = [
        ("Current Weather", ["Item", "Value"], [
            ["Location", cfg["place"]],
            ["Coordinates", f"{cfg['lat']}, {cfg['lon']}"],
            ["Local time", cur["time"].replace("T", " ")],
            ["Condition", WEATHER_CODES.get(cur["weather_code"], "Unknown")],
            ["Temperature", num(cur["temperature_2m"], " C")],
            ["Feels like", num(cur["apparent_temperature"], " C")],
            ["Humidity", num(cur["relative_humidity_2m"], " %")],
            ["Precipitation", num(cur["precipitation"], " mm")],
            ["Wind / gusts", f"{num(cur['wind_speed_10m'])} / "
                             f"{num(cur['wind_gusts_10m'])} km/h"],
        ]),
        ("Next 24 Hours",
         ["Time", "Condition", "Temp", "Rain chance", "Wind"],
         [[h["time"][11:16],
           WEATHER_CODES.get(h["weather_code"], "Unknown"),
           num(h["temperature_2m"], " C"),
           num(h["precipitation_probability"], " %"),
           num(h["wind_speed_10m"], " km/h")]
          for h in upcoming_hours(data)[::3]]),
        ("Top 2 International News", ["Headline", "Link"], international),
        ("Top 2 Indian News", ["Headline", "Link"], indian),
    ]
    return sections


def text_table(headers, rows, max_width=56):
    rows = [[str(c) for c in row] for row in rows]
    widths = [min(max_width, max(len(r[i]) for r in [headers] + rows))
              for i in range(len(headers))]
    line = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def render(row):
        cells = [textwrap.wrap(c, w) or [""] for c, w in zip(row, widths)]
        out = []
        for n in range(max(len(c) for c in cells)):
            out.append("|" + "|".join(
                f" {(c[n] if n < len(c) else ''):<{w}} "
                for c, w in zip(cells, widths)) + "|")
        return out

    result = [line] + render(headers) + [line]
    for row in rows:
        result += render(row)
    return "\n".join(result + [line])


def text_report(sections):
    parts = []
    for title, headers, rows in sections:
        if "Link" in headers:
            # Keep URLs whole; wrapping them inside a table breaks them.
            body = "\n".join(f"- {headline}\n  {link}".rstrip()
                             for headline, link in rows)
        else:
            body = text_table(headers, rows)
        parts.append(f"\n{title}\n{body}")
    parts.append("\nWeather data: Open-Meteo.com\nNews data: Currents API")
    return "\n".join(parts)


def html_report(sections, place):
    cell = "border:1px solid #c8ced6;padding:8px 10px;text-align:left;"
    body = [f"<h2 style='margin:0 0 12px'>Weather and News Report: "
            f"{html.escape(place)}</h2>"]
    for title, headers, rows in sections:
        body.append(f"<h3 style='margin:20px 0 8px'>{html.escape(title)}</h3>")
        body.append("<table style='border-collapse:collapse;width:100%;"
                    "font-size:14px'><tr>")
        body += [f"<th style='{cell}background:#1f4e79;color:#fff'>"
                 f"{html.escape(h)}</th>" for h in headers]
        body.append("</tr>")
        for n, row in enumerate(rows):
            shade = "#f3f6f9" if n % 2 else "#ffffff"
            cells = []
            for i, c in enumerate(row):
                value = html.escape(str(c))
                if i < len(headers) and headers[i] == "Link" and str(c).startswith(("http://", "https://")):
                    value = f"<a href='{value}' style='color:#1f4e79'>Read article</a>"
                cells.append(f"<td style='{cell}'>{value}</td>")
            body.append(f"<tr style='background:{shade}'>" + "".join(cells) + "</tr>")
        body.append("</table>")
    body.append("<p style='font-size:12px;color:#666'>"
                "Weather data: Open-Meteo.com<br>News data: Currents API</p>")
    return ("<html><body style='font-family:Arial,sans-serif;color:#222;"
            "max-width:760px'>" + "".join(body) + "</body></html>")


# ---------------------------------------------------------------- email

def send_email(cfg, subject, text_body, html_body):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = cfg["sender"]
    message["To"] = ", ".join(cfg["receivers"])
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=60,
                          context=ssl.create_default_context()) as server:
        server.login(cfg["sender"], cfg["password"])
        server.send_message(message, to_addrs=cfg["receivers"])


# ---------------------------------------------------------------- agent

def run_agent(cfg):
    """Fetch the report data and send one email."""
    try:
        log("Fetching weather from Open-Meteo.")
        data = fetch_weather(cfg["lat"], cfg["lon"])
        sections = build_sections(data, cfg)
        report = text_report(sections)

        # The runner clock is UTC, so date the email with the location's time.
        local_time = datetime.fromisoformat(data["current"]["time"])
        subject = f"Weather Report: {cfg['place']} - {local_time:%d %b %Y %H:%M}"
        if cfg["dry_run"]:
            log(f"Dry run, no email sent. Subject: {subject}")
            print(report, flush=True)
            return True
        send_email(cfg, subject, report,
                   html_report(sections, cfg["place"]))
        log(f"Email sent to {len(cfg['receivers'])} recipient(s).")
        return True
    except smtplib.SMTPAuthenticationError:
        log("Email login failed. Use a Google App Password, not your normal one.")
    except Exception as exc:
        log(f"Run failed: {exc}")
    return False


def main():
    try:
        cfg = collect_settings()
    except (ValueError, KeyError) as exc:
        log(str(exc))
        return 1
    return 0 if run_agent(cfg) else 1


if __name__ == "__main__":
    raise SystemExit(main())