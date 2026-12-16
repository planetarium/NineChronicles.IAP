#!/usr/bin/env python3
"""가짜 V8 판매 API(로컬 시험 전용, 표준 라이브러리만). 127.0.0.1 에만 붙는다.

g2-sync 와 같은 모양:
  GET  /v1/vx-shop-items/sales?verseId&page&limit     → {"sales": [...]}  (최신 순)
  POST /v1/vx-shop-items/sales/{saleId}/refund         → 200 {refunded: true}  (상태 refunded, refundedAt 기록)
시험 조작:
  POST /__fake/purchase {verseId, account, productId, unitPrice, stage?, ageSeconds?, clientReference?}
                                     → 판매 하나 추가("V8 결제 창에서 결제했다"), **알림은 안 보낸다**(알림 미도착 흉내).
                                       ageSeconds 를 주면 그만큼 지난 판매로(재처리 유예 시험)
  POST /__fake/pay      {같은 값, clientReference?}  → 판매 추가 + g2-sync 처럼 서명한 결제 알림(purchaseId·clientReference 포함)을
                                     IAP 로(--webhook, 비밀은 env V8_WEBHOOK_SECRET)
                                     — 웹 개발 화면의 "가짜 결제 알림 보내기" 단추가 부른다(CORS: --cors 출처만)
  GET  /__fake/state                                                      → {sales, refunds}

사용: python scripts/v8/fake_v8_server.py --port 8787
IAP 는 API_V8_API_BASE=http://127.0.0.1:8787 로 이 서버를 본다.
"""
import argparse
import json
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

LOCK = threading.Lock()
# 판매 id 는 실행마다 겹치지 않게(실제 V8 id 는 전역 유일 — 겹치면 IAP 가 "이미 쓴 판매"로 건너뛴다)
import time as _t
STATE = {"sales": [], "refunds": [], "next": int(_t.time() * 1000) % 10**12}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _ago(seconds: int):
    from datetime import timedelta

    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _send_webhook(url: str, verse: str, account: str, product: str, stage: str, retries: int = 4,
                  purchase_id: int | None = None, client_reference: str | None = None) -> list:
    """g2-sync externalTrigger 와 같은 본문·서명. 2xx 아니면 짧게 재시도(운영 30초×2ⁿ)."""
    import hashlib
    import hmac
    import os
    import time
    import urllib.error
    import urllib.request
    import uuid

    secret = os.environ.get("V8_WEBHOOK_SECRET", "")
    eid = str(uuid.uuid4())
    raw = json.dumps({"eventId": eid, "eventType": "vx_shop.purchase", "verseId": verse, "account": account,
                      "productId": product, "quantity": 1, "stage": stage, "timestamp": int(time.time()),
                      "purchaseId": purchase_id, "clientReference": client_reference}).encode()
    tries = []
    for n in range(retries + 1):
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
        req = urllib.request.Request(url, data=raw, method="POST", headers={
            "Content-Type": "application/json", "X-V8-Event-Id": eid, "X-V8-Timestamp": ts, "X-V8-Signature": sig})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                tries.append({"status": r.status, "body": r.read().decode()})
                break
        except urllib.error.HTTPError as e:
            tries.append({"status": e.code, "body": e.read().decode()})
        except urllib.error.URLError as e:
            tries.append({"status": 0, "body": str(e)})
        time.sleep(0.5 * (2 ** n))
    return tries


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        origin = self.headers.get("Origin")
        if origin and origin in self.server.cors:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "content-type")
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def log_message(self, fmt, *args):  # 조용히(필요하면 --verbose)
        if self.server.verbose:
            super().log_message(fmt, *args)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/v1/vx-shop-items/sales":
            q = parse_qs(u.query)
            verse = (q.get("verseId") or [""])[0].lower()
            page, limit = int((q.get("page") or ["1"])[0]), int((q.get("limit") or ["50"])[0])
            with LOCK:
                rows = [s for s in reversed(STATE["sales"]) if s["_verse"] == verse]
            chunk = rows[(page - 1) * limit: page * limit]
            return self._json(200, {"sales": [{k: v for k, v in s.items() if not k.startswith("_")} for s in chunk]})
        if u.path == "/__fake/state":
            with LOCK:
                return self._json(200, {"sales": STATE["sales"], "refunds": STATE["refunds"]})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        m = re.fullmatch(r"/v1/vx-shop-items/sales/([^/]+)/refund", u.path)
        if m:
            sid = m.group(1)
            with LOCK:
                sale = next((s for s in STATE["sales"] if str(s["id"]) == sid), None)
                if not sale:
                    return self._json(404, {"error": "sale not found"})
                sale["status"] = "refunded"
                sale["refundedAt"] = _now()
                STATE["refunds"].append(sid)
            return self._json(200, {"refunded": True, "saleId": sid})
        if u.path in ("/__fake/purchase", "/__fake/pay"):
            b = self._body()
            with LOCK:
                sid = STATE["next"]
                STATE["next"] += 1
                sale = {
                    "id": sid, "userUid": "fake-user", "shopItemId": 1, "quantity": 1,
                    "unitPrice": int(b["unitPrice"]), "totalPrice": int(b["unitPrice"]), "status": "completed",
                    "createdAt": _ago(int(b.get("ageSeconds") or 0)), "refundedAt": None, "disputeStatus": None, "disputeResolvedAt": None,
                    "stage": b.get("stage", "PROD"),
                    "item": {"id": 1, "productId": b["productId"], "name": b["productId"]},
                    "buyer": {"uid": "fake-user", "walletAddress": b["account"]},
                    "_verse": b["verseId"].lower(),
                }
                if b.get("clientReference") and u.path == "/__fake/purchase":
                    # 실제 V8 판매 조회처럼 최상위가 아니라 외부 전달 기록(알림 본문) 안에 담는다
                    sale["externalDelivery"] = {"status": "failed", "attemptCount": 5,
                                                "requestPayload": {"purchaseId": sid, "clientReference": b["clientReference"]}}
                STATE["sales"].append(sale)
            if u.path == "/__fake/pay":
                if not self.server.webhook:
                    return self._json(400, {"error": "--webhook not set"})
                tries = _send_webhook(self.server.webhook, b["verseId"], b["account"], b["productId"], b.get("stage", "PROD"),
                                      purchase_id=sid, client_reference=b.get("clientReference") or None)
                return self._json(200, {"saleId": str(sid), "webhook": tries})
            return self._json(200, {"saleId": str(sid)})
        self._json(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--webhook", default="", help="결제 알림을 보낼 IAP 주소(예 http://127.0.0.1:8010/api/v8/webhook)")
    ap.add_argument("--cors", default="http://localhost:8080", help="쉼표로 여러 출처")
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.verbose = a.verbose
    srv.webhook = a.webhook
    srv.cors = {x.strip() for x in a.cors.split(",") if x.strip()}
    print(f"[fake-v8] listening on 127.0.0.1:{a.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
