#!/usr/bin/env python3
"""
zxcv Package Tracker — Local Proxy Server
Handles real proxy routing, carrier scraping, SMS, Discord, FedEx API,
file persistence, and IMAP email import.

Run:  pip install flask flask-cors requests
      python zxcv-proxy-server.py
"""

import os, sys, json, time, re, threading, imaplib, email as email_lib
from email.header import decode_header
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
import requests as http_requests

# ─── config ──────────────────────────────────────────────────────────
PORT            = 5555
DATA_DIR        = Path(__file__).resolve().parent / "data"
PKG_FILE        = DATA_DIR / "packages.json"
SETTINGS_FILE   = DATA_DIR / "settings.json"
CHECK_INTERVAL  = 300
FEDEX_API_KEY   = ""
FEDEX_SECRET    = ""

DATA_DIR.mkdir(exist_ok=True)

app = Flask(__name__, static_folder=".", static_url_path="")
CORS(app)

# ─── file helpers ────────────────────────────────────────────────────
def _load_json(path, default=None):
    if default is None:
        default = {}
    try:
        return json.loads(path.read_text("utf-8")) if path.exists() else default
    except Exception:
        return default

def _save_json(path, data):
    path.write_text(json.dumps(data, indent=2), "utf-8")

# ─── packages CRUD ───────────────────────────────────────────────────
@app.route("/packages", methods=["GET"])
def get_packages():
    return jsonify(_load_json(PKG_FILE, {}))

@app.route("/packages", methods=["POST"])
def save_packages():
    data = request.get_json(force=True)
    _save_json(PKG_FILE, data)
    return jsonify({"ok": True})

@app.route("/packages/<tid>", methods=["DELETE"])
def delete_package(tid):
    pkgs = _load_json(PKG_FILE, {})
    pkgs.pop(tid, None)
    _save_json(PKG_FILE, pkgs)
    return jsonify({"ok": True})

# ─── settings CRUD ───────────────────────────────────────────────────
@app.route("/settings", methods=["GET"])
def get_settings():
    return jsonify(_load_json(SETTINGS_FILE, {}))

@app.route("/settings", methods=["POST"])
def save_settings():
    data = request.get_json(force=True)
    _save_json(SETTINGS_FILE, data)
    return jsonify({"ok": True})

# ─── carrier detect ──────────────────────────────────────────────────
def detect_carrier(tracking_number):
    tn = tracking_number.strip().upper()
    if re.match(r"^1Z[0-9A-Z]{16}$", tn):
        return "ups"
    if tn.startswith("TBA"):
        return "amazon"
    if re.match(r"^(EA|EC|CP|RA|RR)\d{9}US$", tn):
        return "usps"
    if tn.startswith("JJD"):
        return "dhl"
    if tn.startswith("1LS"):
        return "lasership"
    if tn.startswith("C") and re.match(r"^C\d{14}$", tn):
        return "ontrac"
    length = len(tn)
    if tn.startswith("96") and length in range(22, 25):
        return "fedex"
    if length == 22 and tn.isdigit():
        return "fedex"
    if length in (12, 15, 20) and tn.isdigit():
        return "fedex"
    if tn.startswith("9") and length in range(16, 23) and tn.isdigit():
        return "usps"
    if length in (20, 26, 30, 34) and tn.isdigit():
        return "usps"
    if length in (10, 11) and tn.isdigit():
        return "dhl"
    return "unknown"

# ─── carrier proxy endpoints ─────────────────────────────────────────
@app.route("/api/17track", methods=["POST"])
def proxy_17track():
    try:
        body = request.get_json(force=True)
        resp = http_requests.post(
            "https://api.17track.net/track/v2.2/register",
            json=body,
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        return (resp.text, resp.status_code, {"Content-Type": "application/json"})
    except Exception as e:
        return jsonify({"error": str(e)}), 502

@app.route("/api/17track/status", methods=["POST"])
def proxy_17track_status():
    try:
        body = request.get_json(force=True)
        resp = http_requests.post(
            "https://api.17track.net/track/v2.2/gettrackinfo",
            json=body,
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        return (resp.text, resp.status_code, {"Content-Type": "application/json"})
    except Exception as e:
        return jsonify({"error": str(e)}), 502

_fedex_token_cache = {"token": None, "expires": 0}

def _get_fedex_token():
    if _fedex_token_cache["token"] and time.time() < _fedex_token_cache["expires"]:
        return _fedex_token_cache["token"]
    if not FEDEX_API_KEY or not FEDEX_SECRET:
        return None
    try:
        resp = http_requests.post(
            "https://apis.fedex.com/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": FEDEX_API_KEY,
                "client_secret": FEDEX_SECRET,
            },
            timeout=10,
        )
        d = resp.json()
        _fedex_token_cache["token"] = d["access_token"]
        _fedex_token_cache["expires"] = time.time() + d.get("expires_in", 3500) - 60
        return d["access_token"]
    except Exception:
        return None

@app.route("/api/fedex/track", methods=["POST"])
def proxy_fedex_track():
    token = _get_fedex_token()
    if not token:
        return jsonify({"error": "FedEx API not configured or auth failed"}), 503
    try:
        body = request.get_json(force=True)
        resp = http_requests.post(
            "https://apis.fedex.com/track/v1/trackingnumbers",
            json=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            timeout=15,
        )
        return (resp.text, resp.status_code, {"Content-Type": "application/json"})
    except Exception as e:
        return jsonify({"error": str(e)}), 502

@app.route("/api/carrier/scrape", methods=["POST"])
def carrier_scrape():
    body = request.get_json(force=True)
    url = body.get("url", "")
    if not url:
        return jsonify({"error": "url required"}), 400
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0 Safari/537.36"
            )
        }
        resp = http_requests.get(url, headers=headers, timeout=15)
        return jsonify({"status_code": resp.status_code, "html": resp.text[:50000]})
    except Exception as e:
        return jsonify({"error": str(e)}), 502

# ─── SMS / Discord notifications ─────────────────────────────────────
@app.route("/api/notify/sms", methods=["POST"])
def notify_sms():
    body = request.get_json(force=True)
    phone = body.get("phone")
    message = body.get("message")
    if not phone or not message:
        return jsonify({"error": "phone and message required"}), 400
    settings = _load_json(SETTINGS_FILE, {})
    twilio_sid = settings.get("twilio_sid")
    twilio_token = settings.get("twilio_token")
    twilio_from = settings.get("twilio_from")
    if not all([twilio_sid, twilio_token, twilio_from]):
        return jsonify({"error": "Twilio not configured"}), 503
    try:
        resp = http_requests.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{twilio_sid}/Messages.json",
            data={"From": twilio_from, "To": phone, "Body": message},
            auth=(twilio_sid, twilio_token),
            timeout=10,
        )
        return jsonify(resp.json()), resp.status_code
    except Exception as e:
        return jsonify({"error": str(e)}), 502

@app.route("/api/notify/discord", methods=["POST"])
def notify_discord():
    body = request.get_json(force=True)
    webhook_url = body.get("webhook_url")
    content = body.get("content")
    if not webhook_url or not content:
        return jsonify({"error": "webhook_url and content required"}), 400
    try:
        resp = http_requests.post(webhook_url, json={"content": content}, timeout=10)
        return jsonify({"ok": resp.ok, "status": resp.status_code})
    except Exception as e:
        return jsonify({"error": str(e)}), 502

# ─── IMAP email import ───────────────────────────────────────────────

IMAP_PRESETS = {
    "gmail":    {"host": "imap.gmail.com",        "port": 993, "ssl": True},
    "outlook":  {"host": "outlook.office365.com", "port": 993, "ssl": True},
    "yahoo":    {"host": "imap.mail.yahoo.com",   "port": 993, "ssl": True},
    "icloud":   {"host": "imap.mail.me.com",      "port": 993, "ssl": True},
    "aol":      {"host": "imap.aol.com",          "port": 993, "ssl": True},
    "zoho":     {"host": "imap.zoho.com",         "port": 993, "ssl": True},
}

SHIPPING_KEYWORDS = [
    "tracking", "shipped", "shipment", "delivery", "delivered",
    "out for delivery", "in transit", "package", "order shipped",
    "your order", "shipping confirmation", "dispatch", "dispatched",
    "carrier", "fedex", "ups", "usps", "dhl", "amazon", "ontrac",
    "lasership", "tracking number", "track your", "estimated delivery",
]

TRACKING_REGEXES = [
    (re.compile(r"\b(1Z[0-9A-Z]{16})\b", re.I),            "ups"),
    (re.compile(r"\b(TBA\d{10,14})\b", re.I),               "amazon"),
    (re.compile(r"\b((?:EA|EC|CP|RA|RR)\d{9}US)\b", re.I),  "usps"),
    (re.compile(r"\b(96\d{20,22})\b"),                       "fedex"),
    (re.compile(r"\b(JJD\d{18,22})\b", re.I),               "dhl"),
    (re.compile(r"\b(C\d{14})\b"),                           "ontrac"),
    (re.compile(r"\b(1LS\d{10,20})\b", re.I),               "lasership"),
    (re.compile(r"\b(\d{22})\b"),                            "fedex"),
    (re.compile(r"\b(9\d{15,21})\b"),                        "usps"),
    (re.compile(r"\b(\d{15})\b"),                            "fedex"),
    (re.compile(r"\b(\d{26})\b"),                            "usps"),
    (re.compile(r"\b(\d{30})\b"),                            "usps"),
    (re.compile(r"\b(\d{12})\b"),                            "fedex"),
    (re.compile(r"\b(\d{20})\b"),                            "auto"),
]

def _decode_header_value(val):
    if val is None:
        return ""
    parts = decode_header(val)
    decoded = []
    for data, charset in parts:
        if isinstance(data, bytes):
            decoded.append(data.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(data)
    return " ".join(decoded)

def _get_email_text(msg):
    text_parts = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    text_parts.append(payload.decode(charset, errors="replace"))
            elif ctype == "text/html" and not text_parts:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    html = payload.decode(charset, errors="replace")
                    clean = re.sub(r"<[^>]+>", " ", html)
                    clean = re.sub(r"\s+", " ", clean)
                    text_parts.append(clean)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            text_parts.append(payload.decode(charset, errors="replace"))
    return "\n".join(text_parts)

def _score_shipping_email(subject, body):
    combined = (subject + " " + body).lower()
    score = 0
    for kw in SHIPPING_KEYWORDS:
        if kw in combined:
            score += 1
    return score

def _extract_tracking_numbers(text):
    found = {}
    for regex, carrier in TRACKING_REGEXES:
        for match in regex.finditer(text):
            tn = match.group(1).strip().upper()
            if tn not in found:
                if carrier == "auto":
                    found[tn] = detect_carrier(tn)
                else:
                    found[tn] = carrier
    results = []
    for tn, carrier in found.items():
        if len(tn) < 10:
            continue
        if tn == "0" * len(tn):
            continue
        if re.match(r"^\d{10}$", tn):
            continue
        results.append((tn, carrier))
    return results


@app.route("/test-imap", methods=["POST"])
def test_imap():
    body = request.get_json(force=True)
    preset = body.get("preset", "custom")
    host = body.get("host", "")
    port = int(body.get("port", 993))
    use_ssl = body.get("ssl", True)
    username = body.get("username", "")
    password = body.get("password", "")

    if preset in IMAP_PRESETS and not host:
        p = IMAP_PRESETS[preset]
        host = p["host"]
        port = p["port"]
        use_ssl = p["ssl"]

    if not host or not username or not password:
        return jsonify({"ok": False, "error": "Host, username, and password are required."}), 400

    try:
        if use_ssl:
            conn = imaplib.IMAP4_SSL(host, port, timeout=15)
        else:
            conn = imaplib.IMAP4(host, port, timeout=15)

        conn.login(username, password)
        status, mailboxes = conn.list()
        mailbox_count = len(mailboxes) if mailboxes else 0
        conn.logout()
        return jsonify({
            "ok": True,
            "message": f"Connected successfully! Found {mailbox_count} mailbox(es).",
        })

    except imaplib.IMAP4.error as e:
        err = str(e)
        hint = ""
        if preset == "gmail" or "gmail" in host.lower():
            hint = (
                "Gmail requires an App Password (not your regular password). "
                "Go to myaccount.google.com > Security > 2-Step Verification > "
                "App passwords, generate one, and use that here."
            )
        elif preset == "icloud" or "me.com" in host.lower():
            hint = (
                "iCloud requires an app-specific password. "
                "Go to appleid.apple.com > Sign-In and Security > "
                "App-Specific Passwords to generate one."
            )
        elif preset == "yahoo" or "yahoo" in host.lower():
            hint = "Yahoo requires an app password. Go to Yahoo Account Security > Generate app password."
        elif "authentication" in err.lower() or "login" in err.lower():
            hint = "Check your username and password. Some providers require app-specific passwords."
        return jsonify({"ok": False, "error": f"IMAP login failed: {err}", "hint": hint}), 401

    except Exception as e:
        return jsonify({
            "ok": False,
            "error": f"Connection error: {str(e)}",
            "hint": "Check the server address and port. Make sure your firewall allows the connection.",
        }), 500


@app.route("/import-imap", methods=["POST"])
def import_imap():
    body = request.get_json(force=True)
    preset = body.get("preset", "custom")
    host = body.get("host", "")
    port = int(body.get("port", 993))
    use_ssl = body.get("ssl", True)
    username = body.get("username", "")
    password = body.get("password", "")
    folder = body.get("folder", "INBOX")
    days_back = int(body.get("days_back", 30))
    search_criteria = body.get("search_criteria", "")

    if preset in IMAP_PRESETS and not host:
        p = IMAP_PRESETS[preset]
        host = p["host"]
        port = p["port"]
        use_ssl = p["ssl"]

    if not host or not username or not password:
        return jsonify({"ok": False, "error": "Host, username, and password are required."}), 400

    try:
        if use_ssl:
            conn = imaplib.IMAP4_SSL(host, port, timeout=30)
        else:
            conn = imaplib.IMAP4(host, port, timeout=30)

        conn.login(username, password)

        status, data = conn.select(folder, readonly=True)
        if status != "OK":
            conn.logout()
            return jsonify({"ok": False, "error": f"Cannot open folder '{folder}'."}), 400

        if search_criteria:
            search_q = search_criteria
        else:
            since_date = (datetime.now() - timedelta(days=days_back)).strftime("%d-%b-%Y")
            search_q = f'(SINCE {since_date})'

        status, msg_ids_raw = conn.search(None, search_q)
        if status != "OK" or not msg_ids_raw[0]:
            conn.logout()
            return jsonify({
                "ok": True,
                "tracking_numbers": [],
                "stats": {"emails_scanned": 0, "shipping_emails_found": 0, "tracking_numbers_found": 0},
                "message": "No emails found matching the criteria.",
            })

        msg_ids = msg_ids_raw[0].split()
        emails_scanned = len(msg_ids)

        if len(msg_ids) > 500:
            msg_ids = msg_ids[-500:]
            emails_scanned = 500

        all_tracking = {}
        shipping_emails_found = 0

        for mid in msg_ids:
            try:
                status, msg_data = conn.fetch(mid, "(RFC822)")
                if status != "OK" or not msg_data[0]:
                    continue

                raw_email = msg_data[0][1]
                msg = email_lib.message_from_bytes(raw_email)

                subject = _decode_header_value(msg.get("Subject", ""))
                from_addr = _decode_header_value(msg.get("From", ""))
                date_str = _decode_header_value(msg.get("Date", ""))

                try:
                    parsed_date = email_lib.utils.parsedate_to_datetime(date_str)
                    iso_date = parsed_date.isoformat()
                except Exception:
                    iso_date = date_str

                body_text = _get_email_text(msg)
                score = _score_shipping_email(subject, body_text)
                if score < 2:
                    continue

                shipping_emails_found += 1
                combined_text = subject + "\n" + body_text
                found_nums = _extract_tracking_numbers(combined_text)

                for tn, carrier in found_nums:
                    if tn not in all_tracking:
                        from_clean = from_addr
                        m = re.search(r"<([^>]+)>", from_addr)
                        if m:
                            from_clean = m.group(1)

                        all_tracking[tn] = {
                            "tracking_number": tn,
                            "carrier": carrier,
                            "source_subject": subject[:200],
                            "source_from": from_clean,
                            "source_date": iso_date,
                        }
            except Exception:
                continue

        conn.logout()

        results = []
        for tn, info in all_tracking.items():
            carrier_upper = info["carrier"].upper()
            tn_short = tn[-6:] if len(tn) > 6 else tn
            info["label"] = f"{carrier_upper} #...{tn_short} (from {info['source_from']})"
            results.append(info)

        results.sort(key=lambda x: x.get("source_date", ""), reverse=True)

        return jsonify({
            "ok": True,
            "tracking_numbers": results,
            "stats": {
                "emails_scanned": emails_scanned,
                "shipping_emails_found": shipping_emails_found,
                "tracking_numbers_found": len(results),
            },
            "message": (
                f"Scanned {emails_scanned} emails, found {shipping_emails_found} shipping emails "
                f"with {len(results)} unique tracking number(s)."
            ),
        })

    except imaplib.IMAP4.error as e:
        err = str(e)
        hint = ""
        if "authentication" in err.lower() or "login" in err.lower():
            hint = "Authentication failed. Check username/password. Some providers need app-specific passwords."
        return jsonify({"ok": False, "error": f"IMAP error: {err}", "hint": hint}), 401

    except Exception as e:
        return jsonify({"ok": False, "error": f"Error: {str(e)}"}), 500


# ─── static file serving ─────────────────────────────────────────────
@app.route("/")
def serve_index():
    return send_from_directory(".", "zxcv-tracker.html")

# ─── background poller ───────────────────────────────────────────────
def _background_check():
    while True:
        time.sleep(CHECK_INTERVAL)
        try:
            pkgs = _load_json(PKG_FILE, {})
            if not pkgs:
                continue
        except Exception:
            pass

# ─── main ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print(f"zxcv Package Tracker -- Proxy Server")
    print(f"http://localhost:{PORT}")
    print(f"Data dir: {DATA_DIR}")

    bg = threading.Thread(target=_background_check, daemon=True)
    bg.start()

    app.run(host="0.0.0.0", port=PORT, debug=False)
