"""V8 결제 재처리 정기 작업(iap.v8_reprocess) — API 호출·인증·중복 실행 방지 잠금.

API 재처리 자체(알림 미도착 지급·환불 등)는 tests/api/test_v8_payment.py 가 본다. 여기선 워커가 ① 비밀이 없으면 안 부르고
② 이전 실행이 잠금을 쥐고 있으면 안 부르고 ③ 부를 때 scheduled=true·dry_run=false·관리자 JWT 로 한 번 부르고 잠금을 푸는지.
"""
import importlib

import jwt
import pytest
from sqlalchemy import text

from tests.worker.test_reconcile_purchase_signal import worker_app_imported  # noqa: E402

SECRET = "worker-test-backoffice-secret"


@pytest.fixture(scope="module")
def mod():
    with worker_app_imported():
        return importlib.import_module("app.tasks.v8_reprocess")


class Resp:
    def __init__(self, code=200, body=None):
        self.status_code = code
        self._body = body or {}
        self.text = str(self._body)

    def json(self):
        return self._body


@pytest.fixture
def calls(mod, monkeypatch):
    seen = []

    def fake_post(url, params=None, headers=None, timeout=None):
        seen.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        return Resp(200, {"dryRun": False, "actions": [{"action": "deliver_orphan", "result": "delivered"}],
                          "summary": {"deliver_orphan:delivered": 1}})

    monkeypatch.setattr(mod.requests, "post", fake_post)
    monkeypatch.setattr(mod.config, "backoffice_jwt_secret", SECRET)
    monkeypatch.setattr(mod.config, "iap_api_base_url", "http://iap-api")
    return seen


def test_skips_without_secret(mod, calls, monkeypatch):
    monkeypatch.setattr(mod.config, "backoffice_jwt_secret", None)
    assert mod.run(engine=object()) == {"skipped": "no_jwt_secret"}
    assert calls == []


def test_calls_api_once_with_admin_jwt_and_releases_lock(mod, calls, db_engine):
    out = mod.run(engine=db_engine)
    assert out == {"summary": {"deliver_orphan:delivered": 1}}
    assert len(calls) == 1
    c = calls[0]
    assert c["url"] == "http://iap-api/api/admin/v8/reprocess"
    assert c["params"] == {"dry_run": "false", "scheduled": "true"}
    token = c["headers"]["Authorization"].split(" ", 1)[1]
    assert jwt.decode(token, SECRET, audience="iap", algorithms=["HS256"])
    # 잠금이 풀렸다 — 다른 커넥션이 잡을 수 있다
    with db_engine.connect() as other:
        assert other.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": mod.LOCK_KEY}).scalar() is True
        other.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": mod.LOCK_KEY})


def test_concurrent_run_is_skipped(mod, calls, db_engine):
    with db_engine.connect() as holder:  # 이전 실행이 아직 도는 중
        assert holder.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": mod.LOCK_KEY}).scalar() is True
        try:
            assert mod.run(engine=db_engine) == {"skipped": "already_running"}
            assert calls == []
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": mod.LOCK_KEY})
    assert mod.run(engine=db_engine)["summary"] == {"deliver_orphan:delivered": 1}
    assert len(calls) == 1


def test_api_error_releases_lock(mod, calls, db_engine, monkeypatch):
    monkeypatch.setattr(mod.requests, "post", lambda *a, **k: Resp(500, {"detail": "boom"}))
    assert mod.run(engine=db_engine) == {"error": 500}
    with db_engine.connect() as other:
        assert other.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": mod.LOCK_KEY}).scalar() is True
        other.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": mod.LOCK_KEY})


def test_timeout_means_still_running_and_releases_lock(mod, calls, db_engine, monkeypatch):
    def slow(*a, **k):
        raise mod.requests.Timeout("read timeout")

    monkeypatch.setattr(mod.requests, "post", slow)
    assert mod.run(engine=db_engine) == {"triggered": True}
    with db_engine.connect() as other:
        assert other.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": mod.LOCK_KEY}).scalar() is True
        other.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": mod.LOCK_KEY})


def test_jwt_iat_is_backdated(mod, calls, db_engine):
    import time

    mod.run(engine=db_engine)
    token = calls[0]["headers"]["Authorization"].split(" ", 1)[1]
    claims = jwt.decode(token, SECRET, audience="iap", algorithms=["HS256"])
    assert claims["iat"] <= time.time() - 20 and claims["exp"] - claims["iat"] < 3600


def test_scheduled_every_10_minutes():
    with worker_app_imported():
        celery_app = importlib.import_module("app.celery_app").app
        celery_app.loader.import_default_modules()
        entry = next(e for e in celery_app.conf.beat_schedule.values() if e["task"] == "iap.v8_reprocess")
        assert "iap.v8_reprocess" in celery_app.tasks
    assert entry["schedule"].minute == set(range(0, 60, 10))
    assert entry["options"]["queue"] == "background_job_queue"


def test_attention_includes_delivered_elsewhere_and_scan_errors(mod):
    """다섯째 리뷰(12/4): 다른 곳으로 전달된 판매(자동 지급·환불 건너뜀)·판매 스캔 오류도 경고 수준 로그."""
    assert mod._attention({"delivered_elsewhere": 1})
    assert mod._attention({"scan_sale:error": 1})
    assert mod._attention({"scan_sales:error": 1})
    assert not mod._attention({"deliver_orphan:delivered": 1, "refund_orphan:refunded": 2})
