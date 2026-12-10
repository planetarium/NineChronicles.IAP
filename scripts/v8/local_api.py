#!/usr/bin/env python3
"""로컬 IAP API(시험 전용) — 지급 큐(send_to_worker)를 기록용 대역으로 바꿔 띄운다. **grant_items tx 는 만들지 않는다.**

필수 env: API_PG_DSN(이름에 'test' 가 든 로컬 DB), API_V8_WEBHOOK_SECRET, API_V8_GAME_TOKEN_SIGNER, API_V8_VERSES,
          API_V8_API_BASE(가짜 V8 서버). 나머지 필수 설정은 더미로 채운다.
지급 요청은 GRANT_LOG(기본 /tmp/v8_grants.jsonl)에 한 줄씩 남는다 — e2e 가 이것으로 "지급 요청까지" 확인한다.
헤드리스도 없으므로 아바타 소유 확인(purchase.verify_avatar_owner_of)은 늘 "본인 소유"로 답한다.
사용: PYTHONPATH=apps/api:apps/shared apps/api/.venv/bin/python scripts/v8/local_api.py --port 8010
"""
import argparse
import json
import os
import sys
import time

DUMMY = ["BACKOFFICE_JWT_SECRET", "SEASON_PASS_HOST", "SEASON_PASS_JWT_SECRET", "GOOGLE_CREDENTIAL", "APPLE_CREDENTIAL",
         "APPLE_BUNDLE_ID", "APPLE_KEY_ID", "APPLE_ISSUER_ID", "APPLE_VALIDATION_URL", "STRIPE_SECRET_KEY",
         "STRIPE_TEST_SECRET_KEY", "CLOUDFLARE_API_KEY", "CLOUDFLARE_ASSETS_K_ZONE_ID", "CLOUDFLARE_ASSETS_ZONE_ID",
         "CLOUDFLARE_EMAIL", "R2_ACCESS_KEY_ID", "R2_ACCOUNT_ID", "R2_BUCKET", "R2_SECRET_ACCESS_KEY", "S3_BUCKET",
         "CLOUDFRONT_DISTRIBUTION_1", "CLOUDFRONT_DISTRIBUTION_2", "REDEEM_API_BASE_URL"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8010)
    a = ap.parse_args()
    dsn = os.environ.get("API_PG_DSN", "")
    if "test" not in dsn.rsplit("/", 1)[-1] or not any(h in dsn for h in ("localhost", "127.0.0.1")):
        sys.exit("API_PG_DSN 은 이름에 'test' 가 든 로컬 DB 여야 한다(운영·인터널 DB 금지)")
    for k in DUMMY:
        os.environ.setdefault(f"API_{k}", "local-test")
    os.environ.setdefault("API_STAGE", "internal")
    os.environ.setdefault("API_V8_PAYMENT_ENABLED", "true")
    os.environ.setdefault("API_V8_ALLOWED_STAGES", '["PROD","PREVIEW"]')
    # 웹 개발 서버(localhost:8080)에서 주문·상태 조회를 부를 수 있게(로컬 시험 전용)
    os.environ.setdefault("API_V8_CORS_ORIGINS", '["http://localhost:8080"]')

    import uvicorn

    import main as iap_main
    from app.api import purchase

    log_path = os.environ.get("GRANT_LOG", "/tmp/v8_grants.jsonl")

    def fake_send_to_worker(task_name, body):
        rec = {"at": time.time(), "task": task_name, "body": body}
        with open(log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        print(f"[local-api] 지급 요청(대역) {task_name} {body}", flush=True)
        return "fake-task-id"

    purchase.send_to_worker = fake_send_to_worker

    # 노드 대역 — 로컬엔 헤드리스가 없다. 아바타 소유 확인(무료·마일리지 지급 전, /api/v8/intent 결제 전)은 유도 관계만 보고
    #   통과시킨다(intent 는 유도 관계를 따로 강제한다). 실제 소유 확인은 인터널에서 본다.
    def fake_verify_avatar_owner_of(planet_id, agent_addr, avatar_addr):
        print(f"[local-api] 아바타 소유 확인(대역) {agent_addr} {avatar_addr}", flush=True)
        return None

    purchase.verify_avatar_owner_of = fake_verify_avatar_owner_of
    uvicorn.run(iap_main.app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
