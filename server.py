#!/usr/bin/env python3
"""
किसान हाट बजार — shared backend (server).

Dependency-light: Python 3 standard library only + SQLite.
No accounts are created and no secrets live in this file; configuration
comes from environment variables:

  PORT         Port to listen on            (default 8000)
  HOST         Bind address                 (default 0.0.0.0)
  DB_PATH      SQLite database file         (default ./data/kisan.db)
  UPLOAD_DIR   Uploaded photo directory     (default ./data/uploads)
  ADMIN_TOKEN  Token for admin hide/reports  (unset = admin endpoints off)
  PRIVACY_DEVELOPER / PRIVACY_EMAIL / PRIVACY_DATE
               Filled into the /privacy page (placeholders until set)

Run locally:  python3 server.py

Chat: buyers carry a device-generated token (X-User-Token header, only its
hash is stored) plus a display name; sellers authenticate with the listing
owner token (X-Owner-Token / X-Owner-Tokens). Polling only, no websockets
and no push notifications yet.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

# --------------------------------------------------------------------------
# Reference data — must match the Android app (Data.kt)
# --------------------------------------------------------------------------

CATEGORIES = ["तरकारी", "फलफूल", "अन्न-दाल", "बीउ", "मल", "पशुपन्छी", "मेसिन", "अन्य"]
UNITS = ["के.जी.", "दर्जन", "गोटा", "लिटर", "क्विन्टल", "प्याकेट", "मन"]
DISTRICTS = ['ताप्लेजुङ', 'पाँचथर', 'इलाम', 'झापा', 'मोरङ', 'सुनसरी', 'धनकुटा', 'तेह्रथुम', 'सङ्खुवासभा', 'भोजपुर', 'सोलुखुम्बु', 'ओखलढुङ्गा', 'खोटाङ', 'उदयपुर', 'सप्तरी', 'सिराहा', 'धनुषा', 'महोत्तरी', 'सर्लाही', 'रौतहट', 'बारा', 'पर्सा', 'दोलखा', 'रामेछाप', 'सिन्धुली', 'काभ्रेपलाञ्चोक', 'सिन्धुपाल्चोक', 'रसुवा', 'नुवाकोट', 'धादिङ', 'चितवन', 'मकवानपुर', 'भक्तपुर', 'ललितपुर', 'काठमाडौँ', 'गोरखा', 'मनाङ', 'मुस्ताङ', 'म्याग्दी', 'कास्की', 'लमजुङ', 'तनहुँ', 'नवलपुर', 'स्याङ्जा', 'पर्वत', 'बागलुङ', 'रुकुम पूर्व', 'रोल्पा', 'प्युठान', 'गुल्मी', 'अर्घाखाँची', 'पाल्पा', 'नवलपरासी पश्चिम', 'रूपन्देही', 'कपिलवस्तु', 'दाङ', 'बाँके', 'बर्दिया', 'डोल्पा', 'मुगु', 'हुम्ला', 'जुम्ला', 'कालिकोट', 'दैलेख', 'जाजरकोट', 'रुकुम पश्चिम', 'सल्यान', 'सुर्खेत', 'बाजुरा', 'बझाङ', 'दार्चुला', 'बैतडी', 'डडेल्धुरा', 'डोटी', 'अछाम', 'कैलाली', 'कञ्चनपुर']

MAX_BODY_BYTES = 3 * 1024 * 1024          # whole JSON body (photo included)
MAX_PHOTO_BYTES = 2 * 1024 * 1024         # decoded photo
PHOTO_TYPES = {                            # magic bytes -> extension
    b"\xff\xd8\xff": "jpg",
    b"\x89PNG\r\n\x1a\n": "png",
    b"RIFF": "webp",                       # + WEBP at offset 8, checked below
}

DB_PATH = os.environ.get("DB_PATH", str(Path(__file__).parent / "data" / "kisan.db"))
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", str(Path(__file__).parent / "data" / "uploads")))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")

_db_lock = threading.Lock()


def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with _db_lock, db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS listings (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL CHECK (type IN ('sell','buy')),
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                district TEXT NOT NULL,
                price INTEGER NOT NULL,
                unit TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                seller_name TEXT NOT NULL,
                mobile TEXT NOT NULL,
                whatsapp TEXT NOT NULL DEFAULT '',
                photo_path TEXT,
                owner_token_hash TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_listings_created
                ON listings(hidden, created_at DESC);
            CREATE TABLE IF NOT EXISTS reports (
                id TEXT PRIMARY KEY,
                listing_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            -- In-app chat: buyer identified by a device-generated user
            -- token (only its hash stored), seller by the listing's
            -- owner token. No accounts / OTP.
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                listing_id TEXT NOT NULL,
                buyer_token_hash TEXT NOT NULL,
                buyer_name TEXT NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0,
                buyer_last_read_at INTEGER NOT NULL DEFAULT 0,
                seller_last_read_at INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                UNIQUE (listing_id, buyer_token_hash)
            );
            CREATE INDEX IF NOT EXISTS idx_conv_buyer
                ON conversations(buyer_token_hash, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_conv_listing
                ON conversations(listing_id, updated_at DESC);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                sender_role TEXT NOT NULL CHECK (sender_role IN ('buyer','seller')),
                body TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_msg_conv
                ON messages(conversation_id, id);
            CREATE TABLE IF NOT EXISTS chat_reports (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                reporter_role TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )


# --------------------------------------------------------------------------
# Rate limiting (in-memory, per IP; resets on restart — good enough for v1)
# --------------------------------------------------------------------------

_rate_lock = threading.Lock()
_rate_hits = {}  # (ip, bucket) -> [timestamps]


def rate_limited(ip, bucket, limit, window_seconds=3600):
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate_hits.get((ip, bucket), []) if now - t < window_seconds]
        if len(hits) >= limit:
            _rate_hits[(ip, bucket)] = hits
            return True
        hits.append(now)
        _rate_hits[(ip, bucket)] = hits
        return False


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

DEVANAGARI = "०१२३४५६७८९"


def ascii_digits(text):
    return "".join(str(DEVANAGARI.index(c)) if c in DEVANAGARI else c for c in str(text))


def normalize_phone(raw):
    """Return canonical 10-digit Nepali mobile, or None if invalid."""
    digits = re.sub(r"\D", "", ascii_digits(raw or ""))
    if digits.startswith("977") and len(digits) == 13:
        digits = digits[3:]
    if digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if re.fullmatch(r"9[678]\d{8}", digits):
        return digits
    return None


class BadRequest(Exception):
    pass


def clean_text(value, field, min_len, max_len, required=True):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise BadRequest(f"{field} पाठ हुनुपर्छ")
    value = value.strip()
    if required and len(value) < min_len:
        raise BadRequest(f"{field} धेरै छोटो छ")
    if len(value) > max_len:
        raise BadRequest(f"{field} धेरै लामो छ")
    return value


def validate_listing(data):
    if not isinstance(data, dict):
        raise BadRequest("JSON object चाहिन्छ")
    type_ = data.get("type", "sell")
    if type_ not in ("sell", "buy"):
        raise BadRequest("type sell वा buy हुनुपर्छ")
    title = clean_text(data.get("title"), "सामानको नाम", 2, 80)
    category = data.get("category")
    if category not in CATEGORIES:
        raise BadRequest("वर्ग मिलेन")
    district = data.get("district")
    if district not in DISTRICTS:
        raise BadRequest("जिल्ला मिलेन")
    price = data.get("price")
    if isinstance(price, str):
        price = int(ascii_digits(price)) if ascii_digits(price).isdigit() else None
    if not isinstance(price, int) or isinstance(price, bool) or not (1 <= price <= 10_000_000):
        raise BadRequest("दररेट मिलेन")
    unit = data.get("unit", "के.जी.")
    if unit not in UNITS:
        raise BadRequest("एकाइ मिलेन")
    description = clean_text(data.get("description", ""), "विवरण", 0, 1000, required=False)
    seller = clean_text(data.get("sellerName"), "नाम", 2, 60)
    mobile = normalize_phone(data.get("mobile"))
    if not mobile:
        raise BadRequest("मोबाइल नम्बर मिलेन (९८XXXXXXXX जस्तो हुनुपर्छ)")
    whatsapp_raw = (data.get("whatsapp") or "").strip()
    whatsapp = ""
    if whatsapp_raw:
        whatsapp = normalize_phone(whatsapp_raw)
        if not whatsapp:
            raise BadRequest("WhatsApp नम्बर मिलेन")
    photo = decode_photo(data.get("photoBase64"))
    return {
        "type": type_, "title": title, "category": category, "district": district,
        "price": price, "unit": unit, "description": description,
        "seller_name": seller, "mobile": mobile, "whatsapp": whatsapp,
        "photo": photo,
    }


def decode_photo(value):
    """Return (bytes, ext) or None. Validates size and real image magic bytes."""
    if not value:
        return None
    if not isinstance(value, str):
        raise BadRequest("फोटो मिलेन")
    if "," in value[:64] and value[:5] == "data:":  # strip data URI prefix
        value = value.split(",", 1)[1]
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception:
        raise BadRequest("फोटो मिलेन")
    if len(raw) > MAX_PHOTO_BYTES:
        raise BadRequest("फोटो धेरै ठूलो छ (२ MB भन्दा सानो राख्नुहोस्)")
    for magic, ext in PHOTO_TYPES.items():
        if raw.startswith(magic):
            if ext == "webp" and raw[8:12] != b"WEBP":
                break
            return raw, ext
    raise BadRequest("फोटो JPG, PNG वा WebP हुनुपर्छ")


def row_to_listing(row):
    return {
        "id": row["id"],
        "type": row["type"],
        "title": row["title"],
        "category": row["category"],
        "district": row["district"],
        "price": row["price"],
        "unit": row["unit"],
        "description": row["description"],
        "sellerName": row["seller_name"],
        "mobile": row["mobile"],
        "whatsapp": row["whatsapp"],
        "photoUrl": f"/photos/{row['photo_path']}" if row["photo_path"] else None,
        "createdAt": row["created_at"],
    }


# --------------------------------------------------------------------------
# Chat helpers
# --------------------------------------------------------------------------

MAX_MESSAGE_CHARS = 1000


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def valid_user_token(token):
    """Device-generated buyer identity token (client makes a long random one)."""
    return bool(token) and 16 <= len(token) <= 128 and re.fullmatch(r"[A-Za-z0-9._-]+", token)


def row_to_conversation(conn, row, role):
    """row: conversations JOIN listings. role: caller's side."""
    last = conn.execute(
        "SELECT body, sender_role, created_at FROM messages "
        "WHERE conversation_id=? ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
    other = "seller" if role == "buyer" else "buyer"
    last_read = row["buyer_last_read_at"] if role == "buyer" else row["seller_last_read_at"]
    unread = conn.execute(
        "SELECT COUNT(*) c FROM messages WHERE conversation_id=? "
        "AND sender_role=? AND created_at>?",
        (row["id"], other, last_read)).fetchone()["c"]
    return {
        "id": row["id"],
        "listingId": row["listing_id"],
        "listingTitle": row["listing_title"],
        "listingPhotoUrl": f"/photos/{row['photo_path']}" if row["photo_path"] else None,
        "buyerName": row["buyer_name"],
        "sellerName": row["seller_name"],
        "role": role,
        "blocked": bool(row["blocked"]),
        "lastMessage": last["body"] if last else "",
        "lastMessageAt": last["created_at"] if last else row["created_at"],
        "unreadCount": unread,
        "createdAt": row["created_at"],
    }


CONV_SELECT = (
    "SELECT c.*, l.title AS listing_title, l.seller_name, l.photo_path, "
    "l.owner_token_hash, l.hidden AS listing_hidden "
    "FROM conversations c JOIN listings l ON l.id=c.listing_id "
)


# --------------------------------------------------------------------------
# Privacy page (Nepali; placeholders until env vars are set)
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Public website (served at /) — same API as the Android app.
# Nepali marketplace UI: browse/search/filter, detail, post with photo,
# phone/WhatsApp, and buyer<->seller chat + voice/video call invites.
# Identity without accounts, same as the app: buyer token + owner tokens
# live in the browser's localStorage.
# --------------------------------------------------------------------------

SITE_URL = os.environ.get("SITE_URL", "https://kisan-haat-bazaar.onrender.com")


def robots_txt():
    return ("User-agent: *\nAllow: /\nDisallow: /api/\n"
            f"Sitemap: {SITE_URL}/sitemap.xml\n")


def sitemap_xml():
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f'<url><loc>{SITE_URL}/</loc><changefreq>daily</changefreq>'
            '<priority>1.0</priority></url>\n'
            f'<url><loc>{SITE_URL}/privacy</loc><changefreq>monthly</changefreq>'
            '<priority>0.3</priority></url>\n</urlset>\n')


def home_html():
    page = _HOME_HTML
    page = page.replace("__SITE_URL__", SITE_URL)
    page = page.replace("__DISTRICTS_JSON__",
                        json.dumps(DISTRICTS, ensure_ascii=False))
    page = page.replace("__CATEGORIES_JSON__",
                        json.dumps(CATEGORIES, ensure_ascii=False))
    page = page.replace("__UNITS_JSON__",
                        json.dumps(UNITS, ensure_ascii=False))
    return page


_HOME_HTML = r"""<!DOCTYPE html>
<html lang="ne">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="google-site-verification" content="WTFYmJDM5ywO6GoFb3ml40jqeZQfhmYvu3v6qlK-268" />
<title>किसान हाट बजार — नेपालभर कृषि सामान किनबेच</title>
<meta name="description" content="किसान हाट बजार: नेपालका सबै ७७ जिल्लामा तरकारी, फलफूल, अन्न-दाल, बीउ, मल, पशुपन्छी र मेसिन किनबेच गर्नुहोस्। दररेट हेरेर फोन, WhatsApp, च्याट वा भ्वाइस/भिडियो कलमा सिधै सम्पर्क गर्नुहोस्।">
<link rel="canonical" href="__SITE_URL__/">
<meta property="og:type" content="website">
<meta property="og:site_name" content="किसान हाट बजार">
<meta property="og:title" content="किसान हाट बजार — नेपालभर कृषि सामान किनबेच">
<meta property="og:description" content="सबै ७७ जिल्लामा कृषि सामान किनबेच। दररेट हेरेर सिधै सम्पर्क गर्नुहोस्।">
<meta property="og:url" content="__SITE_URL__/">
<meta property="og:locale" content="ne_NP">
<meta name="twitter:card" content="summary">
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"WebSite","name":"किसान हाट बजार","url":"__SITE_URL__/","inLanguage":"ne"}
</script>
<style>
*{box-sizing:border-box}body{font-family:sans-serif;margin:0;background:#fff8e1;color:#222}
header{background:#1b5e20;color:#fff;padding:22px 16px;text-align:center}
header h1{margin:0;font-size:32px}header p{margin:6px 0 0;color:#c8e6c9}
main{max-width:1000px;margin:0 auto;padding:14px}
.controls{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.controls input,.controls select{padding:11px;border:1px solid #bbb;border-radius:10px;font-size:16px;background:#fff}
.controls input[type=search]{flex:2;min-width:180px}.controls select{flex:1;min-width:140px}
button{background:#43a047;color:#fff;border:0;border-radius:10px;padding:11px 16px;font-size:16px;cursor:pointer}
button.secondary{background:#fff;color:#1b5e20;border:1px solid #43a047}
button.danger{background:#c62828}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}
.card{background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.12);cursor:pointer}
.card img{width:100%;height:150px;object-fit:cover;display:block;background:#e8f5e9}
.card .emoji{height:150px;display:flex;align-items:center;justify-content:center;font-size:64px;background:linear-gradient(135deg,#43a047,#1b5e20)}
.card .body{padding:12px}.price{color:#1b5e20;font-weight:bold;font-size:18px}
.badge{display:inline-block;background:#ffc107;color:#000;border-radius:6px;padding:1px 7px;font-size:12px;font-weight:bold}
.type{font-size:13px;color:#555}.muted{color:#666}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.55);display:none;align-items:flex-start;justify-content:center;overflow:auto;padding:14px;z-index:10}
.modal.open{display:flex}.sheet{background:#fff;border-radius:16px;max-width:560px;width:100%;padding:18px;margin:auto}
.sheet img{width:100%;max-height:300px;object-fit:cover;border-radius:12px}
.sheet label{display:block;margin:10px 0 4px;font-weight:bold}
.sheet input,.sheet select,.sheet textarea{width:100%;padding:11px;border:1px solid #bbb;border-radius:10px;font-size:16px}
.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.row>*{flex:1;text-align:center}
a.btn{background:#43a047;color:#fff;border-radius:10px;padding:11px 16px;text-decoration:none;display:inline-block}
a.btn.wa{background:#25d366}
#chatMsgs{max-height:300px;overflow:auto;border:1px solid #ddd;border-radius:12px;padding:10px;margin:10px 0;background:#fafafa}
.msg{margin:6px 0;padding:8px 11px;border-radius:12px;max-width:82%;clear:both}
.msg.me{background:#1b5e20;color:#fff;float:right}.msg.them{background:#eee;float:left}
.clear{clear:both}
footer{text-align:center;color:#666;padding:24px 12px}
.notice{background:#fff3cd;border:1px solid #ffc107;border-radius:12px;padding:12px;margin:12px 0}
</style>
</head>
<body>
<header>
<h1>🌾 किसान हाट बजार</h1>
<p>नेपालभर कृषि सामान किनबेच — सबै ७७ जिल्ला</p>
</header>
<main>
<div class="controls">
<input type="search" id="q" placeholder="सामान खोज्नुहोस्… जस्तै: गोलभेँडा">
<select id="type"><option value="">बेच्ने र किन्ने सबै</option>
<option value="sell">बेच्ने सामान</option><option value="buy">किन्न खोजेको</option></select>
<select id="category"><option value="">सबै वर्ग</option></select>
<select id="district"><option value="">सबै जिल्ला (७७)</option></select>
</div>
<div class="row">
<button id="postBtn">➕ आफ्नो विज्ञापन हाल्नुहोस्</button>
<button id="chatsBtn" class="secondary">💬 मेरा कुराकानी</button>
</div>
<p id="status" class="muted">विज्ञापन ल्याउँदै…</p>
<div class="grid" id="grid"></div>
<noscript><div class="notice">विज्ञापन हेर्न ब्राउजरमा JavaScript चाहिन्छ।
किसान हाट बजारमा नेपालका सबै ७७ जिल्लाका किसानले तरकारी, फलफूल, अन्न-दाल,
बीउ, मल, पशुपन्छी र मेसिन किनबेच गर्न सक्छन्।</div></noscript>
</main>
<footer>किसान हाट बजार · <a href="/privacy">गोपनीयता नीति</a><br>
<span class="muted">नमुना चिन्ह भएका विज्ञापन उदाहरण मात्र हुन्, त्यसमा सम्पर्क नम्बर छैन।</span></footer>

<div class="modal" id="detailModal"><div class="sheet" id="detailSheet"></div></div>
<div class="modal" id="postModal"><div class="sheet">
<h2>आफ्नो विज्ञापन हाल्नुहोस्</h2>
<label>बेच्ने कि किन्न खोजेको?</label>
<select id="pType"><option value="sell">बेच्ने</option><option value="buy">किन्न खोजेको</option></select>
<label>सामानको नाम *</label><input id="pTitle" maxlength="80" placeholder="जस्तै: ताजा गोलभेँडा">
<label>वर्ग *</label><select id="pCategory"></select>
<label>जिल्ला *</label><select id="pDistrict"></select>
<label>दररेट (रु.) *</label><input id="pPrice" type="number" min="1" inputmode="numeric">
<label>एकाइ *</label><select id="pUnit"></select>
<label>विवरण</label><textarea id="pDesc" rows="3" maxlength="1000"></textarea>
<label>तपाईंको नाम *</label><input id="pName" maxlength="60">
<label>मोबाइल नम्बर *</label><input id="pMobile" inputmode="tel" placeholder="98XXXXXXXX">
<label>WhatsApp नम्बर (फरक भए मात्र)</label><input id="pWhatsapp" inputmode="tel">
<label>फोटो</label><input id="pPhoto" type="file" accept="image/*">
<p class="muted">नाम र नम्बर विज्ञापनमा सबैले देख्छन्।</p>
<div class="row"><button id="pSubmit">विज्ञापन हाल्नुहोस्</button>
<button class="secondary" onclick="closeModal('postModal')">रद्द गर्नुहोस्</button></div>
<p id="pError" style="color:#c62828"></p>
</div></div>

<div class="modal" id="chatModal"><div class="sheet">
<h2 id="chatTitle">कुराकानी</h2>
<div id="chatList"></div>
<div id="chatBox" style="display:none">
<div id="chatMsgs"></div><div class="clear"></div>
<div class="row">
<input id="chatInput" placeholder="मेसेज लेख्नुहोस्…" maxlength="1000" style="flex:3;padding:11px;border:1px solid #bbb;border-radius:10px;font-size:16px">
<button id="chatSend">पठाउनुहोस्</button></div>
<div class="row">
<button id="voiceBtn">📞 भ्वाइस कल</button>
<button id="videoBtn">🎥 भिडियो कल</button></div>
<p class="muted">कल अर्को पक्षले च्याटमा आएको निम्तोबाट जोडिएपछि चल्छ।
एप बन्द भए सूचना आउँदैन (push notification अझै छैन)।</p>
</div>
<div class="row"><button class="secondary" onclick="closeChat()">बन्द गर्नुहोस्</button></div>
</div></div>

<script>
const DISTRICTS=__DISTRICTS_JSON__, CATEGORIES=__CATEGORIES_JSON__, UNITS=__UNITS_JSON__;
const EMOJI={"तरकारी":"🥬","फलफूल":"🍎","अन्न-दाल":"🌾","बीउ":"🌱","मल":"🧺","पशुपन्छी":"🐄","मेसिन":"🚜","अन्य":"📦"};
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function fillSelect(el,items){items.forEach(v=>{const o=document.createElement("option");o.value=v;o.textContent=v;el.appendChild(o);});}
fillSelect($("category"),CATEGORIES);fillSelect($("district"),DISTRICTS);
fillSelect($("pCategory"),CATEGORIES);fillSelect($("pDistrict"),DISTRICTS);
fillSelect($("pUnit"),UNITS);

// Identity without accounts (same as app): tokens in localStorage.
function userToken(){let t=localStorage.getItem("khb_user_token");
 if(!t){t=crypto.randomUUID()+crypto.randomUUID();localStorage.setItem("khb_user_token",t);}return t;}
function ownerTokens(){try{return JSON.parse(localStorage.getItem("khb_owner_tokens")||"{}");}catch(e){return{};}}
function chatHeaders(){const h={"X-User-Token":userToken()};
 const all=Object.values(ownerTokens());if(all.length)h["X-Owner-Tokens"]=all.join(",");return h;}

let listings=[];
async function load(){
 const p=new URLSearchParams({limit:"100"});
 if($("q").value.trim())p.set("q",$("q").value.trim());
 if($("type").value)p.set("type",$("type").value);
 if($("category").value)p.set("category",$("category").value);
 if($("district").value)p.set("district",$("district").value);
 $("status").textContent="विज्ञापन ल्याउँदै…";
 try{
  const r=await fetch("/api/listings?"+p);const d=await r.json();
  listings=d.listings||[];
  $("status").textContent=listings.length?listings.length+" वटा विज्ञापन भेटियो।":
   "अहिले विज्ञापन छैन। पहिलो विज्ञापन तपाईं हाल्नुहोस्!";
  $("grid").innerHTML=listings.map((l,i)=>`
   <div class="card" onclick="showDetail(${i})">
    ${l.photoUrl?`<img src="${esc(l.photoUrl)}" alt="${esc(l.title)}">`
      :`<div class="emoji">${EMOJI[l.category]||"📦"}</div>`}
    <div class="body">
     ${l.isSample?'<span class="badge">नमुना</span>':""}
     <div class="type">${l.type==="sell"?"बेच्ने":"किन्न खोजेको"} · ${esc(l.category)} · ${esc(l.district)}</div>
     <strong>${esc(l.title)}</strong>
     <div class="price">रु. ${esc(l.price)} / ${esc(l.unit)}</div>
    </div></div>`).join("");
 }catch(e){$("status").textContent="सर्भर पुगिएन, केही बेरपछि फेरि प्रयास गर्नुहोस्।";}
}
["q","type","category","district"].forEach(id=>{
 $(id).addEventListener("input",()=>{clearTimeout(window._t);window._t=setTimeout(load,350);});});

function closeModal(id){$(id).classList.remove("open");}
document.querySelectorAll(".modal").forEach(m=>m.addEventListener("click",e=>{if(e.target===m)m.classList.remove("open");}));

function showDetail(i){
 const l=listings[i];const wa=(l.whatsapp||l.mobile||"").replace(/\D/g,"");
 const waFull=wa.startsWith("977")?wa:"977"+wa;
 $("detailSheet").innerHTML=`
  ${l.photoUrl?`<img src="${esc(l.photoUrl)}" alt="${esc(l.title)}">`:""}
  <h2>${esc(l.title)} ${l.isSample?'<span class="badge">नमुना</span>':""}</h2>
  <p class="price">रु. ${esc(l.price)} / ${esc(l.unit)}</p>
  <p>${l.type==="sell"?"बेच्ने":"किन्न खोजेको"} · ${esc(l.category)} · ${esc(l.district)} जिल्ला</p>
  <p>${esc(l.description||"")}</p>
  ${l.isSample?'<div class="notice">यो नमुना विज्ञापन हो, यसमा सम्पर्क नम्बर छैन र मेसेज/कल पनि गर्न मिल्दैन। आफ्नो सामान बेच्न विज्ञापन हाल्नुहोस्।</div>'
   :`<p><strong>${esc(l.sellerName)}</strong><br>📱 ${esc(l.mobile)}</p>
     <div class="row">
      <a class="btn" href="tel:+977${esc(l.mobile)}">📞 फोन गर्नुहोस्</a>
      <a class="btn wa" target="_blank" rel="noopener" href="https://wa.me/${waFull}">WhatsApp</a>
     </div>
     <div class="row"><button onclick="startChat('${esc(l.id)}','${esc(l.title).replace(/'/g,"")}')">💬 मेसेज / कल गर्नुहोस्</button></div>`}
  <div class="row"><button class="secondary" onclick="closeModal('detailModal')">बन्द गर्नुहोस्</button></div>`;
 $("detailModal").classList.add("open");
}

$("postBtn").onclick=()=>$("postModal").classList.add("open");
function photoBase64(file){return new Promise(res=>{
 if(!file)return res(null);
 const img=new Image();const url=URL.createObjectURL(file);
 img.onload=()=>{const s=Math.min(1,1280/Math.max(img.width,img.height));
  const c=document.createElement("canvas");c.width=img.width*s;c.height=img.height*s;
  c.getContext("2d").drawImage(img,0,0,c.width,c.height);
  URL.revokeObjectURL(url);res(c.toDataURL("image/jpeg",0.82).split(",")[1]);};
 img.onerror=()=>res(null);img.src=url;});}
$("pSubmit").onclick=async()=>{
 $("pError").textContent="";
 const body={type:$("pType").value,title:$("pTitle").value.trim(),
  category:$("pCategory").value,district:$("pDistrict").value,
  price:Number($("pPrice").value),unit:$("pUnit").value,
  description:$("pDesc").value.trim(),sellerName:$("pName").value.trim(),
  mobile:$("pMobile").value.trim(),whatsapp:$("pWhatsapp").value.trim()};
 const photo=await photoBase64($("pPhoto").files[0]);
 if(photo)body.photoBase64=photo;
 try{
  const r=await fetch("/api/listings",{method:"POST",
   headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const d=await r.json();
  if(!r.ok)throw new Error(d.error||"विज्ञापन हाल्न सकिएन");
  if(d.listing&&d.ownerToken){const t=ownerTokens();
   t[d.listing.id]=d.ownerToken;
   localStorage.setItem("khb_owner_tokens",JSON.stringify(t));}
  localStorage.setItem("khb_name",body.sellerName);
  closeModal("postModal");alert("विज्ञापन हालियो! धन्यवाद।");load();
 }catch(e){$("pError").textContent=e.message;}
};

// ---- Chat + calls -------------------------------------------------------
let activeConv=null,chatTimer=null,lastMsgId=0,myRole="buyer";
async function api(path,opts={}){opts.headers={...(opts.headers||{}),...chatHeaders(),
 "Content-Type":"application/json"};
 const r=await fetch(path,opts);const d=await r.json().catch(()=>({}));
 if(!r.ok)throw new Error(d.error||"सर्भर पुगिएन");return d;}
async function startChat(listingId,title){
 let name=localStorage.getItem("khb_name")||"";
 if(!name){name=prompt("तपाईंको नाम लेख्नुहोस् (अर्को पक्षले देख्ने नाम):")||"";
  if(!name.trim())return;localStorage.setItem("khb_name",name.trim());}
 try{const d=await api(`/api/listings/${listingId}/conversations`,
   {method:"POST",body:JSON.stringify({buyerName:name.trim()})});
  closeModal("detailModal");openConversation(d.conversation);
 }catch(e){alert(e.message);}
}
$("chatsBtn").onclick=async()=>{
 $("chatModal").classList.add("open");$("chatBox").style.display="none";
 $("chatTitle").textContent="मेरा कुराकानी";
 try{const d=await api("/api/conversations");
  $("chatList").innerHTML=d.conversations.length?d.conversations.map(c=>`
   <div class="card" style="margin:8px 0" onclick='openConversation(${JSON.stringify(c).replace(/'/g,"&#39;")})'>
    <div class="body"><strong>${esc(c.role==="seller"?c.buyerName:c.sellerName)}</strong>
    ${c.unreadCount?`<span class="badge">${c.unreadCount} नयाँ</span>`:""}
    <div class="type">${esc(c.listingTitle)}</div>
    <div class="muted">${esc((c.lastMessage||"").replace(/\[call:[^\]]+\]/g,"📞 कल निम्तो"))}</div>
    </div></div>`).join("")
   :'<p class="muted">अहिलेसम्म कुराकानी छैन। विज्ञापन खोलेर “मेसेज / कल गर्नुहोस्” थिच्नुहोस्।</p>';
 }catch(e){$("chatList").innerHTML='<p>'+esc(e.message)+"</p>";}
};
function openConversation(c){
 activeConv=c;myRole=c.role;lastMsgId=0;
 $("chatModal").classList.add("open");$("chatList").innerHTML="";
 $("chatBox").style.display="block";
 $("chatTitle").textContent=(c.role==="seller"?c.buyerName:c.sellerName)+" — "+c.listingTitle;
 $("chatMsgs").innerHTML="";pollMsgs();
 clearInterval(chatTimer);chatTimer=setInterval(pollMsgs,4000);
}
function closeChat(){clearInterval(chatTimer);activeConv=null;closeModal("chatModal");}
const CALL_RE=/\[call:(voice|video):([A-Za-z0-9-]+)\]/;
async function pollMsgs(){
 if(!activeConv)return;
 try{const d=await api(`/api/conversations/${activeConv.id}/messages?since=${lastMsgId}&limit=100`);
  d.messages.forEach(m=>{lastMsgId=Math.max(lastMsgId,m.id);
   const mine=m.senderRole===myRole;const invite=m.body.match(CALL_RE);
   const text=m.body.replace(CALL_RE,"").trim();
   const div=document.createElement("div");
   div.className="msg "+(mine?"me":"them");
   div.innerHTML=esc(text)+(invite?`<br><button style="margin-top:6px"
     onclick="joinCall('${invite[1]}','${invite[2]}')">
     ${mine?"कलमा फर्कनुहोस्":"📞 कलमा जोडिनुहोस्"}</button>`:"");
   $("chatMsgs").appendChild(div);});
  if(d.messages.length){const b=$("chatMsgs");b.scrollTop=b.scrollHeight;
   const clear=document.createElement("div");clear.className="clear";b.appendChild(clear);}
 }catch(e){/* keep polling */}
}
$("chatSend").onclick=async()=>{
 const body=$("chatInput").value.trim();if(!body||!activeConv)return;
 try{await api(`/api/conversations/${activeConv.id}/messages`,
   {method:"POST",body:JSON.stringify({body})});
  $("chatInput").value="";pollMsgs();
 }catch(e){alert(e.message);}
};
async function startCall(type){
 if(!activeConv)return;
 try{const d=await api(`/api/conversations/${activeConv.id}/call`,
   {method:"POST",body:JSON.stringify({type})});
  pollMsgs();joinCall(type,d.room);
 }catch(e){alert(e.message);}
}
function joinCall(type,room){
 const name=encodeURIComponent(localStorage.getItem("khb_name")||"किसान हाट बजार");
 const videoMuted=type==="video"?"false":"true";
 window.open(`https://meet.jit.si/${room}#config.prejoinPageEnabled=false`+
  `&config.startWithVideoMuted=${videoMuted}&config.startWithAudioMuted=false`+
  `&config.disableDeepLinking=true&userInfo.displayName=%22${name}%22`,"_blank");
}
$("voiceBtn").onclick=()=>startCall("voice");
$("videoBtn").onclick=()=>startCall("video");
load();
</script>
</body>
</html>
"""


def privacy_html():
    developer = os.environ.get("PRIVACY_DEVELOPER", "[विकासकर्ताको नाम]")
    email = os.environ.get("PRIVACY_EMAIL", "[तपाईंको इमेल]")
    date = os.environ.get("PRIVACY_DATE", "[मिति लेख्नुहोस्]")
    return f"""<!DOCTYPE html>
<html lang="ne"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>गोपनीयता नीति — किसान हाट बजार</title>
<style>body{{font-family:sans-serif;max-width:720px;margin:24px auto;padding:0 16px;line-height:1.7;color:#222}}</style>
</head><body>
<h1>गोपनीयता नीति — किसान हाट बजार</h1>
<p>अन्तिम अद्यावधिक: {date}</p>
<p>"किसान हाट बजार" एप {developer} द्वारा सञ्चालित छ। यो नीतिले एप प्रयोग गर्दा
कुन जानकारी सङ्कलन हुन्छ र कसरी प्रयोग हुन्छ भन्ने बताउँछ।</p>
<h2>१. हामीले सङ्कलन गर्ने जानकारी</h2>
<p>विज्ञापन हाल्दा तपाईंले दिने जानकारी मात्र सङ्कलन हुन्छ:</p>
<ul><li>नाम</li><li>मोबाइल नम्बर र WhatsApp नम्बर (दिनुभएमा)</li>
<li>जिल्ला</li><li>विज्ञापनका फोटो र विवरण (सामानको नाम, दररेट आदि)</li>
<li>एपभित्र किन्ने र बेच्नेले एक-अर्कालाई पठाएका मेसेज (च्याट) र मेसेज
पठाउँदा देखिने नाम — यी मेसेज सर्भरमा सुरक्षित रहन्छन्, ताकि दुवै पक्षले
कुराकानी हेर्न सकून्</li>
<li>भ्वाइस/भिडियो कल गर्दा माइक्रोफोन र क्यामेरा (भिडियो कलमा मात्र) —
कलको आवाज/भिडियो हाम्रो सर्भरमा रहँदैन र रेकर्ड हुँदैन (तल हेर्नुहोस्)</li></ul>
<h2>२. जानकारीको प्रयोग</h2>
<ul><li>तपाईंको विज्ञापन अन्य प्रयोगकर्तालाई देखाउन</li>
<li>किन्ने र बेच्नेले एक-अर्कालाई फोन/WhatsApp मार्फत सम्पर्क गर्न सकून् भनेर
सम्पर्क नम्बर विज्ञापनमा देखाउन</li>
<li>एपभित्रको च्याटमा किन्ने र बेच्नेले सामानबारे कुराकानी गर्न सकून् भनेर
मेसेज अर्को पक्षलाई देखाउन; च्याटका मेसेज ती दुई पक्षले मात्र देख्छन्,
अन्य प्रयोगकर्ताले देख्दैनन्</li>
<li>एपको सेवा सुधार गर्न</li></ul>
<p>विज्ञापनमा राखेको नाम र नम्बर एप प्रयोग गर्ने सबैले देख्न सक्छन्। त्यसैले
सार्वजनिक गर्न चाहेको नम्बर मात्र राख्नुहोस्।</p>
<h2>३. जानकारी साझेदारी</h2>
<p>हामी तपाईंको जानकारी विज्ञापन कम्पनी वा तेस्रो पक्षलाई बेच्दैनौं। विज्ञापनमा
तपाईं आफैँले राखेको जानकारी भने अन्य प्रयोगकर्ताले देख्छन्, किनभने किनबेचका
लागि त्यो आवश्यक छ।</p>
<p><strong>भ्वाइस/भिडियो कल:</strong> एपभित्रको कल Jitsi Meet
(meet.jit.si) सेवाबाट चल्छ। कल गर्दा तपाईंको आवाज, भिडियो (भिडियो कलमा)
र देखिने नाम त्यो सेवामार्फत अर्को पक्षसम्म जान्छ; कल हाम्रो सर्भरमा
रेकर्ड वा सुरक्षित हुँदैन। हरेक कलका लागि अनुमान गर्न नसकिने छुट्टै
कोठा (room) बनाइन्छ, र त्यसको निम्तो च्याटका दुई पक्षले मात्र देख्छन्।
कल गर्न नचाहनुभए माइक्रोफोन/क्यामेराको अनुमति नदिनुहोस् — बाँकी एप
त्यसबिना पनि चल्छ।</p>
<h2>४. जानकारी हटाउने अनुरोध</h2>
<p>तपाईं आफ्नो विज्ञापन एपबाटै हटाउन सक्नुहुन्छ (विज्ञापन हटाउँदा त्यसका
च्याट मेसेज पनि हट्छन्)। आफ्नो सबै जानकारी, च्याट मेसेजसहित, हटाउन
चाहनुहुन्छ भने {email} मा इमेल गर्नुहोस्; हामी उचित समयभित्र हटाइदिन्छौं।</p>
<h2>५. बालबालिका</h2>
<p>यो एप १३ वर्षमुनिका बालबालिकाका लागि होइन।</p>
<h2>६. नीतिमा परिवर्तन</h2>
<p>यो नीति समय-समयमा अद्यावधिक हुन सक्छ। परिवर्तन भए यही पेजमा देखाइनेछ।</p>
<h2>७. सम्पर्क</h2>
<p>प्रश्न भएमा: {email}<br>विकासकर्ता: {developer}</p>
</body></html>"""


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "KisanHaatBazaar/1.0"

    # -- helpers -----------------------------------------------------------
    def log_message(self, fmt, *args):  # keep logs short, no query strings
        print(f"{self.command} {urlparse(self.path).path} -> {args[1] if len(args) > 1 else ''}")

    def send_bytes(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Owner-Token, X-Owner-Tokens, X-User-Token, X-Admin-Token")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def error_json(self, code, message):
        self.send_json(code, {"error": message})

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise BadRequest("खाली अनुरोध")
        if length > MAX_BODY_BYTES:
            raise BadRequest("अनुरोध धेरै ठूलो छ")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise BadRequest("JSON मिलेन")

    def client_ip(self):
        # Behind a trusted host proxy the first X-Forwarded-For entry is the client.
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[0].strip() if fwd else self.client_address[0]

    def is_admin(self):
        token = self.headers.get("X-Admin-Token", "")
        return bool(ADMIN_TOKEN) and hmac.compare_digest(token, ADMIN_TOKEN)

    # -- routes ------------------------------------------------------------
    def do_OPTIONS(self):
        self.send_bytes(204, b"", "text/plain")

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                return self.send_bytes(
                    200, home_html().encode(), "text/html; charset=utf-8")
            if path == "/robots.txt":
                return self.send_bytes(
                    200, robots_txt().encode(), "text/plain; charset=utf-8")
            if path == "/sitemap.xml":
                return self.send_bytes(
                    200, sitemap_xml().encode(),
                    "application/xml; charset=utf-8")
            if path == "/health":
                return self.send_json(200, {"ok": True, "app": "किसान हाट बजार"})
            if path == "/privacy":
                return self.send_bytes(200, privacy_html().encode(), "text/html; charset=utf-8")
            if path == "/api/listings":
                return self.list_listings(query)
            if path == "/api/conversations":
                return self.list_conversations()
            m = re.fullmatch(r"/api/conversations/([A-Za-z0-9-]+)/messages", path)
            if m:
                return self.list_messages(m.group(1), query)
            if path == "/api/admin/reports":
                return self.admin_reports()
            if path.startswith("/photos/"):
                return self.serve_photo(unquote(path[len("/photos/"):]))
            return self.error_json(404, "भेटिएन")
        except BadRequest as e:
            return self.error_json(400, str(e))

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/listings":
                return self.create_listing()
            m = re.fullmatch(r"/api/listings/([A-Za-z0-9-]+)/report", path)
            if m:
                return self.report_listing(m.group(1))
            m = re.fullmatch(r"/api/listings/([A-Za-z0-9-]+)/conversations", path)
            if m:
                return self.start_conversation(m.group(1))
            m = re.fullmatch(r"/api/conversations/([A-Za-z0-9-]+)/messages", path)
            if m:
                return self.send_message(m.group(1))
            m = re.fullmatch(r"/api/conversations/([A-Za-z0-9-]+)/call", path)
            if m:
                return self.start_call(m.group(1))
            m = re.fullmatch(r"/api/conversations/([A-Za-z0-9-]+)/(block|report)", path)
            if m:
                return self.block_or_report_conversation(m.group(1), m.group(2))
            m = re.fullmatch(r"/api/admin/listings/([A-Za-z0-9-]+)/hide", path)
            if m:
                return self.admin_hide(m.group(1))
            return self.error_json(404, "भेटिएन")
        except BadRequest as e:
            return self.error_json(400, str(e))

    def do_DELETE(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/api/listings/([A-Za-z0-9-]+)", path)
        if not m:
            return self.error_json(404, "भेटिएन")
        listing_id = m.group(1)
        token = self.headers.get("X-Owner-Token", "")
        with _db_lock, db() as conn:
            row = conn.execute(
                "SELECT owner_token_hash, photo_path FROM listings WHERE id=?",
                (listing_id,)).fetchone()
            if not row:
                return self.error_json(404, "विज्ञापन भेटिएन")
            digest = hashlib.sha256(token.encode()).hexdigest()
            if not token or not hmac.compare_digest(digest, row["owner_token_hash"]):
                return self.error_json(403, "यो विज्ञापन हटाउने अनुमति छैन")
            conn.execute(
                "DELETE FROM messages WHERE conversation_id IN "
                "(SELECT id FROM conversations WHERE listing_id=?)", (listing_id,))
            conn.execute(
                "DELETE FROM chat_reports WHERE conversation_id IN "
                "(SELECT id FROM conversations WHERE listing_id=?)", (listing_id,))
            conn.execute("DELETE FROM conversations WHERE listing_id=?", (listing_id,))
            conn.execute("DELETE FROM listings WHERE id=?", (listing_id,))
            conn.execute("DELETE FROM reports WHERE listing_id=?", (listing_id,))
        if row["photo_path"]:
            (UPLOAD_DIR / row["photo_path"]).unlink(missing_ok=True)
        return self.send_json(200, {"ok": True, "deleted": listing_id})

    # -- endpoint implementations ------------------------------------------
    def list_listings(self, query):
        def one(name):
            values = query.get(name, [""])
            return values[0].strip()
        where, params = ["hidden=0"], []
        if one("category"):
            if one("category") not in CATEGORIES:
                raise BadRequest("वर्ग मिलेन")
            where.append("category=?"); params.append(one("category"))
        if one("district"):
            if one("district") not in DISTRICTS:
                raise BadRequest("जिल्ला मिलेन")
            where.append("district=?"); params.append(one("district"))
        if one("type"):
            if one("type") not in ("sell", "buy"):
                raise BadRequest("type sell वा buy हुनुपर्छ")
            where.append("type=?"); params.append(one("type"))
        if one("q"):
            where.append("(title LIKE ? OR description LIKE ?)")
            params += [f"%{one('q')[:80]}%"] * 2
        try:
            limit = min(max(int(one("limit") or 50), 1), 100)
            offset = max(int(one("offset") or 0), 0)
        except ValueError:
            raise BadRequest("limit/offset मिलेन")
        sql_where = " AND ".join(where)
        with db() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) c FROM listings WHERE {sql_where}", params).fetchone()["c"]
            rows = conn.execute(
                f"SELECT * FROM listings WHERE {sql_where} "
                "ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params + [limit, offset]).fetchall()
        self.send_json(200, {
            "listings": [row_to_listing(r) for r in rows],
            "total": total, "limit": limit, "offset": offset,
        })

    def create_listing(self):
        if rate_limited(self.client_ip(), "create", limit=10):
            return self.error_json(429, "धेरै विज्ञापन हाल्नुभयो, केही बेरपछि प्रयास गर्नुहोस्")
        data = validate_listing(self.read_json())
        listing_id = uuid.uuid4().hex
        owner_token = secrets.token_urlsafe(32)
        photo_path = None
        if data["photo"]:
            raw, ext = data["photo"]
            photo_path = f"{listing_id}.{ext}"
            (UPLOAD_DIR / photo_path).write_bytes(raw)
        now = int(time.time() * 1000)
        with _db_lock, db() as conn:
            conn.execute(
                "INSERT INTO listings (id,type,title,category,district,price,unit,"
                "description,seller_name,mobile,whatsapp,photo_path,owner_token_hash,"
                "hidden,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                (listing_id, data["type"], data["title"], data["category"],
                 data["district"], data["price"], data["unit"], data["description"],
                 data["seller_name"], data["mobile"], data["whatsapp"], photo_path,
                 hashlib.sha256(owner_token.encode()).hexdigest(), now))
            row = conn.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
        # ownerToken is returned ONCE; the app must store it to delete later.
        self.send_json(201, {"listing": row_to_listing(row), "ownerToken": owner_token})

    def report_listing(self, listing_id):
        if rate_limited(self.client_ip(), "report", limit=20):
            return self.error_json(429, "धेरै रिपोर्ट भयो, केही बेरपछि प्रयास गर्नुहोस्")
        data = self.read_json()
        reason = clean_text(data.get("reason", ""), "कारण", 0, 300, required=False) or "कारण दिइएन"
        with _db_lock, db() as conn:
            exists = conn.execute(
                "SELECT 1 FROM listings WHERE id=? AND hidden=0", (listing_id,)).fetchone()
            if not exists:
                return self.error_json(404, "विज्ञापन भेटिएन")
            conn.execute(
                "INSERT INTO reports (id, listing_id, reason, created_at) VALUES (?,?,?,?)",
                (uuid.uuid4().hex, listing_id, reason, int(time.time() * 1000)))
        self.send_json(201, {"ok": True})

    # -- chat --------------------------------------------------------------
    def owner_token_hashes(self):
        tokens = []
        single = self.headers.get("X-Owner-Token", "").strip()
        if single:
            tokens.append(single)
        tokens += [t.strip() for t in
                   self.headers.get("X-Owner-Tokens", "").split(",") if t.strip()]
        return {token_hash(t) for t in tokens[:200]}

    def caller_role(self, conv_row):
        """'buyer', 'seller', or None for a third party."""
        user_token = self.headers.get("X-User-Token", "").strip()
        if valid_user_token(user_token) and hmac.compare_digest(
                token_hash(user_token), conv_row["buyer_token_hash"]):
            return "buyer"
        if conv_row["owner_token_hash"] in self.owner_token_hashes():
            return "seller"
        return None

    def get_conversation(self, conn, conversation_id):
        return conn.execute(CONV_SELECT + "WHERE c.id=?",
                            (conversation_id,)).fetchone()

    def start_conversation(self, listing_id):
        if listing_id.startswith("sample-"):
            return self.error_json(
                400, "यो नमुना विज्ञापन हो, यसमा मेसेज गर्न मिल्दैन। "
                     "वास्तविक विज्ञापनमा मात्र मेसेज गर्न सकिन्छ।")
        if rate_limited(self.client_ip(), "chat_start", limit=20):
            return self.error_json(429, "धेरै कुराकानी सुरु गर्नुभयो, केही बेरपछि प्रयास गर्नुहोस्")
        user_token = self.headers.get("X-User-Token", "").strip()
        if not valid_user_token(user_token):
            return self.error_json(400, "मेसेज गर्न एपबाटै प्रयास गर्नुहोस्")
        data = self.read_json()
        buyer_name = clean_text(data.get("buyerName"), "नाम", 2, 60)
        now = int(time.time() * 1000)
        with _db_lock, db() as conn:
            listing = conn.execute(
                "SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
            if not listing or listing["hidden"]:
                return self.error_json(404, "विज्ञापन भेटिएन")
            if listing["owner_token_hash"] in self.owner_token_hashes():
                return self.error_json(
                    400, "यो तपाईंको आफ्नै विज्ञापन हो। आएका मेसेज "
                         "“मेरा कुराकानी” मा हेर्नुहोस्।")
            existing = conn.execute(
                CONV_SELECT + "WHERE c.listing_id=? AND c.buyer_token_hash=?",
                (listing_id, token_hash(user_token))).fetchone()
            if existing:
                if existing["buyer_name"] != buyer_name:
                    conn.execute("UPDATE conversations SET buyer_name=? WHERE id=?",
                                 (buyer_name, existing["id"]))
                    existing = self.get_conversation(conn, existing["id"])
                return self.send_json(200, {
                    "conversation": row_to_conversation(conn, existing, "buyer")})
            conversation_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO conversations (id,listing_id,buyer_token_hash,"
                "buyer_name,blocked,buyer_last_read_at,seller_last_read_at,"
                "created_at,updated_at) VALUES (?,?,?,?,0,0,0,?,?)",
                (conversation_id, listing_id, token_hash(user_token),
                 buyer_name, now, now))
            row = self.get_conversation(conn, conversation_id)
            self.send_json(201, {
                "conversation": row_to_conversation(conn, row, "buyer")})

    def list_conversations(self):
        user_token = self.headers.get("X-User-Token", "").strip()
        owner_hashes = self.owner_token_hashes()
        if not valid_user_token(user_token) and not owner_hashes:
            return self.error_json(400, "मेसेज हेर्न एपबाटै प्रयास गर्नुहोस्")
        found = {}
        with db() as conn:
            if valid_user_token(user_token):
                for row in conn.execute(
                        CONV_SELECT + "WHERE c.buyer_token_hash=? "
                        "ORDER BY c.updated_at DESC LIMIT 200",
                        (token_hash(user_token),)):
                    found[row["id"]] = row_to_conversation(conn, row, "buyer")
            if owner_hashes:
                marks = ",".join("?" * len(owner_hashes))
                for row in conn.execute(
                        CONV_SELECT + f"WHERE l.owner_token_hash IN ({marks}) "
                        "ORDER BY c.updated_at DESC LIMIT 200",
                        tuple(owner_hashes)):
                    found[row["id"]] = row_to_conversation(conn, row, "seller")
        conversations = sorted(found.values(),
                               key=lambda c: c["lastMessageAt"], reverse=True)
        self.send_json(200, {
            "conversations": conversations,
            "unreadTotal": sum(c["unreadCount"] for c in conversations),
        })

    def list_messages(self, conversation_id, query):
        def one(name):
            values = query.get(name, [""])
            return values[0].strip()
        try:
            since = max(int(one("since") or 0), 0)
            limit = min(max(int(one("limit") or 100), 1), 200)
        except ValueError:
            raise BadRequest("since/limit मिलेन")
        with _db_lock, db() as conn:
            conv = self.get_conversation(conn, conversation_id)
            if not conv:
                return self.error_json(404, "कुराकानी भेटिएन")
            role = self.caller_role(conv)
            if not role:
                return self.error_json(403, "यो कुराकानी हेर्ने अनुमति छैन")
            rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id=? AND id>? "
                "ORDER BY id ASC LIMIT ?",
                (conversation_id, since, limit)).fetchall()
            # Reading marks the other side's messages as read (up to what
            # was actually returned).
            if rows:
                column = ("buyer_last_read_at" if role == "buyer"
                          else "seller_last_read_at")
                conn.execute(
                    f"UPDATE conversations SET {column}=MAX({column},?) WHERE id=?",
                    (rows[-1]["created_at"], conversation_id))
            conv = self.get_conversation(conn, conversation_id)
            self.send_json(200, {
                "conversation": row_to_conversation(conn, conv, role),
                "messages": [{
                    "id": r["id"], "senderRole": r["sender_role"],
                    "body": r["body"], "createdAt": r["created_at"],
                } for r in rows],
            })

    def send_message(self, conversation_id):
        data = self.read_json()
        with _db_lock, db() as conn:
            conv = self.get_conversation(conn, conversation_id)
            if not conv:
                return self.error_json(404, "कुराकानी भेटिएन")
            role = self.caller_role(conv)
            if not role:
                return self.error_json(403, "यो कुराकानीमा मेसेज पठाउने अनुमति छैन")
            if conv["blocked"]:
                return self.error_json(403, "यो कुराकानी बन्द गरिएको छ")
            body = clean_text(data.get("body"), "मेसेज", 1, MAX_MESSAGE_CHARS)
            if rate_limited(self.client_ip(), "chat_message", limit=60):
                return self.error_json(
                    429, "धेरै मेसेज पठाउनुभयो, केही बेरपछि प्रयास गर्नुहोस्")
            now = int(time.time() * 1000)
            cur = conn.execute(
                "INSERT INTO messages (conversation_id,sender_role,body,created_at) "
                "VALUES (?,?,?,?)", (conversation_id, role, body, now))
            conn.execute("UPDATE conversations SET updated_at=? WHERE id=?",
                         (now, conversation_id))
            self.send_json(201, {"message": {
                "id": cur.lastrowid, "senderRole": role,
                "body": body, "createdAt": now}})

    def start_call(self, conversation_id):
        """Voice/video call invite between the two chat participants.

        The call itself runs on Jitsi Meet (meet.jit.si) in an
        unguessable random room; this server only checks that the caller
        is one of the two participants and drops an invite message into
        the chat so the other side can join. No audio/video passes
        through or is stored on this server.
        """
        data = self.read_json()
        call_type = data.get("type")
        if call_type not in ("voice", "video"):
            raise BadRequest("कलको प्रकार मिलेन")
        with _db_lock, db() as conn:
            conv = self.get_conversation(conn, conversation_id)
            if not conv:
                return self.error_json(404, "कुराकानी भेटिएन")
            role = self.caller_role(conv)
            if not role:
                return self.error_json(403, "यो कुराकानीमा कल गर्ने अनुमति छैन")
            if conv["blocked"]:
                return self.error_json(403, "यो कुराकानी बन्द गरिएको छ")
            if rate_limited(self.client_ip(), "chat_call", limit=20):
                return self.error_json(
                    429, "धेरै कल सुरु गर्नुभयो, केही बेरपछि प्रयास गर्नुहोस्")
            room = "kisanhaat-" + uuid.uuid4().hex
            label = "भ्वाइस कल" if call_type == "voice" else "भिडियो कल"
            body = (f"📞 {label} सुरु भयो। जोडिन तलको बटन थिच्नुहोस्। "
                    f"[call:{call_type}:{room}]")
            now = int(time.time() * 1000)
            cur = conn.execute(
                "INSERT INTO messages (conversation_id,sender_role,body,created_at) "
                "VALUES (?,?,?,?)", (conversation_id, role, body, now))
            conn.execute("UPDATE conversations SET updated_at=? WHERE id=?",
                         (now, conversation_id))
            self.send_json(201, {
                "room": room, "type": call_type,
                "message": {"id": cur.lastrowid, "senderRole": role,
                            "body": body, "createdAt": now}})

    def block_or_report_conversation(self, conversation_id, action):
        data = self.read_json()
        with _db_lock, db() as conn:
            conv = self.get_conversation(conn, conversation_id)
            if not conv:
                return self.error_json(404, "कुराकानी भेटिएन")
            role = self.caller_role(conv)
            if not role:
                return self.error_json(403, "अनुमति छैन")
            if action == "block":
                conn.execute(
                    "UPDATE conversations SET blocked=1 WHERE id=?",
                    (conversation_id,))
            else:
                reason = clean_text(data.get("reason", ""), "कारण", 0, 300,
                                    required=False) or "कारण दिइएन"
                conn.execute(
                    "INSERT INTO chat_reports "
                    "(id,conversation_id,reporter_role,reason,created_at) "
                    "VALUES (?,?,?,?,?)",
                    (uuid.uuid4().hex, conversation_id, role, reason,
                     int(time.time() * 1000)))
            self.send_json(200, {"ok": True})

    def admin_hide(self, listing_id):
        if not self.is_admin():
            return self.error_json(403, "अनुमति छैन")
        with _db_lock, db() as conn:
            cur = conn.execute("UPDATE listings SET hidden=1 WHERE id=?", (listing_id,))
            if cur.rowcount == 0:
                return self.error_json(404, "विज्ञापन भेटिएन")
        self.send_json(200, {"ok": True, "hidden": listing_id})

    def admin_reports(self):
        if not self.is_admin():
            return self.error_json(403, "अनुमति छैन")
        with db() as conn:
            rows = conn.execute(
                "SELECT r.id, r.listing_id, r.reason, r.created_at, l.title, l.hidden "
                "FROM reports r LEFT JOIN listings l ON l.id=r.listing_id "
                "ORDER BY r.created_at DESC LIMIT 200").fetchall()
            chat_rows = conn.execute(
                "SELECT cr.id, cr.conversation_id, cr.reporter_role, cr.reason, "
                "cr.created_at, c.listing_id, c.blocked "
                "FROM chat_reports cr "
                "LEFT JOIN conversations c ON c.id=cr.conversation_id "
                "ORDER BY cr.created_at DESC LIMIT 200").fetchall()
        self.send_json(200, {"reports": [dict(r) for r in rows],
                             "chatReports": [dict(r) for r in chat_rows]})

    def serve_photo(self, name):
        # Only our own generated filenames; no path traversal.
        if not re.fullmatch(r"[A-Za-z0-9-]+\.(jpg|png|webp)", name):
            return self.error_json(404, "भेटिएन")
        file_path = UPLOAD_DIR / name
        if not file_path.is_file():
            return self.error_json(404, "भेटिएन")
        types = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
        self.send_bytes(200, file_path.read_bytes(), types[name.rsplit(".", 1)[1]])


def main():
    init_db()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    print(f"किसान हाट बजार server on http://{host}:{port}  db={DB_PATH}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
