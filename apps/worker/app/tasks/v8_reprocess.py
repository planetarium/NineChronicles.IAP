"""V8 VX 결제 재처리 정기 실행 — 10분마다 IAP API `POST /api/admin/v8/reprocess?dry_run=false&scheduled=true` 를 부른다.

사람이 돌리던 재처리(apps/api/app/api/v8.py `v8_reprocess`)를 그대로 부른다 — 지급·환불 로직을 복제하지 않는다
(reconcile_purchase_signal 과 같은 방식). 하는 일: 처리 안 된 이벤트 재처리, 환불 실패 재시도, 보류 결제 환불,
NEEDS_REVIEW 정리, **결제 알림이 끝내 안 온 판매**(g2-sync 재시도 ≈7.5분 소진) — 주문이 남아 있으면 지급, 없으면 환불.

- V8 이 설정되지 않은 배포(웹훅 비밀·verse 없음)에선 API 가 아무것도 하지 않고 `skipped=not_configured` 를 돌려준다
  (판단은 API 설정 한 곳에서). 결제 스위치 `API_V8_PAYMENT_ENABLED` 와는 무관하다 — 스위치는 새 주문만 막고, 차단 중에도
  환불 재시도·알림 미도착 처리·보류 환불은 계속 돌아야 한다. 끝까지 돌면 API 가 마지막 성공 시각을 남긴다(health `reprocess`,
  30분 넘게 없으면 경보).
- 같은 시각 중복 실행 방지: 두 겹 — 워커는 호출 동안 전용 DB 커넥션에 `pg_try_advisory_lock`(beat·워커가 여럿이어도 한 번만
  부른다), API 는 정기 실행을 자기 전용 커넥션 잠금 안에서 돌린다(이전 실행이 돌고 있으면 `skipped=already_running`).
  커넥션이 끊기면(파드 사망) Postgres 가 잠금을 풀어 준다. 재처리 자체도 판매·이벤트 단위로 멱등이다.
- 공용 큐(background_job_queue, 동시 1)를 오래 붙잡지 않게 API 응답은 짧게(`WORKER_V8_REPROCESS_TIMEOUT_SECONDS`, 기본 60초)
  기다린다. 넘으면 "아직 도는 중"으로 끝내고 결과는 API 로그 `[V8_REPROCESS]` 에서 본다.
- 인증: 백오피스 JWT(`WORKER_BACKOFFICE_JWT_SECRET` = API 의 `API_BACKOFFICE_JWT_SECRET` 과 같은 값). 없으면 건너뛴다.
- 결과 요약은 `[V8_REPROCESS]` 로그(비밀값은 찍지 않는다).
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
import requests
import structlog
from sqlalchemy import create_engine, text

from app.celery_app import app
from app.config import config

logger = structlog.get_logger(__name__)

LOCK_KEY = "iap:v8_reprocess"
_engine = None


def _get_engine():
    global _engine
    if _engine is None:
        _engine = create_engine(config.pg_dsn, pool_recycle=3600, pool_pre_ping=True, pool_size=1, max_overflow=0)
    return _engine


def _token() -> str:
    now = datetime.now(timezone.utc)
    # iat 를 조금 앞당긴다 — API 는 iat 가 미래면 거절한다(시계 차이)
    return jwt.encode({"iat": now - timedelta(seconds=30), "exp": now + timedelta(minutes=10), "aud": "iap"},
                      config.backoffice_jwt_secret, algorithm="HS256")


def call_reprocess_api() -> requests.Response:
    return requests.post(
        f"{config.iap_api_base_url.rstrip('/')}/api/admin/v8/reprocess",
        params={"dry_run": "false", "scheduled": "true"},
        headers={"Authorization": f"Bearer {_token()}"},
        timeout=config.v8_reprocess_timeout_seconds,
    )


def run(engine=None) -> dict:
    if not config.backoffice_jwt_secret:
        logger.warning("[V8_REPROCESS] skipped: WORKER_BACKOFFICE_JWT_SECRET not set")
        return {"skipped": "no_jwt_secret"}
    eng = engine or _get_engine()
    with eng.connect() as conn:
        got = conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": LOCK_KEY}).scalar()
        conn.commit()
        if not got:
            logger.info("[V8_REPROCESS] skipped: previous run still holds the lock")
            return {"skipped": "already_running"}
        try:
            try:
                resp = call_reprocess_api()
            except requests.Timeout:
                # API 는 끝까지 돈다(자기 잠금으로 다음 실행과 겹치지 않음). 공용 큐를 오래 붙잡지 않으려고 짧게 기다린다
                logger.info("[V8_REPROCESS] triggered; still running on API (result in API log)")
                return {"triggered": True}
            except requests.RequestException as e:
                logger.error(f"[V8_REPROCESS] request failed: {type(e).__name__}")
                return {"error": type(e).__name__}
            if resp.status_code != 200:
                logger.error(f"[V8_REPROCESS] failed: {resp.status_code} {resp.text[:300]}")
                return {"error": resp.status_code}
            body = resp.json()
            out: dict = {"summary": body.get("summary") or {}}
            if body.get("skipped"):
                out["skipped"] = body["skipped"]
            level = logger.warning if _attention(out["summary"]) else logger.info
            level(f"[V8_REPROCESS] {json.dumps(out, sort_keys=True)}")
            return out
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": LOCK_KEY})
            conn.commit()


def _attention(summary: Optional[dict]) -> bool:
    """사람이 볼 만한 결과(환불 실패·선점 경합 외 실패, 다른 곳으로 전달된 판매)가 있으면 경고 수준으로 남긴다."""
    return any(("failed" in k or "error" in k or "needs_review" in k or "delivered_elsewhere" in k)
               for k in (summary or {}))


@app.task(
    name="iap.v8_reprocess",
    acks_late=True,
    queue="background_job_queue",
)
def v8_reprocess():
    return run()
