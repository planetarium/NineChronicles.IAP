"""추가 V8 환경 develop(app/v8_env.py) — 기본(운영 V8)과 verse id·서명자가 같고 판매 번호가 겹치는 두 환경을 섞지 않는가.

V8 은 환경마다 **실제 HTTP 서버**(_V8Server)로 흉내 낸다: 토큰이 다르면 401, 판매 번호가 같아도 자기 판매만 안다. 그래서 주소·토큰·
번호 중 하나라도 섞이면 요청 기록에 드러난다. DB 는 tests/conftest.py 의 Postgres(TEST_DB_URI), 지급 큐만 대역이다.
"""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from sqlalchemy import select

from shared.enums import ProductType, ReceiptStatus, V8OrderStatus
from shared.models.receipt import Receipt
from shared.models.v8 import V8Event, V8Order
from shared.utils.v8 import sign_webhook
from tests.api.test_v8_payment import (
    AGENT,
    AGENT_KEY,
    AVATAR,
    PLANET,
    PLAYER,
    SECRET,
    SIGNER,
    VERSE,
    _age_order,
    _reprocess,
    admin_headers,  # noqa: F401 — 픽스처
    game_token,
    make_product,
    requester_token,
)

DEV_SECRET = "develop-webhook-secret"
PROD_ORIGIN = f"https://{VERSE}.verse8.games"
DEV_ORIGIN = f"https://{VERSE}.dev.verse8.games"
DEV_VERSE = f"develop:{VERSE}"
SID = 1186  # 두 환경에 같은 번호의 판매


class _V8Server:
    def __init__(self, token: str):
        self.token, self.sales, self.requests, self.fail_refund = token, [], [], False
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self):
                outer.requests.append(f"{self.command} {self.path}")
                if self.headers.get("Authorization") == f"Bearer {outer.token}":
                    return True
                self._send(401, {"message": "Unauthorized"})
                return False

            def do_GET(self):
                if not self._auth():
                    return
                if parse_qs(urlsplit(self.path).query).get("verseId") != [VERSE]:  # `develop:` 이 V8 로 새면 안 된다
                    return self._send(404, {"message": "Verse not found"})
                self._send(200, {"sales": outer.sales})

            def do_POST(self):
                if not self._auth():
                    return
                url = urlsplit(self.path)
                sid = url.path.split("/sales/")[1].split("/")[0]
                if not sid.isdigit() or parse_qs(url.query).get("verseId") != [VERSE]:
                    return self._send(400, {"message": "Validation failed (numeric string is expected)"})
                sale = next((s for s in outer.sales if str(s["id"]) == sid), None)
                if outer.fail_refund or sale is None:
                    return self._send(500 if sale else 404, {"message": "no"})
                sale.update(status="refunded", refundedAt=datetime.now(timezone.utc).isoformat())
                self._send(200, {"success": True})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def sale(self, sku, sid=SID, unit=299, stage="PREVIEW", minutes_ago=0.0, delivery=None):
        self.sales.append({
            "id": sid, "quantity": 1, "unitPrice": unit, "status": "completed", "refundedAt": None, "stage": stage,
            "createdAt": (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(),
            "item": {"productId": sku}, "buyer": {"walletAddress": PLAYER.address}, "externalDelivery": delivery})

    @property
    def refunds(self):
        return [r for r in self.requests if r.startswith("POST")]


@pytest.fixture
def servers():
    prod, dev = _V8Server("prod-token"), _V8Server("develop-token")
    yield prod, dev
    for s in (prod, dev):
        s.httpd.shutdown()
        s.httpd.server_close()


@pytest.fixture
def base_config(monkeypatch, servers):
    """기본 환경만 — 인터널처럼 두 출처 모두 CORS 에 있다."""
    from app.config import config

    for k, v in {
        "stage": "internal", "v8_payment_enabled": True, "v8_verses": {VERSE: [PLANET]},
        "v8_game_token_signer": SIGNER.address, "v8_webhook_secret": SECRET, "v8_allowed_stages": ["PREVIEW"],
        "v8_api_base": servers[0].url, "v8_owner_token": "prod-token", "v8_cors_origins": [PROD_ORIGIN, DEV_ORIGIN],
    }.items():
        monkeypatch.setattr(config, k, v)
    return config


# 차트가 넣는 모양 그대로 — verses·game_origins 는 JSON 문자열(해석은 app/v8_env.py 가 한다)
DEVELOP = {"v8_develop_verses": json.dumps({VERSE: [PLANET]}), "v8_develop_webhook_secret": DEV_SECRET,
           "v8_develop_owner_token": "develop-token", "v8_develop_game_origins": json.dumps([DEV_ORIGIN])}


@pytest.fixture
def both(monkeypatch, base_config, servers):
    for k, v in {**DEVELOP, "v8_develop_api_base": servers[1].url}.items():
        monkeypatch.setattr(base_config, k, v)
    return base_config


@pytest.fixture
def client(db_session, base_config):
    from app.dependencies import session as app_session
    from main import app

    app.dependency_overrides[app_session] = lambda: db_session
    try:
        with patch("app.api.purchase.send_to_worker", return_value="task-1") as send, \
                patch("app.api.purchase.verify_avatar_owner_of", return_value=None):
            c = TestClient(app)
            c.send_mock = send
            yield c
    finally:
        app.dependency_overrides.pop(app_session, None)


def intent(client, product, origin, **kw):
    headers = {"X-V8-Auth": game_token(**kw), "Authorization": requester_token(AGENT_KEY)}
    if origin:
        headers["Origin"] = origin
    return client.post("/api/v8/intent", headers=headers, json={
        "productId": product.id, "agentAddress": AGENT, "avatarAddress": AVATAR, "planetId": PLANET})


def webhook(client, secret, sku, sid=SID, ref=None, eid=None, verse=VERSE, stage="PREVIEW"):
    eid, t = eid or str(uuid4()), int(time.time())
    body = json.dumps({"eventId": eid, "eventType": "vx_shop.purchase", "verseId": verse, "account": PLAYER.address,
                       "productId": sku, "quantity": 1, "stage": stage, "timestamp": t, "purchaseId": sid,
                       "clientReference": ref}).encode()
    headers = {"X-V8-Event-Id": eid, "X-V8-Timestamp": str(t)}
    if secret:
        headers["X-V8-Signature"] = sign_webhook(secret, t, body)
    return client.post("/api/v8/webhook", content=body, headers=headers)


def order(db_session, oid) -> V8Order:
    db_session.expire_all()
    return db_session.scalar(select(V8Order).where(V8Order.uuid == oid))


# ───────────────────────────────────────────── 알림·판매 번호


class TestSameSaleNumber:
    @pytest.mark.parametrize("first", ["prod", "develop"])
    def test_both_delivered_once_each_from_their_own_v8(self, client, db_session, both, servers, first):
        prod, dev = servers
        p = make_product(db_session)
        orders = {"prod": intent(client, p, PROD_ORIGIN).json()["orderId"],
                  "develop": intent(client, p, DEV_ORIGIN).json()["orderId"]}  # 대기 주문 1개 규칙도 환경별
        prod.sale(p.google_sku)
        dev.sale(p.google_sku)
        secrets = {"prod": SECRET, "develop": DEV_SECRET}
        for i, name in enumerate([first, "develop" if first == "prod" else "prod"]):
            # 참조값 없이도(예전 대조) 자기 환경의 주문에 붙는다
            w = webhook(client, secrets[name], p.google_sku)
            assert w.json()["result"] == "delivered" and w.json()["orderId"] == orders[name], w.text
            assert client.send_mock.call_count == i + 1
        o_prod, o_dev = order(db_session, orders["prod"]), order(db_session, orders["develop"])
        assert (o_prod.verse_id, o_prod.sale_id) == (VERSE, "1186")
        assert (o_dev.verse_id, o_dev.sale_id) == (DEV_VERSE, "develop:1186")
        assert set(db_session.scalars(select(Receipt.order_id).where(Receipt.status == ReceiptStatus.VALID))) == {
            f"v8:{VERSE}:1186", f"v8:{DEV_VERSE}:1186"}
        assert prod.refunds == dev.refunds == []

        # 같은 판매의 다른 알림은 각 환경에서 더 지급하지 않는다
        for name in secrets:
            assert webhook(client, secrets[name], p.google_sku).json()["result"] == "sale_already_handled"
        assert client.send_mock.call_count == 2

    def test_same_event_id_in_both(self, client, db_session, both, servers):
        p = make_product(db_session)
        for origin, server in zip((PROD_ORIGIN, DEV_ORIGIN), servers):
            intent(client, p, origin)
            server.sale(p.google_sku)
        eid = str(uuid4())
        assert webhook(client, SECRET, p.google_sku, eid=eid).json()["result"] == "delivered"
        w = webhook(client, DEV_SECRET, p.google_sku, eid=eid).json()
        assert w["result"] == "delivered" and "duplicate" not in w
        assert webhook(client, DEV_SECRET, p.google_sku, eid=eid).json()["duplicate"] is True
        assert client.send_mock.call_count == 2

    @pytest.mark.parametrize("with_ref", [True, False])
    def test_develop_sale_never_pays_a_prod_order(self, client, db_session, both, servers, with_ref):
        """develop 판매가 운영 V8 주문을 가리켜도(참조값 포함) 붙지 않고, develop 판매만 develop 에서 환불된다."""
        prod, dev = servers
        p = make_product(db_session)
        oid = intent(client, p, PROD_ORIGIN).json()["orderId"]
        dev.sale(p.google_sku)
        prod.sale(p.google_sku)  # 같은 번호의 운영 판매 — 건드리면 안 된다
        w = webhook(client, DEV_SECRET, p.google_sku, ref=oid if with_ref else None)
        assert w.json()["result"] == "no_order_refunded", w.text
        client.send_mock.assert_not_called()
        assert order(db_session, oid).status == V8OrderStatus.PENDING
        assert len(dev.refunds) == 1 and "/sales/1186/refund" in dev.refunds[0]
        assert prod.requests == []
        # 운영 알림은 그대로 지급된다
        assert webhook(client, SECRET, p.google_sku, ref=oid).json()["result"] == "delivered"

    def test_prod_sale_never_pays_a_develop_order(self, client, db_session, both, servers):
        prod, dev = servers
        p = make_product(db_session)
        oid = intent(client, p, DEV_ORIGIN).json()["orderId"]
        prod.sale(p.google_sku)
        assert webhook(client, SECRET, p.google_sku, ref=oid).json()["result"] == "no_order_refunded"
        assert order(db_session, oid).status == V8OrderStatus.PENDING
        assert len(prod.refunds) == 1 and dev.requests == []
        client.send_mock.assert_not_called()

    def test_rejected_develop_sale_is_refunded_on_develop_only(self, client, db_session, both, servers):
        prod, dev = servers
        p = make_product(db_session)
        oid = intent(client, p, DEV_ORIGIN).json()["orderId"]
        dev.sale(p.google_sku, unit=1)  # 금액 불일치
        prod.sale(p.google_sku)
        assert webhook(client, DEV_SECRET, p.google_sku, ref=oid).json()["result"] == "rejected_refunded"
        assert order(db_session, oid).status == V8OrderStatus.REFUNDED
        assert len(dev.refunds) == 1 and prod.requests == []


class TestSignature:
    @pytest.mark.parametrize("secret", ["wrong", None])
    def test_wrong_or_missing_signature(self, client, db_session, both, servers, secret):
        p = make_product(db_session)
        assert webhook(client, secret, p.google_sku).status_code == 401
        assert db_session.scalar(select(V8Event)) is None
        assert servers[0].requests == servers[1].requests == []

    @pytest.mark.parametrize("secret", [SECRET, DEV_SECRET])
    def test_body_cannot_pick_the_environment(self, client, db_session, both, secret):
        p = make_product(db_session)
        w = webhook(client, secret, p.google_sku, verse=DEV_VERSE)
        assert (w.status_code, w.json()["result"]) == (400, "verse_not_allowed")

    def test_develop_accepts_preview_only(self, client, db_session, both, servers, monkeypatch):
        """기본 환경이 PROD 를 받아도 develop 의 PROD 판매는 지급하지 않는다."""
        monkeypatch.setattr(both, "v8_allowed_stages", ["PROD", "PREVIEW"])
        p = make_product(db_session)
        oid = intent(client, p, DEV_ORIGIN).json()["orderId"]
        servers[1].sale(p.google_sku, stage="PROD")
        assert webhook(client, DEV_SECRET, p.google_sku, ref=oid, stage="PROD").json()["result"] == "stage_ignored"
        # 알림은 PREVIEW 라는데 판매가 PROD 인 경우도
        w = webhook(client, DEV_SECRET, p.google_sku, ref=oid)
        assert (w.status_code, w.json()["result"]) == (503, "sale_not_visible")
        client.send_mock.assert_not_called()


# ───────────────────────────────────────────── 주문


class TestIntentEnvironment:
    def test_origin_decides(self, client, db_session, both):
        p = make_product(db_session)
        a, b = intent(client, p, PROD_ORIGIN).json(), intent(client, p, DEV_ORIGIN.upper().replace("HTTPS", "https")).json()
        assert order(db_session, a["orderId"]).verse_id == VERSE
        assert order(db_session, b["orderId"]).verse_id == DEV_VERSE

    @pytest.mark.parametrize("origin", [None, "null", "https://evil.example", f"https://{VERSE}.staging.verse8.games",
                                        DEV_ORIGIN + ".evil.example"])
    def test_unknown_origin_is_rejected(self, client, db_session, both, origin):
        r = intent(client, make_product(db_session), origin)
        assert (r.status_code, r.json()["detail"]["code"]) == (403, "ORIGIN_NOT_ALLOWED")
        assert db_session.scalar(select(V8Order)) is None

    def test_order_is_visible_only_in_its_environment(self, client, db_session, both):
        oid = intent(client, make_product(db_session), DEV_ORIGIN).json()["orderId"]
        h = {"X-V8-Auth": game_token()}
        assert client.get(f"/api/v8/orders/{oid}", headers={**h, "Origin": PROD_ORIGIN}).status_code == 404
        assert client.post(f"/api/v8/orders/{oid}/cancel", headers={**h, "Origin": PROD_ORIGIN}).status_code == 404
        assert client.get(f"/api/v8/orders/{oid}", headers={**h, "Origin": DEV_ORIGIN}).json()["status"] == "PENDING"
        assert client.post(f"/api/v8/orders/{oid}/cancel", headers={**h, "Origin": DEV_ORIGIN}).json()["status"] == "CANCELED"

    def test_new_order_does_not_cancel_the_other_environments(self, client, db_session, both):
        p = make_product(db_session)
        oid = intent(client, p, PROD_ORIGIN).json()["orderId"]
        _age_order(db_session, oid, 10)  # 같은 환경이면 새 주문이 이 주문을 대체 취소한다
        assert intent(client, p, DEV_ORIGIN).status_code == 200
        assert order(db_session, oid).status == V8OrderStatus.PENDING
        assert intent(client, p, PROD_ORIGIN).status_code == 200
        assert order(db_session, oid).status == V8OrderStatus.CANCELED

    def test_free_product_order_is_labeled(self, client, db_session, both):
        p = make_product(db_session, ptype=ProductType.FREE, usd=None, vx=None)
        r = intent(client, p, DEV_ORIGIN)
        assert r.status_code == 200, r.text
        assert order(db_session, r.json()["orderId"]).verse_id == DEV_VERSE

    def test_separate_signer(self, client, db_session, both, monkeypatch):
        dev_signer = Account.create()
        monkeypatch.setattr(both, "v8_develop_game_token_signer", dev_signer.address)
        p = make_product(db_session)
        assert intent(client, p, DEV_ORIGIN).status_code == 401
        assert intent(client, p, PROD_ORIGIN, signer=dev_signer).status_code == 401
        assert intent(client, p, DEV_ORIGIN, signer=dev_signer).status_code == 200


# ───────────────────────────────────────────── 재처리


class TestReprocess:
    def test_orphans_are_handled_per_environment(self, client, db_session, both, servers, admin_headers):
        """알림이 안 온 같은 번호의 판매 — develop 은 주문이 있어 지급, 운영은 주문이 없어 환불."""
        prod, dev = servers
        p = make_product(db_session)
        oid = intent(client, p, DEV_ORIGIN).json()["orderId"]
        _age_order(db_session, oid, 61)
        dev.sale(p.google_sku, minutes_ago=60)
        prod.sale(p.google_sku, minutes_ago=60)
        run = _reprocess(client, admin_headers, dry_run=False)
        assert run["summary"] == {"refund_orphan:refunded": 1, "deliver_orphan:delivered": 1}, run
        assert order(db_session, oid).sale_id == "develop:1186"
        assert len(prod.refunds) == 1 and dev.refunds == []
        client.send_mock.assert_called_once()
        assert _reprocess(client, admin_headers, dry_run=False)["actions"] == []

    def test_unprocessed_event_and_failed_refund_go_back_to_develop(self, client, db_session, both, servers, admin_headers,
                                                                    monkeypatch):
        prod, dev = servers
        p = make_product(db_session)
        oid = intent(client, p, DEV_ORIGIN).json()["orderId"]
        prod.sale(p.google_sku)
        assert webhook(client, DEV_SECRET, p.google_sku, ref=oid).json()["result"] == "sale_not_visible"
        ev = db_session.scalar(select(V8Event).where(V8Event.event_id.like("develop:%")))
        assert ev.verse_id == ev.payload["verseId"] == DEV_VERSE and ev.processed_at is None
        ev.created_at = datetime.now(timezone.utc) - timedelta(minutes=20)
        db_session.commit()
        dev.sale(p.google_sku, unit=1)
        dev.fail_refund = True
        assert _reprocess(client, admin_headers, dry_run=False)["summary"]["reprocess_event:rejected_refund_failed"] == 1
        assert order(db_session, oid).status == V8OrderStatus.REFUND_FAILED

        # develop 이 꺼지면 — 운영 V8 로 넘어가지 않고, 다시 켰을 때 이어 갈 수 있게 상태도 그대로
        before = len(prod.requests)
        with monkeypatch.context() as m:
            m.setattr(both, "v8_develop_owner_token", None)
            assert _reprocess(client, admin_headers, dry_run=False)["summary"] == {"retry_refund:error": 1}
        assert order(db_session, oid).status == V8OrderStatus.REFUND_FAILED
        assert not prod.refunds and len(prod.requests) == before + 1  # 기본 환경의 판매 조회 한 번뿐

        dev.fail_refund = False
        assert _reprocess(client, admin_headers, dry_run=False)["summary"] == {"retry_refund:refunded": 1}
        assert order(db_session, oid).status == V8OrderStatus.REFUNDED
        assert prod.refunds == []

    def test_held_and_orderless_refunds_stay_on_develop(self, client, db_session, both, servers, admin_headers):
        """남의 주문을 가리킨 결제(보류 → 환불)와 주문 없는 결제의 환불 재시도 — 같은 번호의 운영 판매는 그대로."""
        prod, dev = servers
        p = make_product(db_session)
        oid = intent(client, p, DEV_ORIGIN, account=Account.create().address).json()["orderId"]
        for sid in (SID, SID + 1):
            dev.sale(p.google_sku, sid=sid)
            prod.sale(p.google_sku, sid=sid)
        assert webhook(client, DEV_SECRET, p.google_sku, ref=oid).json()["result"] == "needs_review"
        dev.fail_refund = True
        assert webhook(client, DEV_SECRET, p.google_sku, sid=SID + 1).json()["result"] == "no_order_refund_failed"
        dev.fail_refund = False
        run = _reprocess(client, admin_headers, dry_run=False)
        assert run["summary"] == {"refund_held:refunded": 1, "retry_orderless_refund:refunded": 1}, run
        assert [s["status"] for s in dev.sales] == ["refunded"] * 2
        assert prod.refunds == [] and order(db_session, oid).status == V8OrderStatus.PENDING

    def test_non_iap_sale_of_the_same_number_is_reported_for_each(self, client, db_session, both, servers, admin_headers):
        for s in servers:
            s.sale("not_iap_item", minutes_ago=60)
        assert _reprocess(client, admin_headers, dry_run=False)["summary"] == {"not_iap_sku:recorded": 2}
        assert set(db_session.scalars(select(V8Event.sale_id).where(V8Event.sale_id.isnot(None)))) == {"1186", "develop:1186"}
        assert servers[0].refunds == servers[1].refunds == []

    def test_order_made_before_develop_was_on(self, client, db_session, both, servers, admin_headers):
        """켜기 전에 develop 게임이 만든 주문은 기본 환경 것으로 남아 있다 — develop 판매에 붙지 않고 그 판매는 develop 에서 환불된다."""
        p = make_product(db_session)
        oid = intent(client, p, PROD_ORIGIN).json()["orderId"]
        _age_order(db_session, oid, 61)
        servers[1].sale(p.google_sku, minutes_ago=60)
        assert _reprocess(client, admin_headers, dry_run=False)["summary"] == {"refund_orphan:refunded": 1}
        assert len(servers[1].refunds) == 1 and servers[0].refunds == []
        client.send_mock.assert_not_called()

    def test_delivered_elsewhere_looks_up_the_develop_event(self, client, db_session, both, servers, admin_headers):
        """V8 이 전달 성공이라는데 이 IAP 에 기록이 없는 판매 — 운영 쪽에 같은 eventId 가 있어도 우리가 받은 것으로 보지 않는다."""
        p, eid = make_product(db_session), str(uuid4())
        db_session.add(V8Event(event_id=eid, verse_id=VERSE, payload={}, result="held_released",
                               processed_at=datetime.now(timezone.utc)))
        db_session.commit()
        servers[1].sale(p.google_sku, minutes_ago=60, delivery={"status": "SUCCESS", "requestPayload": {"eventId": eid}})
        run = _reprocess(client, admin_headers, dry_run=False)
        assert run["summary"] == {"delivered_elsewhere": 1} and servers[1].refunds == []

    def test_expired_develop_token_does_not_stop_the_default_environment(self, client, db_session, both, servers,
                                                                         admin_headers, monkeypatch):
        p = make_product(db_session)
        servers[0].sale(p.google_sku, minutes_ago=60)
        with monkeypatch.context() as m:
            m.setattr(both, "v8_develop_owner_token", "expired")
            run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
            assert run["summary"] == {"refund_orphan:refunded": 1, "develop_list_sales_failed": 1}, run
            h = client.get("/api/admin/v8/health", headers=admin_headers).json()
            assert h["reprocess"]["stale"] is False
            assert h["ok"] is False and h["envs"]["develop"]["salesScanFailed"] is True
        _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is True and h["envs"]["develop"]["salesScanFailed"] is False
        # 반대로 기본 환경의 조회 실패는 예전처럼 성공으로 치지 않는다
        monkeypatch.setattr(both, "v8_owner_token", "expired")
        run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert run["summary"] == {"list_sales_failed": 1}
        hb = db_session.scalar(select(V8Event).where(V8Event.event_id == "v8:reprocess:heartbeat"))
        assert "list_sales_failed" not in hb.payload["summary"]


# ───────────────────────────────────────────── 켜짐 조건·추가 설정 없음


class TestActivation:
    def _is_as_before(self, client, db_session, servers, admin_headers):
        """추가 환경이 없는 것과 같은가: 출처를 안 보고, develop 알림은 401, develop V8 은 부르지 않고, 저장 값·응답도 예전 그대로."""
        p = make_product(db_session)
        oid = intent(client, p, None).json()["orderId"]
        assert order(db_session, oid).verse_id == VERSE
        assert client.get(f"/api/v8/orders/{oid}", headers={"X-V8-Auth": game_token()}).status_code == 200
        servers[0].sale(p.google_sku)
        assert webhook(client, DEV_SECRET, p.google_sku, ref=oid).status_code == 401
        assert webhook(client, SECRET, p.google_sku, ref=oid).json()["result"] == "delivered"
        assert order(db_session, oid).sale_id == "1186"
        _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is True and "envs" not in h
        hb = db_session.scalar(select(V8Event).where(V8Event.event_id == "v8:reprocess:heartbeat"))
        assert set(hb.payload) == {"summary", "deliveredElsewhere"}
        assert servers[1].requests == []

    def test_no_extra_settings(self, client, db_session, base_config, servers, admin_headers):
        from app.v8_env import cors_origins

        self._is_as_before(client, db_session, servers, admin_headers)
        assert cors_origins() == [PROD_ORIGIN, DEV_ORIGIN]

    @pytest.mark.parametrize("stage", ["production", "mainnet"])
    def test_never_on_in_mainnet_stages(self, client, db_session, both, servers, admin_headers, monkeypatch, stage):
        from app.v8_env import active_envs, cors_origins

        monkeypatch.setattr(both, "stage", stage)
        monkeypatch.setattr(both, "v8_cors_origins", [PROD_ORIGIN])
        assert [e.name for e in active_envs()] == [""] and cors_origins() == [PROD_ORIGIN]
        self._is_as_before(client, db_session, servers, admin_headers)

    @pytest.mark.parametrize("override", [
        {"v8_develop_owner_token": None}, {"v8_develop_verses": "{}"}, {"v8_develop_api_base": ""},
        {"v8_develop_webhook_secret": SECRET}, {"v8_develop_webhook_secret": ""}])
    def test_incomplete_or_ambiguous_settings_stay_off(self, client, db_session, both, monkeypatch, override):
        from app.v8_env import active_envs, develop_problem

        for k, v in override.items():
            monkeypatch.setattr(both, k, v)
        assert len(active_envs()) == 1
        assert DEV_SECRET not in develop_problem() and SECRET not in develop_problem()
        # develop 출처의 주문을 기본 환경 것으로 만들지 않는다. 기본 환경은 그대로
        p = make_product(db_session)
        assert intent(client, p, DEV_ORIGIN).status_code == 503
        assert intent(client, p, PROD_ORIGIN).status_code == 200

    def test_same_api_base_stays_off(self, both, monkeypatch):
        from app.v8_env import develop_env

        assert develop_env() is not None
        monkeypatch.setattr(both, "v8_develop_api_base", both.v8_api_base + "/")
        assert develop_env() is None

    def test_settings_are_read_from_env(self, monkeypatch, base_config):
        """차트가 넣는 이름·모양(JSON 문자열)으로 읽히고, develop 환경에서 해석된 값이 된다."""
        from app.config import Settings
        from app.v8_env import develop_env

        for k, v in {"VERSES": json.dumps({VERSE: [PLANET]}), "WEBHOOK_SECRET": "s", "API_BASE": "https://d.example",
                     "OWNER_TOKEN": "t", "GAME_ORIGINS": json.dumps([DEV_ORIGIN])}.items():
            monkeypatch.setenv(f"API_V8_DEVELOP_{k}", v)
        s = Settings()
        assert (s.v8_develop_webhook_secret, s.v8_develop_api_base, s.v8_develop_owner_token) == ("s", "https://d.example", "t")
        for k in ("v8_develop_verses", "v8_develop_game_origins", "v8_develop_webhook_secret", "v8_develop_api_base",
                  "v8_develop_owner_token"):
            monkeypatch.setattr(base_config, k, getattr(s, k))
        assert develop_env().verses == {VERSE: [PLANET]}

    # 빈 값·깨진 JSON·맨 주소·모양이 틀린 JSON. 예전에는 Settings() 가 SettingsError 로 iap-api 전체 기동을 막았다.
    BAD_VALUES = [
        pytest.param("VERSES", "", id="verses-empty"), pytest.param("VERSES", "{bad", id="verses-broken-json"),
        pytest.param("VERSES", "   ", id="verses-blank"), pytest.param("VERSES", json.dumps([VERSE]), id="verses-array"),
        pytest.param("VERSES", json.dumps({VERSE: PLANET}), id="verses-planet-not-list"),
        pytest.param("VERSES", json.dumps({VERSE: [1]}), id="verses-planet-not-string"),
        pytest.param("VERSES", "[" * 100000, id="verses-too-deep"),
        pytest.param("GAME_ORIGINS", "", id="origins-empty"), pytest.param("GAME_ORIGINS", DEV_ORIGIN, id="origins-bare-url"),
        pytest.param("GAME_ORIGINS", "[bad", id="origins-broken-json"),
        pytest.param("GAME_ORIGINS", json.dumps(DEV_ORIGIN), id="origins-json-string"),
        pytest.param("GAME_ORIGINS", json.dumps({DEV_ORIGIN: True}), id="origins-object"),
        pytest.param("GAME_ORIGINS", json.dumps([]), id="origins-empty-array"),
        pytest.param("GAME_ORIGINS", json.dumps([1]), id="origins-not-string"),
    ]

    @pytest.mark.parametrize("key,raw", BAD_VALUES)
    def test_bad_values_do_not_stop_boot(self, monkeypatch, key, raw):
        """값 모양이 틀려도 설정 읽기(기동)는 성공한다."""
        from app.config import Settings

        for k, v in {"VERSES": json.dumps({VERSE: [PLANET]}), "WEBHOOK_SECRET": "s", "API_BASE": "https://d.example",
                     "OWNER_TOKEN": "t", "GAME_ORIGINS": json.dumps([DEV_ORIGIN]), key: raw}.items():
            monkeypatch.setenv(f"API_V8_DEVELOP_{k}", v)
        assert getattr(Settings(), f"v8_develop_{key.lower()}") == raw

    @pytest.mark.parametrize("key,raw", BAD_VALUES)
    def test_bad_values_turn_only_develop_off(self, client, db_session, both, servers, monkeypatch, caplog, key, raw):
        """develop 만 꺼지고 이유가 [V8_ENV] 로 남는다(값은 안 찍는다). 운영 V8 주문·알림·CORS 는 그대로."""
        import logging

        from app.v8_env import active_envs, cors_origins, develop_problem, log_develop_status

        monkeypatch.setattr(both, f"v8_develop_{key.lower()}", raw)
        assert [e.name for e in active_envs()] == [""]
        problem = develop_problem()
        assert f"API_V8_DEVELOP_{key}" in problem
        assert DEV_ORIGIN not in problem and VERSE not in problem and DEV_SECRET not in problem
        assert cors_origins() == [PROD_ORIGIN, DEV_ORIGIN]  # 기존 목록 그대로(develop 몫은 안 더해진다)
        log = logging.getLogger("test-v8-env")
        with caplog.at_level(logging.INFO, logger="test-v8-env"):
            log_develop_status(log)
        lines = [r.getMessage() for r in caplog.records if "[V8_ENV]" in r.getMessage()]
        assert lines and all("OFF" in m and f"API_V8_DEVELOP_{key}" in m for m in lines), lines
        assert all(raw.strip() not in m for m in lines if raw.strip() and len(raw.strip()) > 2)
        # 운영 V8 은 그대로 — 출처 없는 주문도, 운영 출처 주문도 기본 환경, 운영 비밀 알림은 지급
        p = make_product(db_session)
        oid = intent(client, p, PROD_ORIGIN).json()["orderId"]
        assert order(db_session, oid).verse_id == VERSE
        servers[0].sale(p.google_sku)
        assert webhook(client, DEV_SECRET, p.google_sku, ref=oid).status_code == 401
        assert webhook(client, SECRET, p.google_sku, ref=oid).json()["result"] == "delivered"
        assert servers[1].requests == []

    def test_secrets_not_in_repr(self, both):
        from app.v8_env import develop_env

        assert DEV_SECRET not in repr(develop_env()) and "develop-token" not in repr(develop_env())
