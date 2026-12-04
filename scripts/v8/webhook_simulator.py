#!/usr/bin/env python3
"""g2-sync 외부 전달(EXTERNAL_ONLY) 흉내 — 결제(가짜 V8 판매 추가) 뒤 서명한 알림을 IAP 로 보내고 재시도한다.

g2-sync `externalTrigger.service.ts` 와 같은 것:
  본문 {eventId, eventType:"vx_shop.purchase", verseId, account(체크섬), productId, quantity, stage, timestamp,
        purchaseId, clientReference} — 뒤 두 개는 g2-sync 참조값 PR 부터(--legacy 면 빼고 보낸다)
  머리글 X-V8-Event-Id, X-V8-Timestamp, X-V8-Signature = hex(HMAC-SHA256(secret, f"{ts}.{rawBody}"))
  2xx 가 아니면 재시도(운영 30초×2ⁿ, maxRetry 기본 5 → 약 7.5분 — 여기선 --base 초로 줄임), maxRetry 넘으면 EXHAUSTED.
  재시도마다 같은 eventId, 서명은 새 시각으로.

비밀은 환경 변수(기본 V8_WEBHOOK_SECRET)에서만 읽고 출력하지 않는다.

사용 예(로컬 e2e, scripts/v8/e2e_local.sh 가 부른다):
  V8_WEBHOOK_SECRET=… python scripts/v8/webhook_simulator.py --endpoint http://127.0.0.1:8010/api/v8/webhook \
      --verse test-9c-verse --account 0xABC… --product g_pkg_v8test01 --price 299 --fake-v8 http://127.0.0.1:8787
옵션 --no-purchase: 판매를 만들지 않고 알림만(주문 없는 결제·판매 미노출 재시도 시험), --event-id 로 같은 이벤트 재전송.
"""
import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid


def post(url, body: bytes, headers: dict):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except urllib.error.URLError as e:
        return 0, str(e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", required=True)
    ap.add_argument("--secret-env", default="V8_WEBHOOK_SECRET")
    ap.add_argument("--verse", required=True)
    ap.add_argument("--account", required=True, help="V8 계정(게임 토큰 account)")
    ap.add_argument("--product", required=True, help="V8 productId = IAP google_sku")
    ap.add_argument("--price", type=int, default=0, help="가짜 판매 단가(VX)")
    ap.add_argument("--stage", default="PROD")
    ap.add_argument("--quantity", type=int, default=1)
    ap.add_argument("--fake-v8", default="", help="가짜 V8 서버 주소 — 주면 먼저 판매를 만든다(결제)")
    ap.add_argument("--no-purchase", action="store_true")
    ap.add_argument("--event-id", default="")
    ap.add_argument("--client-reference", default="", help="게임이 결제 창에 넘긴 참조값(우리 주문 id). 없으면 null")
    ap.add_argument("--purchase-id", default="", help="V8 판매 id. 없으면 --fake-v8 결제로 만든 판매 id")
    ap.add_argument("--legacy", action="store_true", help="참조값 PR 이전 본문(purchaseId·clientReference 키 없음)")
    ap.add_argument("--max-retry", type=int, default=5)
    ap.add_argument("--base", type=float, default=1.0, help="재시도 첫 간격(초). 운영은 30")
    a = ap.parse_args()

    secret = os.environ.get(a.secret_env, "")
    if not secret:
        sys.exit(f"{a.secret_env} 가 비어 있다")

    sale_id = a.purchase_id
    if a.fake_v8 and not a.no_purchase:
        b = json.dumps({"verseId": a.verse, "account": a.account, "productId": a.product,
                        "unitPrice": a.price, "stage": a.stage}).encode()
        code, text = post(a.fake_v8.rstrip("/") + "/__fake/purchase", b, {"Content-Type": "application/json"})
        print(f"[sim] 결제(가짜 V8 판매) → {code} {text}", flush=True)
        if not sale_id and 200 <= code < 300:
            sale_id = str(json.loads(text).get("saleId") or "")

    event_id = a.event_id or str(uuid.uuid4())
    payload = {"eventId": event_id, "eventType": "vx_shop.purchase", "verseId": a.verse, "account": a.account,
               "productId": a.product, "quantity": a.quantity, "stage": a.stage, "timestamp": int(time.time())}
    if not a.legacy:
        payload["purchaseId"] = int(sale_id) if sale_id.isdigit() else None
        payload["clientReference"] = a.client_reference or None
    raw = json.dumps(payload).encode()
    for attempt in range(a.max_retry + 1):
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
        code, text = post(a.endpoint, raw, {"Content-Type": "application/json", "X-V8-Event-Id": event_id,
                                             "X-V8-Timestamp": ts, "X-V8-Signature": sig})
        print(f"[sim] 알림 시도 {attempt + 1} eventId={event_id} → {code} {text}", flush=True)
        if 200 <= code < 300:
            print("[sim] SUCCESS", flush=True)
            return 0
        if attempt < a.max_retry:
            time.sleep(min(a.base * (2 ** attempt), 3600))
    print("[sim] EXHAUSTED", flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())
