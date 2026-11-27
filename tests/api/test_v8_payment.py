"""V8(Verse8) VX 결제 연동 — 주문(/api/v8/intent) → 결제 알림(/api/v8/webhook) → 판매 재확인 → 지급/환불.

DB 는 tests/conftest.py 의 db_session(Postgres, 테스트마다 롤백). TEST_DB_URI 가 없으면 DB 테스트는 건너뛴다.
실행(리포 루트): TEST_DB_URI=postgresql://…/iap_…test PYTHONPATH=apps/api:apps/shared apps/api/.venv/bin/python -m pytest tests/api/test_v8_payment.py -q

외부는 전부 대역: V8 판매 API = FakeSales, 지급 큐 = send_to_worker mock(실제 grant_items tx 없음), 헤드리스 = 호출 안 함.
"""
import base64
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient
from sqlalchemy import select

from shared.enums import ProductAssetUISize, ProductType, ReceiptStatus, Store, V8OrderStatus
from shared.models.mileage import Mileage
from shared.models.product import Price, Product
from shared.models.receipt import Receipt
from shared.models.v8 import V8Event, V8Order
from shared.utils.v8 import (
    V8AuthError,
    find_candidate_sales,
    sign_webhook,
    validate_v8_sale,
    verify_game_token,
    verify_webhook_signature,
    vx_price_from_usd,
)

VERSE = "test-9c-verse"
PLANET = "0x100000000000"  # ODIN_INTERNAL
SECRET = "test-webhook-secret"
AGENT = "0x1111111111111111111111111111111111111111"
AVATAR = "0x2222222222222222222222222222222222222222"
SIGNER = Account.create()
PLAYER = Account.create()  # V8 계정(토큰 account) — 9c 에이전트와 다를 수 있다


# ───────────────────────────────────────────── 대역


class FakeSales:
    """V8 판매 조회·환불 대역(g2-sync GET /v1/vx-shop-items/sales, POST …/refund 모양)."""

    def __init__(self):
        self.sales: list[dict] = []
        self.refunds: list[str] = []
        self.fail_list = False
        self.fail_refund = False

    def add(self, sku: str, unit: int, account: str = None, stage: str = "PROD", created: datetime = None, **kw) -> str:
        sid = str(1000 + len(self.sales))
        self.sales.append({
            "id": int(sid), "userUid": "u1", "shopItemId": 1, "quantity": kw.get("quantity", 1),
            "unitPrice": unit, "totalPrice": unit, "status": kw.get("status", "completed"),
            "createdAt": (created or datetime.now(timezone.utc)).isoformat(),
            "refundedAt": None, "disputeStatus": None, "stage": stage,
            "item": {"id": 1, "productId": sku, "name": sku},
            "buyer": {"uid": "u1", "walletAddress": account or PLAYER.address},
        })
        return sid

    def list_sales(self, verse_id):
        if self.fail_list:
            raise RuntimeError("V8 down")
        return list(self.sales)

    def refund_sale(self, verse_id, sale_id):
        if self.fail_refund:
            return False, "500 boom"
        self.refunds.append(str(sale_id))
        return True, ""


def game_token(account=None, verse=VERSE, exp=None, signer=SIGNER, extra=None, raw_msg=False) -> str:
    payload = {"verse": verse, "account": (account or PLAYER.address), "sub": None, "follow": False,
               "exp": exp if exp is not None else int(time.time()) + 3600}
    payload.update(extra or {})
    js = json.dumps(payload)
    msg = js if raw_msg else base64.urlsafe_b64encode(js.encode()).decode().rstrip("=")
    sig = signer.sign_message(encode_defunct(text=msg)).signature.hex()
    return base64.b64encode(json.dumps({"msg": msg, "signature": sig if sig.startswith("0x") else "0x" + sig}).encode()).decode()


def webhook_request(client, *, sku, account=None, stage="PROD", event_id=None, ts=None, secret=SECRET, quantity=1, sig=None):
    eid = event_id or str(uuid4())
    t = ts if ts is not None else int(time.time())
    body = json.dumps({"eventId": eid, "eventType": "vx_shop.purchase", "verseId": VERSE,
                       "account": account or PLAYER.address, "productId": sku, "quantity": quantity,
                       "stage": stage, "timestamp": t}).encode()
    headers = {"Content-Type": "application/json", "X-V8-Event-Id": eid, "X-V8-Timestamp": str(t),
               "X-V8-Signature": sig or sign_webhook(secret, t, body)}
    return client.post("/api/v8/webhook", content=body, headers=headers), eid


# ───────────────────────────────────────────── 픽스처


@pytest.fixture
def fake_sales():
    from app.v8_client import set_v8_sales_client

    f = FakeSales()
    set_v8_sales_client(f)
    yield f
    set_v8_sales_client(None)


@pytest.fixture
def v8_config(monkeypatch):
    from app.config import config

    monkeypatch.setattr(config, "v8_payment_enabled", True)
    monkeypatch.setattr(config, "v8_verses", {VERSE: [PLANET]})
    monkeypatch.setattr(config, "v8_game_token_signer", SIGNER.address)
    monkeypatch.setattr(config, "v8_webhook_secret", SECRET)
    monkeypatch.setattr(config, "v8_allowed_stages", ["PROD"])
    monkeypatch.setattr(config, "stage", "internal")
    return config


@pytest.fixture
def client(db_session, v8_config, fake_sales):
    from app.dependencies import session as app_session
    from main import app

    app.dependency_overrides[app_session] = lambda: db_session
    try:
        with patch("app.api.purchase.send_to_worker", return_value="task-1") as send:
            c = TestClient(app)
            c.send_mock = send
            yield c
    finally:
        app.dependency_overrides.pop(app_session, None)


def make_product(db_session, *, sku="g_pkg_v8test01", usd=2.99, vx=299, ptype=ProductType.IAP, mileage=48, **limits):
    p = Product(name=sku, google_sku=sku, apple_sku=sku + "_a", apple_sku_k=sku + "_k", product_type=ptype,
                active=True, size=ProductAssetUISize.ONE_BY_ONE, path=f"test/{sku}.png", l10n_key=sku.upper(),
                mileage=mileage, **limits)
    db_session.add(p)
    db_session.flush()
    if usd is not None:
        db_session.add(Price(product_id=p.id, store=Store.GOOGLE, currency="USD", price=usd, active=True))
    if vx is not None:
        db_session.add(Price(product_id=p.id, store=Store.V8, currency="VX", price=vx, active=True))
    db_session.commit()
    return p


def intent(client, product, token=None, **over):
    body = {"productId": product.id, "agentAddress": AGENT, "avatarAddress": AVATAR, "planetId": PLANET}
    body.update(over)
    return client.post("/api/v8/intent", json=body, headers={"X-V8-Auth": token or game_token()})


# ───────────────────────────────────────────── 단위(DB 없음)


class TestUnits:
    def test_token_ok_and_rejections(self):
        tok = game_token()
        cred = verify_game_token(tok, SIGNER.address, [VERSE])
        assert cred.account == PLAYER.address.lower() and cred.verse == VERSE
        for bad, why in [
            (game_token(signer=Account.create()), "untrusted signer"),
            (game_token(exp=int(time.time()) - 1), "expired"),
            (game_token(verse="other"), "verse not allowed"),
            (game_token(raw_msg=True), "raw-json"),
            (game_token(extra={"typ": "payment-callback"}), "another purpose"),
            (game_token(extra={"purchaseId": 1}), "another purpose"),
            (game_token(extra={"aud": "9c-portal-pledge"}), "audience"),
            ("not-base64!!", ""),
        ]:
            with pytest.raises(V8AuthError) as e:
                verify_game_token(bad, SIGNER.address, [VERSE])
            assert why in str(e.value)
        # 목적 표시 토큰(aud=9c-iap)은 받는다
        assert verify_game_token(game_token(extra={"aud": "9c-iap"}), SIGNER.address, [VERSE]).verse == VERSE

    def test_webhook_signature_is_g2sync_format(self):
        body = b'{"a":1}'
        sig = sign_webhook("s", 1700000000, body)
        assert verify_webhook_signature("s", "1700000000", sig, body)
        assert not verify_webhook_signature("s", "1700000001", sig, body)
        assert not verify_webhook_signature("t", "1700000000", sig, body)
        assert not verify_webhook_signature("", "1700000000", sig, body)

    def test_candidate_sales_order_and_exclusion(self):
        f = FakeSales()
        t0 = datetime.now(timezone.utc)
        a = f.add("sku", 299, created=t0 + timedelta(seconds=5))
        b = f.add("sku", 299, created=t0 + timedelta(seconds=1))
        f.add("other", 299, created=t0)
        f.add("sku", 299, account="0x" + "3" * 40, created=t0)
        f.add("sku", 299, created=t0 - timedelta(hours=1))  # 주문 전 판매
        c = find_candidate_sales(f.sales, account=PLAYER.address, sku="sku", not_before=t0, used_sale_ids={b})
        assert [str(s["id"]) for s in c] == [a]

    def test_validate_sale(self):
        f = FakeSales()
        f.add("sku", 299)
        s = f.sales[0]
        assert validate_v8_sale(s, account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"]) == (True, "")
        assert not validate_v8_sale(s, account=PLAYER.address, sku="sku", expected_amount_vx=300, allowed_stages=["PROD"])[0]
        assert not validate_v8_sale(s, account=PLAYER.address, sku="x", expected_amount_vx=299, allowed_stages=["PROD"])[0]
        assert not validate_v8_sale(s, account=AGENT, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"])[0]
        assert not validate_v8_sale(dict(s, stage="PREVIEW"), account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"])[0]
        assert not validate_v8_sale(dict(s, refundedAt="2026-01-01T00:00:00Z"), account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"])[0]
        assert not validate_v8_sale(dict(s, quantity=2), account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"])[0]

    def test_vx_price_rule(self):
        assert vx_price_from_usd(2.99) == 299
        assert vx_price_from_usd(49.99) == 4999
        assert vx_price_from_usd(0.5) == 50


# ───────────────────────────────────────────── 통합(DB)


class TestV8Flow:
    def test_happy_path(self, client, db_session, fake_sales):
        p = make_product(db_session)
        r = intent(client, p)
        assert r.status_code == 200, r.text
        order_id = r.json()["orderId"]
        assert r.json()["status"] == "PENDING" and r.json()["priceVx"] == 299 and r.json()["currency"] == "VX"

        sale_id = fake_sales.add(p.google_sku, 299)
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 200, w.text
        assert w.json()["result"] == "delivered"
        client.send_mock.assert_called_once()

        receipt = db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sale_id}"))
        assert receipt.store == Store.V8_TEST and receipt.status == ReceiptStatus.VALID
        assert receipt.package_name == "com.planetariumlabs.ninechroniclesv8"
        assert receipt.data["currency"] == "VX" and receipt.data["amount"] == 299
        assert receipt.agent_addr == AGENT and receipt.avatar_addr == AVATAR
        assert receipt.mileage_change == 48  # 스트라이프와 같이 마일리지 적립
        assert db_session.scalar(select(Mileage).where(Mileage.agent_addr == AGENT)).mileage == 48

        g = client.get(f"/api/v8/orders/{order_id}", headers={"X-V8-Auth": game_token()})
        assert g.json()["status"] == "DELIVERED" and g.json()["delivered"] is True
        assert g.json()["receipt"]["status"] == "VALID"
        # 다른 계정은 남의 주문을 못 본다
        other = Account.create()
        assert client.get(f"/api/v8/orders/{order_id}", headers={"X-V8-Auth": game_token(account=other.address)}).status_code == 404

    def test_duplicate_event_delivers_once(self, client, db_session, fake_sales):
        p = make_product(db_session)
        intent(client, p)
        fake_sales.add(p.google_sku, 299)
        w1, eid = webhook_request(client, sku=p.google_sku)
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w1.json()["result"] == "delivered"
        assert w2.status_code == 200 and w2.json()["duplicate"] is True
        client.send_mock.assert_called_once()
        assert db_session.scalar(select(V8Event).where(V8Event.event_id == eid)).result == "delivered"

    def test_signature_and_timestamp_rejected(self, client, db_session, fake_sales):
        p = make_product(db_session)
        assert webhook_request(client, sku=p.google_sku, secret="wrong")[0].status_code == 401
        assert webhook_request(client, sku=p.google_sku, ts=int(time.time()) - 301)[0].status_code == 401
        assert webhook_request(client, sku=p.google_sku, ts=int(time.time()) + 301)[0].status_code == 401
        # eventId 머리글·본문 불일치
        t = int(time.time())
        body = json.dumps({"eventId": "a", "eventType": "vx_shop.purchase", "verseId": VERSE, "account": PLAYER.address,
                           "productId": p.google_sku, "quantity": 1, "stage": "PROD", "timestamp": t}).encode()
        r = client.post("/api/v8/webhook", content=body, headers={"X-V8-Event-Id": "b", "X-V8-Timestamp": str(t),
                                                                   "X-V8-Signature": sign_webhook(SECRET, t, body)})
        assert r.status_code == 400
        client.send_mock.assert_not_called()

    def test_payment_without_order_is_refunded(self, client, db_session, fake_sales):
        p = make_product(db_session)
        sale_id = fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 200 and w.json()["result"] == "no_order_refunded"
        assert fake_sales.refunds == [sale_id]
        client.send_mock.assert_not_called()
        assert db_session.scalar(select(Receipt).where(Receipt.store == Store.V8_TEST)) is None

    def test_limit_exceeded_at_webhook_is_refunded(self, client, db_session, fake_sales):
        p = make_product(db_session, account_limit=1)
        intent(client, p)
        # 결제 창이 열린 사이 다른 경로(앱)에서 이미 산 경우
        db_session.add(Receipt(store=Store.GOOGLE, package_name="x", data={}, agent_addr=AGENT, avatar_addr=AVATAR,
                               order_id="GPA.1", purchased_at=datetime.now(timezone.utc), product_id=p.id,
                               planet_id=PLANET.encode(), status=ReceiptStatus.VALID))
        db_session.commit()
        sale_id = fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "rejected_refunded", w.text
        assert fake_sales.refunds == [sale_id]
        order = db_session.scalar(select(V8Order).where(V8Order.sale_id == sale_id))
        assert order.status == V8OrderStatus.REFUNDED
        receipt = db_session.get(Receipt, order.receipt_id)
        assert receipt.status == ReceiptStatus.PURCHASE_LIMIT_EXCEED
        client.send_mock.assert_not_called()

    def test_amount_mismatch_is_invalid_and_refunded(self, client, db_session, fake_sales):
        p = make_product(db_session)
        intent(client, p)
        sale_id = fake_sales.add(p.google_sku, 199)  # V8 등록 가격이 IAP 가격표와 다르다
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "rejected_refunded"
        receipt = db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sale_id}"))
        assert receipt.status == ReceiptStatus.INVALID and "Amount mismatch" in (receipt.msg or "")
        client.send_mock.assert_not_called()

    def test_refund_failure_is_recorded(self, client, db_session, fake_sales):
        p = make_product(db_session)
        intent(client, p)
        fake_sales.add(p.google_sku, 199)
        fake_sales.fail_refund = True
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "rejected_refund_failed"
        order = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert order.status == V8OrderStatus.REFUND_FAILED

    def test_preview_stage(self, client, db_session, fake_sales, v8_config, monkeypatch):
        p = make_product(db_session)
        intent(client, p)
        fake_sales.add(p.google_sku, 299, stage="PREVIEW")
        w, _ = webhook_request(client, sku=p.google_sku, stage="PREVIEW")
        assert w.json()["result"] == "stage_ignored"  # 메인넷 설정(PROD 만)
        client.send_mock.assert_not_called()
        monkeypatch.setattr(v8_config, "v8_allowed_stages", ["PROD", "PREVIEW"])  # 인터널 설정
        w, _ = webhook_request(client, sku=p.google_sku, stage="PREVIEW")
        assert w.json()["result"] == "delivered"

    def test_sale_not_visible_yet_then_retry(self, client, db_session, fake_sales):
        p = make_product(db_session)
        intent(client, p)
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503 and w.json()["result"] == "sale_not_visible"
        fake_sales.fail_list = True
        assert webhook_request(client, sku=p.google_sku, event_id=eid)[0].status_code == 503
        fake_sales.fail_list = False
        fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku, event_id=eid)  # V8 재시도
        assert w.status_code == 200 and w.json()["result"] == "delivered"

    def test_two_payments_one_order(self, client, db_session, fake_sales):
        p = make_product(db_session)
        intent(client, p)
        s1 = fake_sales.add(p.google_sku, 299)
        assert webhook_request(client, sku=p.google_sku)[0].json()["result"] == "delivered"
        s2 = fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "no_order_refunded"  # 같은 상품 대기 주문 1개 규칙 → 두 번째 결제는 환불
        assert fake_sales.refunds == [s2] and s1 != s2


class TestIntent:
    def test_auth_and_switches(self, client, db_session, v8_config, monkeypatch):
        p = make_product(db_session)
        assert intent(client, p, token=game_token(signer=Account.create())).status_code == 401
        assert intent(client, p, token=game_token(verse="nope")).status_code == 401
        assert intent(client, p, planetId="0x100000000001").status_code == 400  # verse 에 허용 안 된 플래닛
        monkeypatch.setattr(v8_config, "v8_payment_enabled", False)
        assert intent(client, p).status_code == 503

    def test_no_v8_price(self, client, db_session):
        p = make_product(db_session, sku="g_pkg_novx", vx=None)
        r = intent(client, p)
        assert r.status_code == 400 and r.json()["detail"]["code"] == "NO_V8_PRICE"

    def test_one_pending_per_product_and_cancel(self, client, db_session):
        p = make_product(db_session)
        first = intent(client, p).json()["orderId"]
        r = intent(client, p)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "PENDING_EXISTS"
        c = client.post(f"/api/v8/orders/{first}/cancel", headers={"X-V8-Auth": game_token()})
        assert c.json()["status"] == "CANCELED"
        assert intent(client, p).status_code == 200

    def test_limit_at_intent(self, client, db_session):
        p = make_product(db_session, account_limit=1)
        db_session.add(Receipt(store=Store.GOOGLE, package_name="x", data={}, agent_addr=AGENT, avatar_addr=AVATAR,
                               order_id="GPA.2", purchased_at=datetime.now(timezone.utc), product_id=p.id,
                               planet_id=PLANET.encode(), status=ReceiptStatus.VALID))
        db_session.commit()
        r = intent(client, p)
        assert r.status_code == 400 and r.json()["detail"]["code"] == "LIMIT"

    def test_free_product_delivered_at_intent(self, client, db_session):
        p = make_product(db_session, sku="g_pkg_v8free", usd=None, vx=None, ptype=ProductType.FREE, mileage=0, daily_limit=1)
        r = intent(client, p)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "DELIVERED" and r.json()["delivered"] is True
        receipt = db_session.scalar(select(Receipt).where(Receipt.product_id == p.id))
        assert receipt.store == Store.V8_TEST and receipt.status == ReceiptStatus.VALID
        client.send_mock.assert_called_once()
        r2 = intent(client, p)  # 하루 1회
        assert r2.status_code == 400 and r2.json()["detail"]["code"] == "REJECTED"


class TestWebPriceRowRegression:
    def test_web_validation_ignores_vx_row(self, db_session, v8_config):
        """VX 행이 USD 행보다 먼저 있어도 WEB(스트라이프) 금액 대조는 USD 를 쓴다."""
        from app.api.purchase import request_product
        from shared.enums import PackageName, PlanetID
        from shared.schemas.receipt import ReceiptSchema

        p = Product(name="w", google_sku="g_pkg_webvx", apple_sku="a", apple_sku_k="k", product_type=ProductType.IAP,
                    active=True, size=ProductAssetUISize.ONE_BY_ONE, path="t.png", l10n_key="W", mileage=0)
        db_session.add(p)
        db_session.flush()
        db_session.add(Price(product_id=p.id, store=Store.V8, currency="VX", price=1299, active=True))
        db_session.flush()
        db_session.add(Price(product_id=p.id, store=Store.GOOGLE, currency="USD", price=12.99, active=True))
        db_session.commit()
        captured = {}

        def fake_validate_web(**kw):
            captured.update(kw)
            return False, "stop here", None

        rs = ReceiptSchema(data={"Store": "WebPayment", "orderId": "pi_vx", "productId": p.id, "purchaseTime": 1},
                           store=Store.WEB_TEST, agentAddress=AGENT, avatarAddress=AVATAR, planetId=PlanetID.ODIN_INTERNAL.value.decode())
        with patch("app.api.purchase.validate_web", side_effect=fake_validate_web):
            with pytest.raises(ValueError):
                request_product(rs, x_iap_packagename=PackageName.NINE_CHRONICLES_WEB, sess=db_session)
        assert captured["expected_amount_cents"] == 1299  # USD 12.99 → 1299 센트 (VX 1299 를 달러로 읽으면 129900)


class TestPriceSync:
    def test_sync_dry_run_and_apply(self, client, db_session):
        from app.utils import verify_token
        from main import app

        p = make_product(db_session, sku="g_pkg_sync", usd=12.99, vx=None)
        app.dependency_overrides[verify_token] = lambda: None
        try:
            h = {"Authorization": "Bearer x"}
            r = client.post("/api/admin/prices/v8/sync?dry_run=true", headers=h)
            row = next(x for x in r.json()["rows"] if x["product_id"] == p.id)
            assert row == {"product_id": p.id, "sku": "g_pkg_sync", "usd": 12.99, "vx": 1299, "action": "create"}
            assert db_session.scalar(select(Price).where(Price.product_id == p.id, Price.store == Store.V8)) is None
            r = client.post("/api/admin/prices/v8/sync?dry_run=false", headers=h)
            vx = db_session.scalar(select(Price).where(Price.product_id == p.id, Price.store == Store.V8))
            assert vx.currency == "VX" and int(vx.price) == 1299
        finally:
            app.dependency_overrides.pop(verify_token, None)


class TestSpendAmountIgnoresVxRow:
    def test_v8_receipt_counts_as_usd(self, db_session, v8_config):
        """지출 금액 판정(포탈 보상)은 VX 정수를 달러로 더하지 않는다 — VX 결제도 같은 상품 USD 행으로 센다."""
        from decimal import Decimal

        from app.api import admin

        p = Product(name="s", google_sku="g_pkg_spendvx", apple_sku="a", apple_sku_k="k", product_type=ProductType.IAP,
                    active=True, size=ProductAssetUISize.ONE_BY_ONE, path="t.png", l10n_key="S", mileage=0)
        db_session.add(p)
        db_session.flush()
        db_session.add(Price(product_id=p.id, store=Store.V8, currency="VX", price=999, active=True))
        db_session.flush()
        db_session.add(Price(product_id=p.id, store=Store.GOOGLE, currency="USD", price=9.99, active=True))
        now = datetime.now(timezone.utc)
        db_session.add(Receipt(store=Store.V8_TEST, package_name="com.planetariumlabs.ninechroniclesv8", data={},
                               agent_addr=AGENT, avatar_addr=AVATAR, order_id=f"v8:{VERSE}:1", purchased_at=now,
                               product_id=p.id, planet_id=PLANET.encode(), status=ReceiptStatus.VALID))
        db_session.commit()
        r = admin.check_non_pass_purchase_amount(agent_address=AGENT, avatar_address=None, year=now.year, month=now.month,
                                                 amount_threshold=Decimal("100"), planet_id=None, sess=db_session)
        assert r.purchase_count == 1
        assert r.total_amount == Decimal("9.99")
