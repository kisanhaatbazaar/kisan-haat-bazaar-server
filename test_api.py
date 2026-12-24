#!/usr/bin/env python3
"""End-to-end test: starts server.py on a temp DB and exercises the API.
Run: python3 test_api.py   (exit code 0 = all passed)"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PORT = 18099
BASE = f"http://127.0.0.1:{PORT}"
ADMIN = "test-admin-token"
results = []


def check(name, condition, detail=""):
    results.append(condition)
    print(f"{'PASS' if condition else 'FAIL'}  {name}  {detail}")


def call(method, path, body=None, headers=None):
    req = urllib.request.Request(BASE + path, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, data=data, timeout=5) as r:
            return r.status, r.read().decode('utf-8','replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8','replace')


def main():
    tmp = tempfile.mkdtemp()
    env = {**os.environ, "PORT": str(PORT), "HOST": "127.0.0.1",
           "DB_PATH": f"{tmp}/test.db", "UPLOAD_DIR": f"{tmp}/uploads",
           "ADMIN_TOKEN": ADMIN}
    proc = subprocess.Popen([sys.executable, str(Path(__file__).parent / "server.py")],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                code, _ = call("GET", "/health")
                if code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        code, body = call("GET", "/health")
        check("health", code == 200 and json.loads(body)["ok"])

        code, body = call("GET", "/privacy")
        check("privacy page (Nepali, mentions chat storage)",
              code == 200 and "गोपनीयता नीति" in body and "मेसेज" in body)
        check("privacy mentions call/Jitsi + mic/camera",
              "Jitsi" in body and "माइक्रोफोन" in body)

        code, body = call("GET", "/")
        check("website root serves Nepali HTML",
              code == 200 and "<title>किसान हाट बजार" in body
              and 'name="description"' in body
              and 'rel="canonical"' in body
              and "https://kisan-haat-bazaar.onrender.com/" in body
              and "आफ्नो विज्ञापन हाल्नुहोस्" in body)
        check("website has all 77 districts + chat/call UI",
              "कञ्चनपुर" in body and "ताप्लेजुङ" in body
              and "भ्वाइस कल" in body and "भिडियो कल" in body)
        code, body = call("GET", "/robots.txt")
        check("robots.txt ok",
              code == 200 and "User-agent: *" in body
              and "sitemap.xml" in body)
        code, body = call("GET", "/sitemap.xml")
        check("sitemap.xml ok",
              code == 200 and "<urlset" in body
              and "https://kisan-haat-bazaar.onrender.com/" in body
              and "/privacy" in body)

        # 1x1 PNG
        png = base64.b64encode(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="
        )).decode()
        listing = {"type": "sell", "title": "ताजा गोलभेँडा", "category": "तरकारी",
                   "district": "चितवन", "price": 70, "unit": "के.जी.",
                   "description": "बारीको ताजा", "sellerName": "परीक्षण किसान",
                   "mobile": "९८४१२३४५६७", "whatsapp": "", "photoBase64": png}
        code, body = call("POST", "/api/listings", listing)
        data = json.loads(body)
        check("create listing (Devanagari phone + photo)", code == 201, f"code={code}")
        lid = data["listing"]["id"]
        token = data["ownerToken"]
        check("phone normalized", data["listing"]["mobile"] == "9841234567")
        check("photoUrl present", bool(data["listing"]["photoUrl"]))

        code, body = call("GET", data["listing"]["photoUrl"])
        check("photo served", code == 200)

        code, body = call("GET", "/api/listings?district=" +
                          urllib.request.quote("चितवन") + "&category=" +
                          urllib.request.quote("तरकारी") + "&type=sell&q=" +
                          urllib.request.quote("गोलभेँडा"))
        check("list + filters + search",
              code == 200 and json.loads(body)["total"] == 1)
        code, body = call("GET", "/api/listings?district=" + urllib.request.quote("कास्की"))
        check("filter excludes other district", json.loads(body)["total"] == 0)
        code, body = call("GET", "/api/listings?limit=1&offset=0")
        check("pagination fields", json.loads(body)["limit"] == 1)

        bad = dict(listing, district="नभएको जिल्ला")
        code, _ = call("POST", "/api/listings", bad)
        check("reject bad district", code == 400)
        bad = dict(listing, mobile="12345")
        code, _ = call("POST", "/api/listings", bad)
        check("reject bad phone", code == 400)
        bad = dict(listing, category="हवाईजहाज")
        code, _ = call("POST", "/api/listings", bad)
        check("reject bad category", code == 400)
        bad = dict(listing, price=-5)
        code, _ = call("POST", "/api/listings", bad)
        check("reject bad price", code == 400)
        bad = dict(listing, photoBase64=base64.b64encode(b"not an image").decode())
        code, _ = call("POST", "/api/listings", bad)
        check("reject non-image photo", code == 400)

        code, _ = call("POST", f"/api/listings/{lid}/report", {"reason": "शङ्कास्पद"})
        check("report listing", code == 201)
        code, _ = call("GET", "/api/admin/reports")
        check("admin reports blocked without token", code == 403)
        code, body = call("GET", "/api/admin/reports", headers={"X-Admin-Token": ADMIN})
        check("admin sees report", code == 200 and len(json.loads(body)["reports"]) == 1)

        # --- chat: buyer <-> seller about the listing ---
        buyer = {"X-User-Token": "buyer-device-token-1234567890"}
        stranger = {"X-User-Token": "stranger-device-token-1234567"}
        seller = {"X-Owner-Tokens": token}
        code, body = call("POST", f"/api/listings/{lid}/conversations",
                          {"buyerName": "किन्ने साथी"}, headers=buyer)
        conv = json.loads(body)["conversation"]
        cid = conv["id"]
        check("start conversation", code == 201 and conv["role"] == "buyer"
              and conv["sellerName"] == "परीक्षण किसान", f"code={code}")
        code, body = call("POST", f"/api/listings/{lid}/conversations",
                          {"buyerName": "किन्ने साथी"}, headers=buyer)
        check("start again returns same conversation",
              code == 200 and json.loads(body)["conversation"]["id"] == cid)
        code, body = call("POST", "/api/listings/sample-3/conversations",
                          {"buyerName": "किन्ने साथी"}, headers=buyer)
        check("sample listing chat rejected clearly",
              code == 400 and "नमुना" in body)
        code, _ = call("POST", f"/api/listings/{lid}/conversations",
                       {"buyerName": "आफैँ"}, headers={**buyer, **seller})
        check("chat on own listing rejected", code == 400)
        code, _ = call("POST", f"/api/listings/{lid}/conversations",
                       {"buyerName": "क"}, headers=stranger)
        check("too-short buyer name rejected", code == 400)

        code, body = call("POST", f"/api/conversations/{cid}/messages",
                          {"body": "नमस्ते, गोलभेँडा अझै छ?"}, headers=buyer)
        msg1 = json.loads(body)["message"]
        check("buyer sends message",
              code == 201 and msg1["senderRole"] == "buyer")
        code, body = call("GET", "/api/conversations", headers=seller)
        data = json.loads(body)
        check("seller sees conversation + unread",
              code == 200 and len(data["conversations"]) == 1
              and data["conversations"][0]["role"] == "seller"
              and data["conversations"][0]["buyerName"] == "किन्ने साथी"
              and data["unreadTotal"] == 1)
        code, body = call("GET", f"/api/conversations/{cid}/messages",
                          headers=seller)
        check("seller reads buyer message",
              code == 200 and len(json.loads(body)["messages"]) == 1)
        code, body = call("GET", "/api/conversations", headers=seller)
        check("unread cleared after reading",
              json.loads(body)["unreadTotal"] == 0)
        code, body = call("POST", f"/api/conversations/{cid}/messages",
                          {"body": "छ, भोलि बिहान लिन आउनुहोस्।"}, headers=seller)
        check("seller replies",
              code == 201 and json.loads(body)["message"]["senderRole"] == "seller")
        code, body = call("GET", "/api/conversations", headers=buyer)
        check("buyer unread count", json.loads(body)["unreadTotal"] == 1)
        code, body = call(
            "GET", f"/api/conversations/{cid}/messages?since={msg1['id']}",
            headers=buyer)
        msgs = json.loads(body)["messages"]
        check("buyer polls since last message",
              code == 200 and len(msgs) == 1 and msgs[0]["senderRole"] == "seller")

        code, _ = call("GET", f"/api/conversations/{cid}/messages",
                       headers=stranger)
        check("third party cannot read chat", code == 403)
        code, _ = call("POST", f"/api/conversations/{cid}/messages",
                       {"body": "म तेस्रो मान्छे"}, headers=stranger)
        check("third party cannot post to chat", code == 403)
        code, body = call("GET", "/api/conversations", headers=stranger)
        check("third party conversation list empty",
              code == 200 and json.loads(body)["conversations"] == [])
        code, _ = call("POST", f"/api/conversations/{cid}/messages",
                       {"body": "क" * 1001}, headers=buyer)
        check("over-long message rejected", code == 400)
        code, _ = call("POST", f"/api/conversations/{cid}/messages",
                       {"body": "   "}, headers=buyer)
        check("empty message rejected", code == 400)

        code, _ = call("POST", f"/api/conversations/{cid}/report",
                       {"reason": "अनुचित भाषा"}, headers=seller)
        check("report conversation", code == 200)
        code, body = call("GET", "/api/admin/reports",
                          headers={"X-Admin-Token": ADMIN})
        check("admin sees chat report",
              len(json.loads(body)["chatReports"]) == 1)

        # Voice/video call invites (Jitsi room via chat message).
        code, body = call("POST", f"/api/conversations/{cid}/call",
                          {"type": "video"}, headers=buyer)
        call_data = json.loads(body)
        check("buyer starts video call",
              code == 201 and call_data["type"] == "video"
              and call_data["room"].startswith("kisanhaat-")
              and len(call_data["room"]) >= 40
              and f"[call:video:{call_data['room']}]"
                  in call_data["message"]["body"])
        code, body = call("GET", f"/api/conversations/{cid}/messages",
                          headers=seller)
        check("seller sees call invite message",
              any("[call:video:" in m["body"]
                  for m in json.loads(body)["messages"]))
        code, body = call("POST", f"/api/conversations/{cid}/call",
                          {"type": "voice"}, headers=seller)
        check("seller starts voice call",
              code == 201 and json.loads(body)["type"] == "voice")
        code, _ = call("POST", f"/api/conversations/{cid}/call",
                       {"type": "video"}, headers=stranger)
        check("third party cannot start call", code == 403)
        code, _ = call("POST", f"/api/conversations/{cid}/call",
                       {"type": "hologram"}, headers=buyer)
        check("bad call type rejected", code == 400)
        code, _ = call("POST", "/api/conversations/nope123/call",
                       {"type": "voice"}, headers=buyer)
        check("call on missing conversation 404", code == 404)

        # Rate limit: 60 messages/hour/IP, then 429.
        codes = [call("POST", f"/api/conversations/{cid}/messages",
                      {"body": f"मेसेज {i}"}, headers=buyer)[0]
                 for i in range(70)]
        check("message rate limit kicks in", 429 in codes)
        code, _ = call("POST", f"/api/conversations/{cid}/block", {},
                       headers=seller)
        check("block conversation", code == 200)
        code, _ = call("POST", f"/api/conversations/{cid}/messages",
                       {"body": "अझै छ?"}, headers=buyer)
        check("send after block rejected", code == 403)
        code, _ = call("POST", f"/api/conversations/{cid}/call",
                       {"type": "voice"}, headers=buyer)
        check("call after block rejected", code == 403)

        code, _ = call("DELETE", f"/api/listings/{lid}",
                       headers={"X-Owner-Token": "wrong-token"})
        check("delete blocked with wrong owner token", code == 403)
        code, _ = call("POST", f"/api/admin/listings/{lid}/hide",
                       {}, headers={"X-Admin-Token": ADMIN})
        check("admin hide", code == 200)
        code, body = call("GET", "/api/listings")
        check("hidden listing not listed", json.loads(body)["total"] == 0)
        code, _ = call("DELETE", f"/api/listings/{lid}",
                       headers={"X-Owner-Token": token})
        check("delete with owner token", code == 200)
        code, _ = call("DELETE", f"/api/listings/{lid}",
                       headers={"X-Owner-Token": token})
        check("second delete 404", code == 404)
    finally:
        proc.terminate()
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
