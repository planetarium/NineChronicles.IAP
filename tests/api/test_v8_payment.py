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
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from shared.enums import ProductAssetUISize, ProductType, ReceiptStatus, Store, V8OrderStatus
from shared.models.mileage import Mileage
from shared.models.product import Category, Price, Product
from shared.models.receipt import Receipt
from shared.models.v8 import V8Event, V8Order
from shared.utils.address import derive_avatar_address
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


def _key_address(private_key) -> str:
    """secp256k1 공개키 → 9c 주소(keccak256 하위 20바이트, 0x+소문자) — app/requester_auth.public_key_to_address 와 같은 계산."""
    from app.requester_auth import public_key_to_address

    return public_key_to_address(private_key.public_key())


def requester_token(private_key, *, iat=None, lifetime=3600) -> str:
    """요청자 증명(app/requester_auth.py) — Unity `ArenaServiceManager.CreateJwt` 모양의 ES256K 유저 토큰. Authorization 값."""
    now = int(time.time()) if iat is None else iat
    payload = {"sub": private_key.public_key().public_bytes(Encoding.X962, PublicFormat.CompressedPoint).hex(),
               "iat": now, "exp": now + lifetime, "aud": "iap"}
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode()
    sig = private_key.sign(payload_bytes, ec.ECDSA(hashes.SHA256()))
    enc = base64.urlsafe_b64encode
    header = enc(json.dumps({"alg": "ES256K", "typ": "JWT"}).encode())
    return "Bearer " + b".".join([header, enc(payload_bytes), enc(sig)]).decode().replace("=", "")


# agent 는 실제 키의 주소 — intent 의 요청자 증명(무료·마일리지는 늘 강제)을 이 키로 서명한다.
AGENT_KEY = ec.generate_private_key(ec.SECP256K1())
AGENT = _key_address(AGENT_KEY)
# avatar 는 agent 에서 유도된 주소여야 한다(무료 상품 경로가 유도 불일치를 거절 — IAP#512, intent 는 유료도 강제).
AVATAR = derive_avatar_address(AGENT, 0)
AVATAR_2 = derive_avatar_address(AGENT, 1)  # 같은 agent 의 다른 아바타(슬롯 1)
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
        self.list_calls: list = []
        self.get_calls: list[str] = []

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
        if kw.get("client_reference"):
            # V8 판매 조회 API 는 clientReference 를 최상위가 아니라 외부 전달 기록(알림 본문) 안에 담아 준다
            self.sales[-1]["externalDelivery"] = {
                "status": "failed", "attemptCount": 5,
                "requestPayload": {"purchaseId": int(sid), "clientReference": kw["client_reference"]},
            }
        return sid

    def list_sales(self, verse_id, not_before=None):
        if self.fail_list:
            raise RuntimeError("V8 down")
        self.list_calls.append(not_before)
        return [dict(x) for x in self.sales]

    def get_sale(self, verse_id, sale_id):
        self.get_calls.append(str(sale_id))
        return next((dict(x) for x in self.sales if str(x["id"]) == str(sale_id)), None)

    def refund_sale(self, verse_id, sale_id):
        if self.fail_refund:
            return False, "500 boom"
        self.refunds.append(str(sale_id))
        for x in self.sales:  # V8 은 환불하면 refundedAt·status 를 바꾼다
            if str(x["id"]) == str(sale_id):
                x["refundedAt"] = datetime.now(timezone.utc).isoformat()
                x["status"] = "refunded"
        return True, ""


def game_token(account=None, verse=VERSE, exp=None, signer=SIGNER, extra=None, raw_msg=False) -> str:
    payload = {"verse": verse, "account": (account or PLAYER.address), "sub": None, "follow": False,
               "exp": exp if exp is not None else int(time.time()) + 3600}
    payload.update(extra or {})
    js = json.dumps(payload)
    msg = js if raw_msg else base64.urlsafe_b64encode(js.encode()).decode().rstrip("=")
    sig = signer.sign_message(encode_defunct(text=msg)).signature.hex()
    return base64.b64encode(json.dumps({"msg": msg, "signature": sig if sig.startswith("0x") else "0x" + sig}).encode()).decode()


def webhook_request(client, *, sku, account=None, stage="PROD", event_id=None, ts=None, secret=SECRET, quantity=1, sig=None,
                    extra=None):
    eid = event_id or str(uuid4())
    t = ts if ts is not None else int(time.time())
    payload = {"eventId": eid, "eventType": "vx_shop.purchase", "verseId": VERSE,
               "account": account or PLAYER.address, "productId": sku, "quantity": quantity,
               "stage": stage, "timestamp": t}
    payload.update(extra or {})  # g2-sync 참조값 PR 이후: purchaseId·clientReference
    body = json.dumps(payload).encode()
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
    # 정기 재처리가 방금 돈 것으로(health 의 재처리 지연 경보는 TestScheduledReprocessHealth 가 따로 본다)
    db_session.add(V8Event(event_id="v8:reprocess:heartbeat", verse_id="*", payload={}, result="reprocess_heartbeat",
                           processed_at=datetime.now(timezone.utc)))
    db_session.commit()
    try:
        # 무료·마일리지 상품은 지급 전에 노드로 아바타 소유를 확인한다(IAP#511) — 시험은 본인 소유로 답한다.
        with patch("app.api.purchase.send_to_worker", return_value="task-1") as send, \
                patch("app.api.purchase.verify_avatar_owner_of", return_value=None):
            c = TestClient(app)
            c.send_mock = send
            yield c
    finally:
        app.dependency_overrides.pop(app_session, None)


def shop_category(db_session, active=True) -> Category:
    """게임 상점 카탈로그(GET /api/product)에 실리려면 켜진 카테고리에 들어 있어야 한다(app/catalog.py)."""
    c = Category(name="V8Test" if active else "V8Off", order=1, active=active, l10n_key="V8TEST")
    db_session.add(c)
    db_session.flush()
    return c


def list_in_category(db_session, product, active=True) -> None:
    from shared.models.product import category_product_table

    cat = shop_category(db_session, active)
    db_session.execute(category_product_table.insert().values(category_id=cat.id, product_id=product.id))
    db_session.flush()


def make_product(db_session, *, sku="g_pkg_v8test01", usd=2.99, vx=299, ptype=ProductType.IAP, mileage=48,
                 listed=True, **limits):
    p = Product(name=sku, google_sku=sku, apple_sku=sku + "_a", apple_sku_k=sku + "_k", product_type=ptype,
                active=True, size=ProductAssetUISize.ONE_BY_ONE, path=f"test/{sku}.png", l10n_key=sku.upper(),
                mileage=mileage, **limits)
    db_session.add(p)
    db_session.flush()
    if listed:
        list_in_category(db_session, p)
    if usd is not None:
        db_session.add(Price(product_id=p.id, store=Store.GOOGLE, currency="USD", price=usd, active=True))
    if vx is not None:
        db_session.add(Price(product_id=p.id, store=Store.V8, currency="VX", price=vx, active=True))
    db_session.commit()
    return p


_AUTO = object()


def iap_skus(db_session, *skus) -> None:
    """알림 미도착·주문 없는 판매 시험용 — 그 SKU 가 IAP 상품이어야 환불 대상이다(IAP 상품이 아닌 판매는 보고만, NOT_IAP_SKU)."""
    for sku in skus:
        make_product(db_session, sku=sku, usd=None, vx=None, listed=False)


def intent(client, product, token=None, auth=_AUTO, **over):
    """주문. `auth` 기본은 AGENT 키의 요청자 증명(새 웹 클라이언트처럼), None 이면 안 붙임, 문자열이면 그 Authorization 값."""
    body = {"productId": product.id, "agentAddress": AGENT, "avatarAddress": AVATAR, "planetId": PLANET}
    body.update(over)
    headers = {"X-V8-Auth": token or game_token()}
    if auth is _AUTO:
        auth = requester_token(AGENT_KEY)
    if auth:
        headers["Authorization"] = auth
    return client.post("/api/v8/intent", json=body, headers=headers)


# ───────────────────────────────────────────── 단위(DB 없음)


class TestUnits:
    def test_sale_client_reference(self):
        from shared.utils.v8 import sale_client_reference

        assert sale_client_reference({"externalDelivery": {"requestPayload": {"clientReference": "abc"}}}) == "abc"
        assert sale_client_reference({"clientReference": "top", "externalDelivery": {"requestPayload": {"clientReference": "x"}}}) == "top"
        assert sale_client_reference({"externalDelivery": {"requestPayload": {"clientReference": None}}}) is None
        assert sale_client_reference({"externalDelivery": {"requestPayload": {"clientReference": 5}}}) is None
        assert sale_client_reference({"externalDelivery": None}) is None
        assert sale_client_reference({}) is None
        assert sale_client_reference({"externalDelivery": "oops"}) is None
        assert sale_client_reference({"externalDelivery": {"requestPayload": "oops"}}) is None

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
        assert not verify_webhook_signature("s", "1700000000", "서명", body)  # 비ASCII → 불일치(예외 아님)

    def test_candidate_sales_order_and_exclusion(self):
        f = FakeSales()
        t0 = datetime.now(timezone.utc)
        a = f.add("sku", 299, created=t0 + timedelta(seconds=5))
        b = f.add("sku", 299, created=t0 + timedelta(seconds=1))
        f.add("other", 299, created=t0)
        f.add("sku", 299, account="0x" + "3" * 40, created=t0)
        f.add("sku", 299, created=t0 - timedelta(hours=1))  # 주문 전 판매
        c = find_candidate_sales(f.sales, account=PLAYER.address, sku="sku", stage="PROD", not_before=t0, used_sale_ids={b})
        assert [str(s["id"]) for s in c] == [a]
        # 스테이지가 다른 판매·스테이지 없는 판매는 후보가 아니다
        assert find_candidate_sales(f.sales, account=PLAYER.address, sku="sku", stage="PREVIEW", not_before=t0, used_sale_ids=set()) == []
        f.sales[0]["stage"] = None
        assert [str(s["id"]) for s in find_candidate_sales(f.sales, account=PLAYER.address, sku="sku", stage="PROD", not_before=t0, used_sale_ids={b})] == []

    def test_validate_sale(self):
        f = FakeSales()
        f.add("sku", 299)
        s = f.sales[0]
        assert validate_v8_sale(s, account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False) == (True, "")
        assert not validate_v8_sale(s, account=PLAYER.address, sku="sku", expected_amount_vx=300, allowed_stages=["PROD"], mainnet=False)[0]
        assert not validate_v8_sale(s, account=PLAYER.address, sku="x", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False)[0]
        assert not validate_v8_sale(s, account=AGENT, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False)[0]
        assert not validate_v8_sale(dict(s, stage="PREVIEW"), account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False)[0]
        assert not validate_v8_sale(dict(s, refundedAt="2026-01-01T00:00:00Z"), account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False)[0]
        assert not validate_v8_sale(dict(s, quantity=2), account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False)[0]
        assert not validate_v8_sale(dict(s, stage=None), account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False)[0]

    def test_validate_sale_mainnet_rejects_preview_whatever_config(self):
        """메인넷(PROD_STAGES)은 설정에 PREVIEW 가 있어도 PREVIEW 판매를 거절한다(VX 차감 없는 시험 판매). 인터널은 지금과 같다."""
        f = FakeSales()
        f.add("sku", 299, stage="PREVIEW")
        s = f.sales[0]
        kw = dict(account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD", "PREVIEW"])
        assert validate_v8_sale(s, mainnet=True, **kw) == (False, "Stage PREVIEW not allowed on mainnet")
        assert validate_v8_sale(s, mainnet=False, **kw) == (True, "")
        assert validate_v8_sale(dict(s, stage="PROD"), mainnet=True, **kw) == (True, "")

    def test_validate_sale_unit_price_must_be_integral(self):
        """단가가 정수가 아니면 반올림하지 않고 거절 — 298.6 이 299 로 통과하면 덜 낸 결제가 지급된다."""
        f = FakeSales()
        f.add("sku", 299)
        s = f.sales[0]
        kw = dict(account=PLAYER.address, sku="sku", expected_amount_vx=299, allowed_stages=["PROD"], mainnet=False)
        for ok in (299, 299.0, "299", "299.00"):
            assert validate_v8_sale(dict(s, unitPrice=ok), **kw) == (True, ""), ok
        for bad in (298.6, 299.4, "299.5", "abc", None, True, float("nan"), float("inf")):
            r = validate_v8_sale(dict(s, unitPrice=bad), **kw)
            assert r[0] is False and r[1].startswith("Invalid unitPrice"), (bad, r)

    def test_sale_stages_config(self, monkeypatch):
        """config.v8_sale_stages — 메인넷이면 설정과 무관하게 PROD 만, 그 밖은 설정 그대로(대문자)."""
        from app.config import config

        monkeypatch.setattr(config, "v8_allowed_stages", ["prod", "PREVIEW"])
        monkeypatch.setattr(config, "stage", "internal")
        assert config.v8_sale_stages == {"PROD", "PREVIEW"}
        for prod in ("mainnet", "production"):
            monkeypatch.setattr(config, "stage", prod)
            assert config.v8_sale_stages == {"PROD"}
        monkeypatch.setattr(config, "v8_allowed_stages", ["PREVIEW"])
        assert config.v8_sale_stages == set()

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

    def test_preview_stage_ignored_on_mainnet_even_if_configured(self, client, db_session, fake_sales, v8_config, monkeypatch,
                                                                 admin_headers):
        """메인넷 stage + 설정에 PREVIEW 포함 → PREVIEW 알림은 지급 없이 무시, 재처리도 PREVIEW 판매를 건드리지 않는다."""
        p = make_product(db_session)
        intent(client, p)
        monkeypatch.setattr(v8_config, "stage", "mainnet")
        monkeypatch.setattr(v8_config, "v8_allowed_stages", ["PROD", "PREVIEW"])  # 설정 실수
        fake_sales.add(p.google_sku, 299, stage="PREVIEW", created=datetime.now(timezone.utc) - timedelta(hours=1))
        w, _ = webhook_request(client, sku=p.google_sku, stage="PREVIEW")
        assert w.json()["result"] == "stage_ignored"
        client.send_mock.assert_not_called()
        assert fake_sales.list_calls == []  # 판매 조회조차 하지 않는다
        dry = _reprocess(client, admin_headers, dry_run=True)
        assert not [a for a in dry["actions"] if a.get("saleId")], dry
        assert fake_sales.refunds == []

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

    def test_pass_limit_at_intent_is_per_avatar(self, client, db_session):
        """시즌패스는 지급(use_avatar=True)과 같이 아바타 기준 — 같은 계정 다른 아바타는 허용, 같은 아바타는 거절."""
        p = make_product(db_session, sku="g_pkg_couragepass_v8t", account_limit=1)
        db_session.add(Receipt(store=Store.GOOGLE, package_name="x", data={}, agent_addr=AGENT, avatar_addr=AVATAR,
                               order_id="GPA.pass1", purchased_at=datetime.now(timezone.utc), product_id=p.id,
                               planet_id=PLANET.encode(), status=ReceiptStatus.VALID))
        db_session.commit()
        r = intent(client, p)
        assert r.status_code == 400 and r.json()["detail"]["code"] == "LIMIT", r.text
        other_avatar = AVATAR_2
        r = intent(client, p, avatarAddress=other_avatar)
        assert r.status_code == 200, r.text
        # 그 아바타 주문이 결제 중(PAID)이면 같은 아바타 두 번째는 거절
        order = db_session.scalar(select(V8Order).where(V8Order.avatar_addr == other_avatar))
        order.status = V8OrderStatus.PAID
        db_session.commit()
        r = intent(client, p, avatarAddress=other_avatar)
        assert r.status_code == 400 and r.json()["detail"]["code"] == "LIMIT", r.text

    def test_non_pass_limit_at_intent_stays_per_agent(self, client, db_session):
        p = make_product(db_session, sku="g_pkg_v8acct", account_limit=1)
        db_session.add(Receipt(store=Store.GOOGLE, package_name="x", data={}, agent_addr=AGENT, avatar_addr=AVATAR,
                               order_id="GPA.acct1", purchased_at=datetime.now(timezone.utc), product_id=p.id,
                               planet_id=PLANET.encode(), status=ReceiptStatus.VALID))
        db_session.commit()
        r = intent(client, p, avatarAddress=AVATAR_2)  # 다른 아바타여도 같은 계정이면 거절
        assert r.status_code == 400 and r.json()["detail"]["code"] == "LIMIT", r.text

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



# ───────────────────────────────────────────── 코드 리뷰(11/30) 재현 → 회귀 시험


def _public_v8_body(product_id, sale_id, order_id, store):
    return {"store": int(store), "agentAddress": AGENT, "avatarAddress": AVATAR, "planetId": PLANET,
            "data": json.dumps({"Store": "V8Payment", "orderId": order_id, "productId": product_id, "saleId": sale_id,
                                "verseId": VERSE, "v8Account": PLAYER.address, "purchaseTime": int(time.time())})}


class TestReviewRegressions:
    def test_A_delivery_error_then_retry_delivers_once(self, client, db_session, fake_sales):
        """🔴2: 주문을 PAID 로 커밋한 뒤 지급 메시지 발행이 일시 실패(503) → 같은 eventId 재시도가 이어서 지급(환불 없음)."""
        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        client.send_mock.side_effect = RuntimeError("broker down")
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503 and w.json()["result"] == "delivery_error"
        client.send_mock.side_effect = None
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.status_code == 200 and w2.json()["result"] == "delivered", w2.text
        assert fake_sales.refunds == []
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sid}"))
        assert o.status == V8OrderStatus.DELIVERED and r.status == ReceiptStatus.VALID
        assert db_session.scalar(select(func.count(Receipt.id)).where(Receipt.order_id == f"v8:{VERSE}:{sid}")) == 1
        assert client.send_mock.call_count == 2  # 실패 1 + 재발행 1(같은 영수증 uuid)
        assert client.send_mock.call_args_list[0] == client.send_mock.call_args_list[1]

    def test_B_sales_lookup_failure_then_retry(self, client, db_session, fake_sales):
        """판매 조회는 웹훅마다 잠금 밖에서 한 번 — 실패하면 DB 를 건드리지 않고 503, 재시도에 지급."""
        p = make_product(db_session)
        intent(client, p)
        fake_sales.add(p.google_sku, 299)
        orig = fake_sales.list_sales
        calls = {"n": 0}

        def flaky(v, not_before=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("V8 blip")
            return orig(v, not_before)

        fake_sales.list_sales = flaky
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.json()["result"] == "delivered"
        assert calls["n"] == 2 and client.send_mock.call_count == 1 and fake_sales.refunds == []

    def test_C_public_request_rejects_v8(self, client, db_session, fake_sales):
        """🔴1: 공개 /purchase/request 는 store=V8·V8_TEST 를 받지 않는다(판매 1건 무제한 지급·가로채기 차단)."""
        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299)
        for i, store in enumerate((Store.V8_TEST, Store.V8, Store.V8_TEST)):
            r = client.post("/api/purchase/request", json=_public_v8_body(p.id, sid, f"anything-{i}", store),
                            headers={"X-IAP-PackageName": "com.planetariumlabs.ninechroniclesv8"})
            assert r.status_code == 400, r.text
        r = client.post("/api/purchase/retry", json={"store": int(Store.V8_TEST), "data": json.dumps({"Store": "V8Payment", "orderId": f"v8:{VERSE}:{sid}"})},
                        headers={"X-IAP-PackageName": "com.planetariumlabs.ninechroniclesv8"})
        assert r.status_code == 400
        client.send_mock.assert_not_called()
        assert db_session.scalar(select(func.count(Receipt.id)).where(Receipt.store.in_((Store.V8, Store.V8_TEST)))) == 0
        intent(client, p)
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "delivered"

    def test_D_other_store_label_blocked(self, client, db_session, fake_sales):
        """🔴1: 지급된 판매를 다른 라벨(V8)로 — 공개 경로 400, 내부 경로도 배포 store 강제, DB 는 두 라벨 합쳐 유일."""
        from sqlalchemy.exc import IntegrityError

        from app.api.purchase import V8Delivery, _request_product
        from shared.enums import PackageName
        from shared.schemas.receipt import ReceiptSchema

        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        assert webhook_request(client, sku=p.google_sku)[0].json()["result"] == "delivered"
        key = f"v8:{VERSE}:{sid}"
        r = client.post("/api/purchase/request", json=_public_v8_body(p.id, sid, key, Store.V8),
                        headers={"X-IAP-PackageName": "com.planetariumlabs.ninechroniclesv8"})
        assert r.status_code == 400
        rs = ReceiptSchema(data={"Store": "V8Payment", "orderId": key, "productId": p.id, "purchaseTime": 1},
                           store=Store.V8, agentAddress=AGENT, avatarAddress=AVATAR, planetId=PLANET)
        with pytest.raises(ValueError):
            _request_product(rs, x_iap_packagename=PackageName.NINE_CHRONICLES_V8, sess=db_session,
                             v8=V8Delivery(verse_id=VERSE, sale_id=sid, v8_account=PLAYER.address, expected_amount_vx=299, sales=fake_sales.sales))
        db_session.add(Receipt(store=Store.V8, package_name="x", data={}, agent_addr=AGENT, avatar_addr=AVATAR, order_id=key,
                               purchased_at=datetime.now(timezone.utc), product_id=p.id, planet_id=PLANET.encode()))
        with pytest.raises(IntegrityError):
            db_session.commit()
        db_session.rollback()
        assert client.send_mock.call_count == 1

    def test_E_expired_order_still_matches(self, client, db_session, fake_sales):
        """🟢: 조회로 EXPIRED 가 찍힌 주문도 서명 시각 창 안에 온 결제면 붙여 지급(환불 아님)."""
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        o.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db_session.commit()
        assert client.get(f"/api/v8/orders/{oid}", headers={"X-V8-Auth": game_token()}).json()["status"] == "EXPIRED"
        fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "delivered" and fake_sales.refunds == []

    def test_stage_must_match(self, client, db_session, fake_sales, v8_config, monkeypatch):
        """🟡: PREVIEW 알림에 PROD 판매(또는 반대)를 붙이지 않는다."""
        monkeypatch.setattr(v8_config, "v8_allowed_stages", ["PROD", "PREVIEW"])
        p = make_product(db_session)
        intent(client, p)
        fake_sales.add(p.google_sku, 299, stage="PROD")
        w, _ = webhook_request(client, sku=p.google_sku, stage="PREVIEW")
        assert w.status_code == 503 and w.json()["result"] == "sale_not_visible"
        client.send_mock.assert_not_called()

    def test_amount_checked_against_order_price(self, client, db_session, fake_sales):
        """🟢: 주문 뒤 가격표가 바뀌어도 결제한(주문 시점) 금액으로 대조한다."""
        p = make_product(db_session)
        intent(client, p)
        vx = db_session.scalar(select(Price).where(Price.product_id == p.id, Price.store == Store.V8))
        vx.price = 399
        db_session.commit()
        fake_sales.add(p.google_sku, 299)
        assert webhook_request(client, sku=p.google_sku)[0].json()["result"] == "delivered"

    def test_refunded_sale_not_reused(self, client, db_session, fake_sales):
        """🟡: 주문 없는 결제로 환불한 판매는 다음 알림·주문에 다시 쓰지 않는다."""
        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299)
        assert webhook_request(client, sku=p.google_sku)[0].json()["result"] == "no_order_refunded"
        assert db_session.scalar(select(V8Event).where(V8Event.sale_id == sid)) is not None
        intent(client, p)
        w, _ = webhook_request(client, sku=p.google_sku)  # 새 판매가 아직 없다 → 환불한 판매를 붙이지 않고 대기
        assert w.status_code == 503 and fake_sales.refunds == [sid]
        client.send_mock.assert_not_called()

    def test_non_ascii_signature_is_401(self, client, db_session, fake_sales):
        p = make_product(db_session)
        t = int(time.time())
        body = json.dumps({"eventId": "x", "eventType": "vx_shop.purchase", "verseId": VERSE, "account": PLAYER.address,
                           "productId": p.google_sku, "quantity": 1, "stage": "PROD", "timestamp": t}).encode()
        r = client.post("/api/v8/webhook", content=body,
                        headers={"X-V8-Event-Id": "x", "X-V8-Timestamp": str(t), "X-V8-Signature": b"\xe9" * 64})  # latin-1 바이트(비ASCII)
        assert r.status_code == 401

    def test_intent_rejects_bad_avatar(self, client, db_session):
        p = make_product(db_session)
        assert intent(client, p, avatarAddress="0x1234").status_code == 400
        assert intent(client, p, agentAddress="0x" + "g" * 40).status_code == 400


# ───────────────────────────────────────────── 재리뷰(11/30) 회귀


def _admin(client):
    from app.utils import verify_token
    from main import app

    app.dependency_overrides[verify_token] = lambda: None
    return {"Authorization": "Bearer x"}


@pytest.fixture
def admin_headers(client):
    from app.utils import verify_token
    from main import app

    h = _admin(client)
    yield h
    app.dependency_overrides.pop(verify_token, None)


def _age_publish_mark(db_session, order_key, seconds):
    from app.api.purchase import V8_PUBLISH_MARK

    r = db_session.scalar(select(Receipt).where(Receipt.order_id == order_key))
    r.data = {**r.data, V8_PUBLISH_MARK: int(time.time()) - seconds}
    db_session.commit()


class TestReReviewRegressions:
    def test_F_publish_then_fail_then_retry_does_not_republish(self, client, db_session, fake_sales):
        """🔴 지급 메시지 발행은 됐는데 그 뒤(마일리지·커밋)에서 실패 → 재시도는 같은 uuid 를 또 발행하지 않는다.
        유예(120초) 안: 503 진행 중 → 지나면: 운영 확인(NEEDS_REVIEW). 환불도 하지 않는다(지급됐을 수 있다)."""
        import app.api.purchase as pm

        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        key = f"v8:{VERSE}:{sid}"
        orig = pm.upsert_mileage
        n = {"c": 0}

        def flaky(*a, **k):
            n["c"] += 1
            if n["c"] == 1:
                raise RuntimeError("db blip after publish")
            return orig(*a, **k)

        with patch.object(pm, "upsert_mileage", side_effect=flaky):
            w, eid = webhook_request(client, sku=p.google_sku)
            assert w.status_code == 503 and w.json()["result"] == "delivery_error"
            assert client.send_mock.call_count == 1
            w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
            assert w2.status_code == 503 and w2.json()["result"] == "delivery_in_progress", w2.text
            assert client.send_mock.call_count == 1
            _age_publish_mark(db_session, key, pm.V8_PUBLISH_GRACE_SECONDS + 5)
            w3, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w3.status_code == 200 and w3.json()["result"] == "needs_review", w3.text
        assert client.send_mock.call_count == 1 and fake_sales.refunds == []
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.NEEDS_REVIEW and o.receipt_id is not None
        # 다시 와도 그대로(발행·환불 없음)
        w4, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w4.json()["result"] == "needs_review" and client.send_mock.call_count == 1

    def test_publish_raised_keeps_mark_and_resumes(self, client, db_session, fake_sales):
        """발행 호출 자체가 예외 → 표시는 남기고 '발행 예외'를 더한다 → 재시도는 같은 영수증으로 다시 발행해 지급(환불 없음)."""
        from app.api.purchase import V8_PUBLISH_MARK, V8_PUBLISH_RAISED

        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        client.send_mock.side_effect = RuntimeError("broker down")
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sid}"))
        assert r.status == ReceiptStatus.VALIDATION_REQUEST
        assert r.data.get(V8_PUBLISH_MARK) and r.data.get(V8_PUBLISH_RAISED) is True
        client.send_mock.side_effect = None
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.json()["result"] == "delivered" and fake_sales.refunds == []
        db_session.expire_all()
        assert V8_PUBLISH_RAISED not in r.data and r.data.get(V8_PUBLISH_MARK)

    def test_G_refund_crash_then_retry_settles_by_refunded_at(self, client, db_session, fake_sales):
        """🟢 환불 HTTP 는 성공했는데 그 뒤 죽음 → 주문은 REFUND_REQUESTED 로 남고, 재시도는 판매의 refundedAt 을 보고
        다시 부르지 않고 REFUNDED 로 닫는다(잘못된 REFUND_FAILED 없음)."""
        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 199)  # 금액 불일치 → 거절·환불
        orig = fake_sales.refund_sale
        n = {"c": 0}

        def crash(v, s):
            n["c"] += 1
            res = orig(v, s)
            if n["c"] == 1:
                raise RuntimeError("process died after refund")
            return (False, "409 already refunded")

        fake_sales.refund_sale = crash
        with pytest.raises(RuntimeError):
            webhook_request(client, sku=p.google_sku)
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.REFUND_REQUESTED
        ev = db_session.scalar(select(V8Event).where(V8Event.sale_id == sid))
        assert ev is not None and ev.processed_at is None
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=ev.event_id)
        assert w2.status_code == 200 and w2.json()["result"] == "rejected_refunded", w2.text
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.REFUNDED and n["c"] == 1

    def test_refund_call_fails_but_sale_refunded_is_refunded(self, client, db_session, fake_sales):
        """환불 응답은 실패(예: 409)인데 V8 쪽 판매는 환불됨 → REFUNDED."""
        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 199)
        orig = fake_sales.refund_sale

        def refunded_but_409(v, s):
            orig(v, s)
            return False, "409 already refunded"

        fake_sales.refund_sale = refunded_but_409
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "rejected_refunded"
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.REFUNDED and fake_sales.refunds == [sid]

    def test_sales_lookup_uses_not_before_and_single_check(self, client, db_session, fake_sales):
        """🟡 판매 조회는 not_before(서명 시각 − 대조 창 − 60초)까지만 넘긴다. 재시도인데 붙인 판매가 목록에 없으면 단건 확인."""
        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        client.send_mock.side_effect = RuntimeError("broker down")
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503
        nb = fake_sales.list_calls[-1]
        assert nb is not None and nb < datetime.now(timezone.utc) - timedelta(seconds=60)
        client.send_mock.side_effect = None
        orig = fake_sales.list_sales
        fake_sales.list_sales = lambda v, not_before=None: [x for x in orig(v, not_before) if str(x["id"]) != sid]
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.json()["result"] == "delivered", w2.text
        assert fake_sales.get_calls == [sid]

    def test_orderless_refund_crash_then_retry(self, client, db_session, fake_sales):
        """주문 없는 결제의 환불 중 죽음 → 이벤트에 판매가 남아 재시도가 같은 판매로 마무리(다른 판매를 건드리지 않음)."""
        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299)
        orig = fake_sales.refund_sale

        def crash(v, s):
            orig(v, s)
            raise RuntimeError("died")

        fake_sales.refund_sale = crash
        with pytest.raises(RuntimeError):
            webhook_request(client, sku=p.google_sku)
        fake_sales.refund_sale = orig
        other = fake_sales.add(p.google_sku, 299)
        ev = db_session.scalar(select(V8Event).where(V8Event.sale_id == sid))
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=ev.event_id)
        assert w2.json()["result"] == "no_order_refunded"
        assert fake_sales.refunds == [sid] and other not in fake_sales.refunds


class TestOpsApi:
    def test_health_and_reprocess(self, client, db_session, fake_sales, admin_headers):
        """운영: 경보 조회 + 재처리(기본 드라이런). 처리 안 된 이벤트 재처리, REFUND_FAILED 재환불, 주문 없는 미환불 판매 환불."""
        p = make_product(db_session)
        # ① 처리 안 된 이벤트(브로커 장애로 503 뒤 g2-sync 재시도 소진)
        intent(client, p)
        sid1 = fake_sales.add(p.google_sku, 299)
        client.send_mock.side_effect = RuntimeError("broker down")
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503
        client.send_mock.side_effect = None
        # ② 환불 실패 주문
        p2 = make_product(db_session, sku="g_pkg_v8test02")
        intent(client, p2)
        fake_sales.add(p2.google_sku, 1)
        fake_sales.fail_refund = True
        assert webhook_request(client, sku=p2.google_sku)[0].json()["result"] == "rejected_refund_failed"
        fake_sales.fail_refund = False
        # ③ 주문·이벤트 없는 오래된 판매(알림이 끝내 안 온 것)
        iap_skus(db_session, "g_pkg_other")
        orphan = fake_sales.add("g_pkg_other", 500, created=datetime.now(timezone.utc) - timedelta(hours=1))
        # 오래된 것으로 만든다
        db_session.execute(V8Event.__table__.update().values(created_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        db_session.execute(V8Order.__table__.update().values(updated_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        db_session.commit()

        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is False
        assert [e["eventId"] for e in h["unprocessedEvents"]] == [eid]
        assert len(h["refundFailed"]) == 1

        dry = client.post("/api/admin/v8/reprocess", headers=admin_headers).json()
        assert dry["dryRun"] is True
        kinds = sorted(a["action"] for a in dry["actions"])
        assert kinds == ["refund_orphan", "reprocess_event", "retry_refund"], dry
        assert fake_sales.refunds == [] and client.send_mock.call_count == 1  # 드라이런은 아무것도 안 한다

        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        res = {a["action"]: a.get("result") for a in run["actions"]}
        assert res == {"reprocess_event": "delivered", "retry_refund": "refunded", "refund_orphan": "refunded"}, run
        assert orphan in fake_sales.refunds and sid1 not in fake_sales.refunds
        h2 = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h2["ok"] is True, h2
        # 두 번째 재처리는 할 일이 없다(멱등)
        again = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert again["actions"] == []

    def test_needs_review_is_report_only(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        o = V8Order(verse_id=VERSE, v8_account=PLAYER.address.lower(), product_id=p.id, sku=p.google_sku, agent_addr=AGENT,
                    avatar_addr=AVATAR, planet_id=PLANET, price_vx=1, status=V8OrderStatus.NEEDS_REVIEW,
                    expires_at=datetime.now(timezone.utc))
        db_session.add(o)
        db_session.commit()
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert len(h["needsReview"]) == 1 and h["ok"] is False
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert run["actions"] == []
        db_session.refresh(o)
        assert o.status == V8OrderStatus.NEEDS_REVIEW


class TestSalesPaging:
    def test_list_sales_pages_until_not_before(self):
        """한 쪽 100개, 가장 오래된 createdAt 이 not_before 보다 앞서는 쪽까지 넘긴다(그 쪽 포함). 상한 50쪽."""
        from unittest.mock import MagicMock

        from shared.utils.v8 import HttpV8SalesClient

        t0 = datetime.now(timezone.utc)
        # 최신순 250건(1분 간격)
        rows = [{"id": i, "createdAt": (t0 - timedelta(minutes=i)).isoformat()} for i in range(250)]
        calls = []

        def fake_get(url, params, headers, timeout):
            calls.append(params["page"])
            lo = (params["page"] - 1) * params["limit"]
            resp = MagicMock()
            resp.json.return_value = {"sales": rows[lo: lo + params["limit"]]}
            return resp

        c = HttpV8SalesClient("http://v8", "tok")
        with patch("shared.utils.v8.requests.get", side_effect=fake_get):
            assert len(c.list_sales("v", t0 - timedelta(minutes=30))) == 100 and calls == [1]
            calls.clear()
            assert len(c.list_sales("v", t0 - timedelta(minutes=150))) == 200 and calls == [1, 2]
            calls.clear()
            assert len(c.list_sales("v", t0 - timedelta(days=1))) == 250 and calls == [1, 2, 3]
            calls.clear()
            assert c.get_sale("v", 230)["id"] == 230 and calls == [1, 2, 3]
            calls.clear()
            assert len(c.list_sales("v")) == 100 and calls == [1]


# ───────────────────────────────────────────── 세 번째 리뷰(11/30) 회귀


def _flaky_mileage(pm):
    orig = pm.upsert_mileage
    n = {"c": 0}

    def flaky(*a, **k):
        n["c"] += 1
        if n["c"] == 1:
            raise RuntimeError("db blip after publish")
        return orig(*a, **k)

    return flaky


class TestThirdReview:
    def test_H_needs_review_closes_when_worker_delivered(self, client, db_session, fake_sales, admin_headers):
        """🟡2 NEEDS_REVIEW 를 빠져나갈 길 — 워커가 결국 지급(tx_status)하면 재처리가 DELIVERED 로 닫고 VALID·마일리지 마무리."""
        import app.api.purchase as pm
        from shared.enums import TxStatus

        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        key = f"v8:{VERSE}:{sid}"
        with patch.object(pm, "upsert_mileage", side_effect=_flaky_mileage(pm)):
            w, eid = webhook_request(client, sku=p.google_sku)
            _age_publish_mark(db_session, key, 500)
            w3, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w3.json()["result"] == "needs_review"
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == key))
        assert r.status == ReceiptStatus.VALIDATION_REQUEST and r.mileage_result in (None, 0)
        r.tx_status = TxStatus.STAGED
        r.tx_id = "abc"  # 워커가 결국 지급
        db_session.commit()
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert {"action": "settle_needs_review", "orderId": run["actions"][0]["orderId"], "plan": "close_delivered",
                "result": "delivered"} in run["actions"], run
        w4, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w4.json()["result"] == "delivered"
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.DELIVERED
        assert r.status == ReceiptStatus.VALID and r.mileage_result == 48
        assert db_session.scalar(select(Mileage).where(Mileage.agent_addr == AGENT)).mileage == 48
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is True, h
        assert fake_sales.refunds == []

    def test_needs_review_republishes_after_grace_without_refund(self, client, db_session, fake_sales, admin_headers):
        """🟡2 tx 가 아직 없으면 유예 뒤 같은 uuid 로 재발행(환불 없음). 유예 안이면 기다린다. 웹훅 재전달이 tx 를 보고 닫는다."""
        import app.api.purchase as pm
        from shared.enums import TxStatus

        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        key = f"v8:{VERSE}:{sid}"
        with patch.object(pm, "upsert_mileage", side_effect=_flaky_mileage(pm)):
            w, eid = webhook_request(client, sku=p.google_sku)
            _age_publish_mark(db_session, key, 500)
            assert webhook_request(client, sku=p.google_sku, event_id=eid)[0].json()["result"] == "needs_review"
        assert client.send_mock.call_count == 1
        dry = client.post("/api/admin/v8/reprocess", headers=admin_headers).json()
        assert [a.get("plan") for a in dry["actions"]] == ["republish"] and client.send_mock.call_count == 1
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert run["actions"][0]["result"] == "republished"
        assert client.send_mock.call_count == 2 and client.send_mock.call_args_list[0] == client.send_mock.call_args_list[1]
        # 바로 다시 돌리면 유예 안 — 연달아 발행하지 않는다
        again = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert again["actions"] == [] and client.send_mock.call_count == 2
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == key))
        r.tx_status = TxStatus.STAGED
        db_session.commit()
        run2 = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert any(a.get("result") == "delivered" for a in run2["actions"]), run2
        assert fake_sales.refunds == []

    def test_I_publish_raised_but_enqueued_then_reject_is_not_refunded(self, client, db_session, fake_sales):
        """🟡1 발행 호출은 예외였지만 실제로 큐에 들어감 → 재시도 때 재검증이 거절(판매 기간 종료) → 환불하지 않고 NEEDS_REVIEW."""
        p = make_product(db_session)
        intent(client, p)
        fake_sales.add(p.google_sku, 299)
        enq = []

        def enqueued_then_raise(name, msg):
            enq.append(msg)
            raise RuntimeError("publish confirm timeout")

        client.send_mock.side_effect = enqueued_then_raise
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503 and len(enq) == 1
        client.send_mock.side_effect = None
        p.close_timestamp = datetime.now(timezone.utc) - timedelta(seconds=1)
        db_session.commit()
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.status_code == 200 and w2.json()["result"] == "needs_review", w2.text
        assert fake_sales.refunds == []
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.NEEDS_REVIEW

    def test_J_orderless_refund_failure_is_alerted_and_retried(self, client, db_session, fake_sales, admin_headers):
        """🟡3 주문 없는 결제의 환불 실패도 health 경보·reprocess 재환불 대상."""
        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299)
        fake_sales.fail_refund = True
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "no_order_refund_failed"
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is False and [e["saleId"] for e in h["refundFailedEvents"]] == [sid]
        fake_sales.fail_refund = False
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert {"action": "retry_orderless_refund", "eventId": run["actions"][0]["eventId"], "saleId": sid,
                "result": "refunded"} in run["actions"], run
        assert fake_sales.refunds == [sid]
        assert client.get("/api/admin/v8/health", headers=admin_headers).json()["ok"] is True

    def test_orphan_rechecked_under_lock_and_stage_filtered(self, client, db_session, fake_sales, admin_headers, monkeypatch):
        """🟡4 orphan 환불은 (계정, 상품) 잠금 안에서 다시 확인 — 그사이 다른 처리가 판매를 쓰면 건너뛴다. 허용 stage 만."""
        import app.api.v8 as v8mod

        old = datetime.now(timezone.utc) - timedelta(hours=1)
        iap_skus(db_session, "g_pkg_other", "g_pkg_other2")
        taken = fake_sales.add("g_pkg_other", 500, created=old)
        preview = fake_sales.add("g_pkg_other", 500, created=old, stage="PREVIEW")
        free = fake_sales.add("g_pkg_other2", 500, created=old)
        real = v8mod._used_sale_ids
        calls = {"n": 0}

        def stale_then_real(sess, verse, ids):
            calls["n"] += 1
            if calls["n"] == 1:  # 목록을 볼 때는 아직 안 쓰였다
                db_session.add(V8Event(event_id="concurrent", verse_id=VERSE, payload={}, sale_id=taken))
                db_session.commit()
                return set()
            return real(sess, verse, ids)

        monkeypatch.setattr(v8mod, "_used_sale_ids", stale_then_real)
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        res = {a["saleId"]: a["result"] for a in run["actions"] if a["action"] == "refund_orphan"}
        assert res == {taken: "skipped_used", free: "refunded"}, run
        assert fake_sales.refunds == [free] and preview not in res
        ev = db_session.scalar(select(V8Event).where(V8Event.sale_id == free))
        assert ev.payload["eventType"] == "v8.orphan_refund" and ev.payload["eventId"] == ev.event_id

    def test_orphan_event_left_mid_refund_is_finished(self, client, db_session, fake_sales, admin_headers):
        """🟢 orphan 선점 기록 뒤 죽었으면(처리 안 된 orphan 이벤트) 재처리가 환불을 마무리한다."""
        iap_skus(db_session, "g_pkg_other")
        sid = fake_sales.add("g_pkg_other", 500, created=datetime.now(timezone.utc) - timedelta(hours=1))
        ev_id = f"orphan:{VERSE}:{sid}"
        db_session.add(V8Event(event_id=ev_id, verse_id=VERSE, sale_id=sid, payload={
            "eventId": ev_id, "eventType": "v8.orphan_refund", "verseId": VERSE, "saleId": sid}))
        db_session.commit()
        db_session.execute(V8Event.__table__.update().values(created_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        db_session.commit()
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert [(a["action"], a.get("result")) for a in run["actions"]] == [("finish_orphan_refund", "refunded")], run
        assert fake_sales.refunds == [sid]


class TestV8PassProducts:
    """🟡5 원작 모바일 상점이 파는 패스 — V8 은 환불 API 가 있으므로 확실한 미지급은 환불, 일시 오류는 503 재시도."""

    SKU = "g_pkg_couragepasspremium"  # 고정 SKU

    @pytest.fixture
    def pass_env(self, db_session, monkeypatch):
        import app.api.purchase as pm
        from app.fixed_pass import SeasonWindow

        now = datetime.now(timezone.utc)
        comp = make_product(db_session, sku="g_pkg_couragepass36premium", vx=None)
        state = {"window": SeasonWindow(36, now - timedelta(days=10), now + timedelta(days=20)), "component": comp,
                 "resp": (200, "ok"), "posts": 0}

        def fetch(pass_type, planet_id, at=None):
            if isinstance(state["window"], Exception):
                raise state["window"]
            return state["window"]

        class Resp:
            def __init__(self, code, text):
                self.status_code, self.text = code, text

        def post(url, *a, **k):
            state["posts"] += 1
            return Resp(*state["resp"])

        monkeypatch.setattr(pm, "fetch_season_for_purchase", fetch)
        monkeypatch.setattr(pm, "find_component_product", lambda *a, **k: state["component"])
        monkeypatch.setattr(pm.requests, "post", post)
        # intent 의 고정 패스 시즌당 1회 판정(app.fixed_pass) — 같은 시즌 대역
        import app.fixed_pass as fp
        monkeypatch.setattr(fp, "current_season_for_listing", lambda pass_type, planet_id: fetch(pass_type, planet_id))
        monkeypatch.setattr(fp, "find_component_product", lambda *a, **k: state["component"])
        return state

    def _buy(self, client, db_session, fake_sales):
        p = make_product(db_session, sku=self.SKU, account_limit=None)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        return p, sid

    def test_delivered(self, client, db_session, fake_sales, pass_env):
        p, sid = self._buy(client, db_session, fake_sales)
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "delivered" and pass_env["posts"] == 1 and fake_sales.refunds == []

    def test_season_lookup_failure_is_retried_not_delivered(self, client, db_session, fake_sales, pass_env):
        from app.fixed_pass import SeasonLookupError

        p, sid = self._buy(client, db_session, fake_sales)
        good = pass_env["window"]
        pass_env["window"] = SeasonLookupError("timeout")
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503 and w.json()["result"] == "delivery_error", w.text
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sid}"))
        assert r.status == ReceiptStatus.VALIDATION_REQUEST and pass_env["posts"] == 0
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.PAID
        pass_env["window"] = good
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.json()["result"] == "delivered" and pass_env["posts"] == 1 and fake_sales.refunds == []

    @pytest.mark.parametrize("case", ["no_season", "no_component", "rejected_before_grant"])
    def test_certain_not_granted_is_refunded(self, client, db_session, fake_sales, pass_env, case):
        p, sid = self._buy(client, db_session, fake_sales)
        if case == "no_season":
            pass_env["window"] = None
        elif case == "no_component":
            pass_env["component"] = None
        else:
            pass_env["resp"] = (500, "InvalidUpgradeRequestError: Duplicated purchase")
        w, _ = webhook_request(client, sku=p.google_sku)
        assert w.json()["result"] == "rejected_refunded", w.text
        assert fake_sales.refunds == [sid]
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sid}"))
        assert r.status == ReceiptStatus.INVALID

    def test_uncertain_grant_is_not_refunded(self, client, db_session, fake_sales, pass_env):
        """지급 여부 불확실(5xx 일반 오류) — 환불하지 않는다(다른 스토어와 같은 VALID+msg)."""
        p, sid = self._buy(client, db_session, fake_sales)
        pass_env["resp"] = (502, "bad gateway")
        w, eid = webhook_request(client, sku=p.google_sku)
        assert w.status_code == 503
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.json()["result"] == "needs_review" and fake_sales.refunds == []
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.NEEDS_REVIEW and o.msg.startswith("grant uncertain")


# ───────────────────────────────────────────── 네 번째 확인 리뷰(11/30)


def _raise_then_needs_review(client, db_session, fake_sales, p, refund_on_v8=False):
    """발행 예외(큐에 안 들어감) → (V8 쪽 환불) → 재시도 → 주문 NEEDS_REVIEW 까지."""
    sid = fake_sales.add(p.google_sku, 299)
    client.send_mock.side_effect = RuntimeError("broker down")
    w, eid = webhook_request(client, sku=p.google_sku)
    assert w.status_code == 503
    client.send_mock.side_effect = None
    if refund_on_v8:
        fake_sales.sales[-1]["refundedAt"] = datetime.now(timezone.utc).isoformat()
    return sid, eid


class TestFourthReview:
    def test_K_rejected_after_raise_is_not_republished(self, client, db_session, fake_sales, admin_headers):
        """🟡 발행 예외 → 재시도 때 V8 쪽 판매가 환불됨(분쟁) → 재검증 거절 → NEEDS_REVIEW. reprocess 는 재발행하지 않는다
        (돌려준 판매에 지급하게 된다) — manual_rejected_after_publish 로 보고만."""
        p = make_product(db_session)
        intent(client, p)
        sid, eid = _raise_then_needs_review(client, db_session, fake_sales, p, refund_on_v8=True)
        w2, _ = webhook_request(client, sku=p.google_sku, event_id=eid)
        assert w2.json()["result"] == "needs_review"
        key = f"v8:{VERSE}:{sid}"
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == key))
        assert r.status == ReceiptStatus.INVALID
        _age_publish_mark(db_session, key, 500)
        sends = client.send_mock.call_count
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert run["actions"] == [] and client.send_mock.call_count == sends
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        assert o.status == V8OrderStatus.NEEDS_REVIEW and fake_sales.refunds == []
        from app.api.v8 import _settle_needs_review

        assert _settle_needs_review(db_session, o, dry_run=True)["result"] == "manual_rejected_after_publish"

    def test_republish_limit(self, client, db_session, fake_sales, admin_headers):
        """🟢 재발행은 V8_REPUBLISH_LIMIT 회까지 — 넘으면 사람 확인."""
        import app.api.purchase as pm
        from app.api.v8 import V8_REPUBLISH_LIMIT

        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        key = f"v8:{VERSE}:{sid}"
        with patch.object(pm, "upsert_mileage", side_effect=_flaky_mileage(pm)):
            w, eid = webhook_request(client, sku=p.google_sku)
            _age_publish_mark(db_session, key, 500)
            assert webhook_request(client, sku=p.google_sku, event_id=eid)[0].json()["result"] == "needs_review"
        results = []
        for _ in range(V8_REPUBLISH_LIMIT + 2):
            _age_publish_mark(db_session, key, 500)
            run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
            results.append([a.get("result") for a in run["actions"]])
        assert results == [["republished"]] * V8_REPUBLISH_LIMIT + [[], []], results
        assert client.send_mock.call_count == 1 + V8_REPUBLISH_LIMIT
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        from app.api.v8 import _settle_needs_review

        assert _settle_needs_review(db_session, o, dry_run=True)["result"] == "manual_republish_limit"

    def test_close_delivered_twice_credits_mileage_once(self, client, db_session, fake_sales):
        """🟢 웹훅 재전달과 재처리가 같이 닫아도 마일리지는 한 번 — 행 잠금 뒤 다시 읽어 판정."""
        import app.api.purchase as pm
        from app.api.v8 import _close_delivered
        from shared.enums import TxStatus

        p = make_product(db_session)
        intent(client, p)
        sid = fake_sales.add(p.google_sku, 299)
        key = f"v8:{VERSE}:{sid}"
        with patch.object(pm, "upsert_mileage", side_effect=_flaky_mileage(pm)):
            w, eid = webhook_request(client, sku=p.google_sku)
            _age_publish_mark(db_session, key, 500)
            webhook_request(client, sku=p.google_sku, event_id=eid)
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == key))
        r.tx_status = TxStatus.STAGED
        db_session.commit()
        o = db_session.scalar(select(V8Order).where(V8Order.verse_id == VERSE))
        stale_o, stale_r = o, r  # 둘 다 "아직 NEEDS_REVIEW·INIT" 를 본 두 처리기
        assert _close_delivered(db_session, stale_o, stale_r) is True
        assert _close_delivered(db_session, stale_o, stale_r) is True  # 이미 닫힘 — 다시 적립 안 함
        assert db_session.scalar(select(Mileage).where(Mileage.agent_addr == AGENT)).mileage == 48

    def test_orphan_lock_timeout_skips_only_that_sale(self, client, db_session, fake_sales, admin_headers, db_engine, monkeypatch):
        """🟢 orphan 잠금 시간 초과(같은 (계정, 상품) 웹훅 처리 중)는 그 판매만 건너뛴다."""
        import app.api.v8 as v8mod
        from sqlalchemy import text as sql_text

        monkeypatch.setattr(v8mod, "ORPHAN_LOCK_TIMEOUT", "200ms")
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        iap_skus(db_session, "g_pkg_busy", "g_pkg_free")
        busy = fake_sales.add("g_pkg_busy", 500, created=old)
        free = fake_sales.add("g_pkg_free", 500, created=old)
        holder = db_engine.connect()
        try:
            holder.execute(sql_text("SELECT pg_advisory_lock(hashtext(:k))"),
                           {"k": f"v8acct:{PLAYER.address.lower()}:g_pkg_busy"})
            run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        finally:
            holder.execute(sql_text("SELECT pg_advisory_unlock_all()"))
            holder.close()
        res = {a["saleId"]: a["result"] for a in run["actions"] if a["action"] == "refund_orphan"}
        assert res == {busy: "skipped_lock_timeout", free: "refunded"}, run
        assert fake_sales.refunds == [free]


class TestClientReference:
    """g2-sync 참조값 PR: 알림 본문의 clientReference(= 우리 주문 id)·purchaseId(V8 판매 id).
    참조값이 있으면 그 주문으로, purchaseId 로 그 판매만 재확인. 참조 주문의 계정·상품이 다르면 지급·환불 없이 needs_review."""

    def _ref(self, sale_id, order_id):
        return {"purchaseId": int(sale_id), "clientReference": order_id}

    def test_reference_picks_that_order_and_that_sale(self, client, db_session, fake_sales):
        p = make_product(db_session)
        p2 = make_product(db_session, sku="g_pkg_v8test02")
        intent(client, p2)  # 다른 상품 주문(대조 대상 아님)
        oid = intent(client, p).json()["orderId"]
        older = fake_sales.add(p.google_sku, 299)  # 같은 계정·상품의 다른(먼저 난) 판매 — 이 알림 것이 아니다
        sid = fake_sales.add(p.google_sku, 299)
        w, eid = webhook_request(client, sku=p.google_sku, extra=self._ref(sid, oid))
        assert w.status_code == 200 and w.json()["result"] == "delivered", w.text
        assert w.json()["orderId"] == oid
        order = db_session.scalar(select(V8Order).where(V8Order.uuid == oid))
        assert order.status == V8OrderStatus.DELIVERED and order.sale_id == sid and order.event_id == eid
        assert older != sid and db_session.scalar(select(V8Order).where(V8Order.sale_id == older)) is None
        client.send_mock.assert_called_once()

    def test_reference_survives_a_cancelled_order(self, client, db_session, fake_sales):
        """창을 닫아 취소된 주문도 참조값이 가리키면 그대로 붙는다(예전 대조와 같은 MATCHABLE 규칙)."""
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        assert client.post(f"/api/v8/orders/{oid}/cancel", headers={"X-V8-Auth": game_token()}).status_code == 200
        sid = fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku, extra=self._ref(sid, oid))
        assert w.json()["result"] == "delivered" and w.json()["orderId"] == oid

    def test_reference_to_another_accounts_order_is_needs_review(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        victim = Account.create()
        vid = intent(client, p, token=game_token(account=victim.address)).json()["orderId"]
        sid = fake_sales.add(p.google_sku, 299)  # PLAYER 가 결제하면서 남의 주문 id 를 참조값으로
        w, eid = webhook_request(client, sku=p.google_sku, extra=self._ref(sid, vid))
        assert w.status_code == 200 and w.json()["result"] == "needs_review", w.text
        assert w.json()["reason"] == "reference_mismatch"
        client.send_mock.assert_not_called()
        assert fake_sales.refunds == []
        victim_order = db_session.scalar(select(V8Order).where(V8Order.uuid == vid))
        assert victim_order.status == V8OrderStatus.PENDING and victim_order.sale_id is None  # 참조 주문은 건드리지 않는다
        ev = db_session.scalar(select(V8Event).where(V8Event.event_id == eid))
        assert ev.result == "needs_review" and ev.order_id is None and ev.sale_id == sid
        # 재전송은 같은 결과(멱등), 경보에 뜬다
        assert webhook_request(client, sku=p.google_sku, event_id=eid, extra=self._ref(sid, vid))[0].json()["duplicate"] is True
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is False and [e["eventId"] for e in h["needsReviewEvents"]] == [eid]
        assert h["needsReviewEvents"][0]["clientReference"] == vid
        db_session.execute(V8Event.__table__.update().values(created_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        db_session.commit()
        fake_sales.sales[0]["createdAt"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        # 재처리: 지급이 없었음이 확실한 보류 결제 → 선점한 판매 환불(드라이런 먼저), health 에서 빠진다. 참조 주문은 그대로
        dry = client.post("/api/admin/v8/reprocess?dry_run=true", headers=admin_headers).json()
        assert dry["actions"] == [{"action": "refund_held", "eventId": eid, "saleId": sid}] and fake_sales.refunds == []
        run = client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("refund_held", "refunded")], run
        assert fake_sales.refunds == [sid]
        db_session.expire_all()
        assert db_session.scalar(select(V8Event).where(V8Event.event_id == eid)).result == "held_refunded"
        assert db_session.scalar(select(V8Order).where(V8Order.uuid == vid)).status == V8OrderStatus.PENDING
        assert client.get("/api/admin/v8/health", headers=admin_headers).json()["ok"] is True
        assert client.post("/api/admin/v8/reprocess?dry_run=false", headers=admin_headers).json()["actions"] == []

    def test_same_account_other_product_reference_falls_back(self, client, db_session, fake_sales):
        """같은 계정의 다른 상품 주문을 참조 → 보류하지 않고 예전 (계정, 상품, 시간) 대조로(맞는 주문이 있으면 그 주문에 지급)."""
        p = make_product(db_session)
        p2 = make_product(db_session, sku="g_pkg_v8test02")
        oid2 = intent(client, p2).json()["orderId"]
        oid = intent(client, p).json()["orderId"]
        sid = fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku, extra=self._ref(sid, oid2))
        assert w.json()["result"] == "delivered" and w.json()["orderId"] == oid, w.text
        assert db_session.scalar(select(V8Order).where(V8Order.uuid == oid2)).status == V8OrderStatus.PENDING

    def test_same_account_other_product_reference_without_order_is_refunded(self, client, db_session, fake_sales):
        p = make_product(db_session)
        p2 = make_product(db_session, sku="g_pkg_v8test02")
        oid2 = intent(client, p2).json()["orderId"]
        sid = fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku, extra=self._ref(sid, oid2))
        assert w.json()["result"] == "no_order_refunded" and fake_sales.refunds == [sid], w.text
        assert db_session.scalar(select(V8Order).where(V8Order.uuid == oid2)).status == V8OrderStatus.PENDING

    def test_unknown_reference_falls_back_to_account_product_time(self, client, db_session, fake_sales):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        for ref in (str(uuid4()), "not-a-uuid:123"):
            sid = fake_sales.add(p.google_sku, 299)
            w, _ = webhook_request(client, sku=p.google_sku, extra=self._ref(sid, ref))
            if ref.startswith("not"):
                # 첫 알림이 주문을 가져갔다 → 두 번째는 주문 없는 결제(예전과 같은 결과)
                assert w.json()["result"] == "no_order_refunded" and fake_sales.refunds == [sid]
            else:
                assert w.json()["result"] == "delivered" and w.json()["orderId"] == oid

    def test_purchase_id_not_visible_is_retried_not_swapped(self, client, db_session, fake_sales):
        """purchaseId 판매가 아직 안 보이면 같은 계정·상품의 다른 판매로 바꿔 쓰지 않고 503(재시도)."""
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        other = fake_sales.add(p.google_sku, 299)
        w, eid = webhook_request(client, sku=p.google_sku, extra={"purchaseId": 999999, "clientReference": oid})
        assert w.status_code == 503 and w.json()["result"] == "sale_not_visible"
        client.send_mock.assert_not_called()
        fake_sales.sales.append({**fake_sales.sales[0], "id": 999999})
        w, _ = webhook_request(client, sku=p.google_sku, event_id=eid, extra={"purchaseId": 999999, "clientReference": oid})
        assert w.json()["result"] == "delivered"
        assert db_session.scalar(select(V8Order).where(V8Order.uuid == oid)).sale_id == "999999" != other

    def test_old_payload_without_new_keys_is_unchanged(self, client, db_session, fake_sales):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        fake_sales.add(p.google_sku, 299)
        w, _ = webhook_request(client, sku=p.google_sku, extra={"clientReference": None})
        assert w.json()["result"] == "delivered" and w.json()["orderId"] == oid


# ───────────────────────────────────────────── 결제 알림 지연·미도착(재처리) · 카탈로그 · 정기 실행


def _age_order(db_session, oid, minutes):
    db_session.execute(V8Order.__table__.update().where(V8Order.uuid == oid)
                       .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes)))
    db_session.commit()


def _reprocess(client, headers, dry_run=True, **params):
    q = "&".join([f"dry_run={'true' if dry_run else 'false'}"] + [f"{k}={v}" for k, v in params.items()])
    r = client.post(f"/api/admin/v8/reprocess?{q}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


class TestNotificationNeverArrived:
    """g2-sync 재시도(≈7.5분)가 끝나도 알림이 안 온 판매 — 주문이 남아 있으면 환불 대신 지급, 없으면 환불."""

    def test_delivered_to_waiting_order(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        _age_order(db_session, oid, 20)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=15))

        dry = _reprocess(client, admin_headers)
        assert [(a["action"], a["saleId"], a["orderId"]) for a in dry["actions"]] == [("deliver_orphan", sid, oid)], dry
        client.send_mock.assert_not_called()

        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("deliver_orphan", "delivered")], run
        assert run["summary"] == {"deliver_orphan:delivered": 1}
        client.send_mock.assert_called_once()
        assert fake_sales.refunds == []
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.uuid == oid))
        assert o.status == V8OrderStatus.DELIVERED and o.sale_id == sid
        assert db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sid}")).status == ReceiptStatus.VALID

        # 늦게 온 진짜 알림(purchaseId 같은 판매) → 아무것도 안 하고 닫는다. 재처리를 다시 돌려도 할 일 없음
        w, _ = webhook_request(client, sku=p.google_sku, extra={"purchaseId": int(sid), "clientReference": oid})
        assert w.status_code == 200 and w.json()["result"] == "sale_already_handled", w.text
        client.send_mock.assert_called_once()
        assert _reprocess(client, admin_headers, dry_run=False)["actions"] == []
        assert client.get("/api/admin/v8/health", headers=admin_headers).json()["ok"] is True

    def test_canceled_or_expired_order_still_delivered(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        client.post(f"/api/v8/orders/{oid}/cancel", headers={"X-V8-Auth": game_token()})
        _age_order(db_session, oid, 20)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=15))
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("deliver_orphan", "delivered")], run
        assert fake_sales.refunds == [] and sid

    def test_waits_until_g2sync_retries_end(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        _age_order(db_session, oid, 6)
        fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=5))
        assert _reprocess(client, admin_headers, dry_run=False)["actions"] == []
        client.send_mock.assert_not_called()

    def test_no_order_is_refunded(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        dry = _reprocess(client, admin_headers)
        assert [a["action"] for a in dry["actions"]] == ["refund_orphan"], dry
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("refund_orphan", "refunded")], run
        assert fake_sales.refunds == [sid]
        client.send_mock.assert_not_called()

    def test_limit_recheck_rejects_then_refunds(self, client, db_session, fake_sales, admin_headers):
        """주문 뒤 다른 스토어로 한도를 다 쓴 경우 — 지급 경로의 한도 재검사가 거절 → 그때 환불."""
        p = make_product(db_session, account_limit=1)
        oid = intent(client, p).json()["orderId"]
        _age_order(db_session, oid, 20)
        db_session.add(Receipt(store=Store.GOOGLE, package_name="x", data={}, agent_addr=AGENT, avatar_addr=AVATAR,
                               order_id="GPA.limit", purchased_at=datetime.now(timezone.utc), product_id=p.id,
                               planet_id=PLANET.encode(), status=ReceiptStatus.VALID))
        db_session.commit()
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=15))
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("deliver_orphan", "rejected_refunded")], run
        assert fake_sales.refunds == [sid]
        client.send_mock.assert_not_called()
        db_session.expire_all()
        assert db_session.scalar(select(V8Order).where(V8Order.uuid == oid)).status == V8OrderStatus.REFUNDED

    def test_other_accounts_order_is_not_used(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        other = Account.create()
        oid = intent(client, p, token=game_token(account=other.address)).json()["orderId"]
        _age_order(db_session, oid, 20)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))  # PLAYER 의 판매
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("refund_orphan", "refunded")], run
        assert fake_sales.refunds == [sid]

    def test_reference_in_external_delivery_picks_the_order(self, client, db_session, fake_sales, admin_headers):
        """판매의 참조값은 `externalDelivery.requestPayload.clientReference` 에 있다 — 같은 계정·상품 주문이 둘이어도
        (참조값 없으면 ambiguous_orders → 환불) 참조값 주문에 지급한다. 리뷰(Karl, 12/4)."""
        p = make_product(db_session)
        first = intent(client, p).json()["orderId"]
        client.post(f"/api/v8/orders/{first}/cancel", headers={"X-V8-Auth": game_token()})
        second = intent(client, p).json()["orderId"]
        _age_order(db_session, first, 20)
        _age_order(db_session, second, 19)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=15),
                             client_reference=first)
        dry = _reprocess(client, admin_headers)
        assert [(a["action"], a["saleId"], a["orderId"]) for a in dry["actions"]] == [("deliver_orphan", sid, first)], dry
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("deliver_orphan", "delivered")], run
        db_session.expire_all()
        assert db_session.scalar(select(V8Order).where(V8Order.uuid == first)).sale_id == sid
        assert db_session.scalar(select(V8Order).where(V8Order.uuid == second)).sale_id is None

    def test_sales_listing_failure_does_not_refresh_heartbeat(self, client, db_session, fake_sales, admin_headers):
        """🔴(12/4 리뷰) V8 판매 조회가 실패한 정기 실행은 성공으로 기록하지 않는다 — 토큰 만료·V8 장애 동안 health 가
        초록으로 남아 알림 미도착 판매가 지급도 환불도 경보도 없이 24시간 뒤 스캔에서 빠지던 것."""
        p = make_product(db_session)
        fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        hb = db_session.scalar(select(V8Event).where(V8Event.event_id == "v8:reprocess:heartbeat"))
        if hb is None:
            hb = V8Event(event_id="v8:reprocess:heartbeat", verse_id="*", payload={}, result="reprocess_heartbeat")
            db_session.add(hb)
        hb.processed_at = old
        db_session.commit()
        fake_sales.fail_list = True
        r = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert r["summary"].get("list_sales_failed") == 1, r
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["reprocess"]["stale"] is True and h["ok"] is False, h
        fake_sales.fail_list = False
        _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["reprocess"]["stale"] is False, h

    def test_scheduled_run_ignores_payment_switch(self, client, db_session, fake_sales, admin_headers, monkeypatch):
        """결제 스위치는 새 주문만 막는다 — 차단 중에도 정기 재처리(환불·알림 미도착)는 돈다. V8 미설정 배포만 건너뛴다."""
        from app.config import config

        p = make_product(db_session)
        fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        monkeypatch.setattr(config, "v8_webhook_secret", None)
        r = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert r["skipped"] == "not_configured" and r["actions"] == [] and fake_sales.refunds == []
        monkeypatch.setattr(config, "v8_webhook_secret", SECRET)
        monkeypatch.setattr(config, "v8_payment_enabled", False)
        r = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert [(a["action"], a["result"]) for a in r["actions"]] == [("refund_orphan", "refunded")], r


class TestScheduledReprocessHealth:
    def _hb(self, db_session):
        db_session.expire_all()
        return db_session.scalar(select(V8Event).where(V8Event.event_id == "v8:reprocess:heartbeat"))

    def test_last_success_and_stale_alarm(self, client, db_session, fake_sales, admin_headers):
        old = datetime.now(timezone.utc) - timedelta(minutes=45)
        hb = self._hb(db_session)
        hb.processed_at = old
        db_session.commit()
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is False and h["reprocess"]["stale"] is True
        assert abs((datetime.fromisoformat(h["reprocess"]["lastSuccessAt"]) - old).total_seconds()) < 1
        # 사람이 돌린 재처리·드라이런은 정기 실행 성공으로 치지 않는다
        _reprocess(client, admin_headers, dry_run=False)
        _reprocess(client, admin_headers, dry_run=True, scheduled="true")
        assert client.get("/api/admin/v8/health", headers=admin_headers).json()["reprocess"]["stale"] is True
        # 정기 실행이 끝까지 돌면 갱신 → 경보 해제(요약도 남긴다)
        p = make_product(db_session)
        fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["reprocess"]["stale"] is False and h["ok"] is True, h
        assert h["reprocess"]["lastSummary"] == {"refund_orphan:refunded": 1}
        assert client.get("/api/admin/v8/health?reprocess_stale_minutes=0", headers=admin_headers).json()["reprocess"]["stale"] is True

    def test_never_ran_is_stale_only_when_configured(self, client, db_session, admin_headers, monkeypatch):
        from app.config import config

        db_session.delete(self._hb(db_session))
        db_session.commit()
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["reprocess"] == {"lastSuccessAt": None, "lastSummary": None, "stale": True} and h["ok"] is False
        monkeypatch.setattr(config, "v8_webhook_secret", None)
        assert client.get("/api/admin/v8/health", headers=admin_headers).json()["reprocess"]["stale"] is False

    def test_heartbeat_row_is_ignored_by_reprocess_and_alarms(self, client, db_session, admin_headers):
        """기록 행(v8_event)이 이벤트 재처리·환불 재시도·보류·경보 목록 어디에도 안 걸린다."""
        db_session.execute(V8Event.__table__.update().where(V8Event.event_id == "v8:reprocess:heartbeat")
                           .values(created_at=datetime.now(timezone.utc) - timedelta(days=1)))
        db_session.commit()
        assert _reprocess(client, admin_headers, dry_run=False)["actions"] == []
        _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is True and h["unprocessedEvents"] == [] and h["needsReviewEvents"] == [], h


class TestReprocessRobustness:
    def test_ambiguous_orders_without_reference_are_refunded(self, client, db_session, fake_sales, admin_headers):
        """참조값 없는 판매에 후보 주문이 둘(그사이 새 주문) — 엉뚱한 아바타에 붙이지 않고 환불."""
        p = make_product(db_session)
        o1 = intent(client, p).json()["orderId"]
        client.post(f"/api/v8/orders/{o1}/cancel", headers={"X-V8-Auth": game_token()})
        o2 = intent(client, p, avatarAddress=AVATAR_2).json()["orderId"]
        _age_order(db_session, o1, 50)
        _age_order(db_session, o2, 45)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=41))
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a.get("reason"), a["result"]) for a in run["actions"]] == [
            ("refund_orphan", "ambiguous_orders", "refunded")], run
        assert fake_sales.refunds == [sid]
        client.send_mock.assert_not_called()

    def test_one_failing_item_does_not_stop_the_run(self, client, db_session, fake_sales, admin_headers, monkeypatch):
        import app.api.v8 as v8mod

        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        _age_order(db_session, oid, 20)
        fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=15))  # 지급 대상(터진다)
        p2 = make_product(db_session, sku="g_pkg_v8test02")
        sid2 = fake_sales.add(p2.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))  # 주문 없음 → 환불

        def boom(sess, body):
            raise RuntimeError("poison")

        monkeypatch.setattr(v8mod, "process_event", boom)
        run = _reprocess(client, admin_headers, dry_run=False)
        got = {a["action"]: (a["result"], a.get("error")) for a in run["actions"]}
        assert got == {"deliver_orphan": ("error", "RuntimeError"), "refund_orphan": ("refunded", None)}, run
        assert fake_sales.refunds == [sid2]

    def test_scheduled_run_skips_while_previous_runs(self, client, db_session, fake_sales, admin_headers, db_engine):
        import app.api.v8 as v8mod
        from sqlalchemy import text as sqltext

        p = make_product(db_session)
        fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        with db_engine.connect() as holder:
            assert holder.execute(sqltext("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": v8mod.REPROCESS_LOCK_KEY}).scalar()
            try:
                r = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
                assert r["skipped"] == "already_running" and fake_sales.refunds == []
            finally:
                holder.execute(sqltext("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": v8mod.REPROCESS_LOCK_KEY})
        r = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert [a["action"] for a in r["actions"]] == ["refund_orphan"] and len(fake_sales.refunds) == 1

    def test_held_refund_claim_is_exclusive_until_stale(self, client, db_session, fake_sales, admin_headers):
        sid = fake_sales.add("g_pkg_other", 299)
        ev = V8Event(event_id="held-1", verse_id=VERSE, payload={"clientReference": "x"}, sale_id=sid,
                     result="held_refunding", processed_at=datetime.now(timezone.utc))
        db_session.add(ev)
        db_session.commit()
        # 다른 실행이 방금 선점했다 → 손대지 않는다(다른 환불 재시도 단계에도 안 걸린다)
        assert _reprocess(client, admin_headers, dry_run=False)["actions"] == [] and fake_sales.refunds == []
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert [e["eventId"] for e in h["needsReviewEvents"]] == ["held-1"]
        # 선점한 채 멈췄다(stale) → 다시 선점해 환불
        db_session.execute(V8Event.__table__.update().where(V8Event.event_id == "held-1")
                           .values(updated_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        db_session.commit()
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("refund_held", "refunded")], run
        assert fake_sales.refunds == [sid]

    def test_admin_close_unprocessed_event(self, client, db_session, fake_sales, admin_headers):
        db_session.add(V8Event(event_id="stuck-1", verse_id=VERSE, payload={"eventType": EVENT_TYPE_FOR_TEST},
                               created_at=datetime.now(timezone.utc) - timedelta(hours=2)))
        db_session.commit()
        url = "/api/admin/v8/events/stuck-1/close?reason=sale%20already%20delivered%20by%20orphan"
        dry = client.post(url, headers=admin_headers).json()
        assert dry["dryRun"] is True
        assert [e["eventId"] for e in client.get("/api/admin/v8/health", headers=admin_headers).json()["unprocessedEvents"]] == ["stuck-1"]
        r = client.post(url + "&dry_run=false", headers=admin_headers)
        assert r.status_code == 200 and r.json()["result"].startswith("closed_by_admin")
        assert client.get("/api/admin/v8/health", headers=admin_headers).json()["unprocessedEvents"] == []
        assert client.post(url + "&dry_run=false", headers=admin_headers).status_code == 409
        assert client.post("/api/admin/v8/events/nope/close?reason=x&dry_run=false", headers=admin_headers).status_code == 404

    def test_admin_close_refuses_in_flight_order(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        o = db_session.scalar(select(V8Order).where(V8Order.uuid == oid))
        db_session.add(V8Event(event_id="inflight-1", verse_id=VERSE, payload={}, order_id=o.id))
        o.status = V8OrderStatus.PAID
        db_session.commit()
        r = client.post("/api/admin/v8/events/inflight-1/close?reason=x&dry_run=false", headers=admin_headers)
        assert r.status_code == 409


EVENT_TYPE_FOR_TEST = "vx_shop.purchase"


class TestIntentCatalog:
    def test_not_in_shop_catalog_is_rejected(self, client, db_session):
        hidden = make_product(db_session, sku="g_pkg_v8hidden", listed=False)
        off = make_product(db_session, sku="g_pkg_v8offcat", listed=False)
        list_in_category(db_session, off, active=False)
        point = make_product(db_session, sku="g_pkg_v8point", point_shop_grantable=True)
        db_session.commit()
        for p in (hidden, off, point):
            r = intent(client, p)
            assert r.status_code == 400 and r.json()["detail"]["code"] == "NOT_IN_CATALOG", (p.google_sku, r.text)


class TestIntentFixedPassSeason:
    SKU = "g_pkg_couragepasspremium"

    @pytest.fixture
    def season(self, db_session, monkeypatch):
        import app.fixed_pass as fp
        from app.fixed_pass import SeasonWindow

        now = datetime.now(timezone.utc)
        comp = make_product(db_session, sku="g_pkg_couragepass36premium", vx=None, listed=False)
        state = {"window": SeasonWindow(36, now - timedelta(days=10), now + timedelta(days=20)), "component": comp}

        def current(pass_type, planet_id):
            if isinstance(state["window"], Exception):
                raise state["window"]
            return state["window"]

        monkeypatch.setattr(fp, "current_season_for_listing", current)
        monkeypatch.setattr(fp, "find_component_product", lambda *a, **k: state["component"])
        return state

    def test_once_per_avatar_per_season(self, client, db_session, season):
        p = make_product(db_session, sku=self.SKU, account_limit=None)
        db_session.add(Receipt(store=Store.GOOGLE, package_name="x", data={"SeasonPassGrant": {"season_index": 36}},
                               agent_addr=AGENT, avatar_addr=AVATAR, order_id="GPA.fp36", purchased_at=datetime.now(timezone.utc),
                               product_id=p.id, planet_id=PLANET.encode(), status=ReceiptStatus.VALID))
        db_session.commit()
        r = intent(client, p)
        assert r.status_code == 400 and r.json()["detail"]["code"] == "LIMIT", r.text
        assert intent(client, p, avatarAddress=AVATAR_2).status_code == 200  # 같은 계정 다른 아바타는 산다
        # 지난 시즌 구매는 세지 않는다
        season["window"] = type(season["window"])(37, season["window"].start, season["window"].end)
        r = intent(client, p, token=game_token(account=Account.create().address))  # 대기 주문 1개 규칙을 피해 다른 V8 계정으로
        assert r.status_code == 200, r.text

    def test_season_unresolved_blocks_payment(self, client, db_session, season):
        from app.fixed_pass import SeasonLookupError

        p = make_product(db_session, sku=self.SKU, account_limit=None)
        season["window"] = SeasonLookupError("timeout")
        r = intent(client, p)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "SEASON_UNAVAILABLE"
        season["window"] = None
        r = intent(client, p, avatarAddress=AVATAR_2)
        assert r.status_code == 400 and r.json()["detail"]["code"] == "NOT_BUYABLE"


# ───────────────────────────────────────────── 다섯째 리뷰(12/4) — 자동 지급·환불의 판정 근거 · 예전 본문 · 판매 단위 격리


def _delivered(eid="other-iap-event", **over) -> dict:
    """g2-sync 판매 상세의 외부 전달 기록 — 2xx 를 받은 전달(status SUCCESS)."""
    return {"status": "SUCCESS", "httpStatus": 200, "attemptCount": 1, "requestPayload": {"eventId": eid}, **over}


class TestOrphanDeliveredElsewhere:
    """🟡1 판매의 외부 전달이 성공(2xx)했는데 이 IAP 에 그 알림 기록이 없다 — 정상 구성(verse 하나에 IAP 하나)에선 없는 조합.
    다른 IAP 배포가 같은 verse 알림을 받았거나 DB 를 되돌린 것이므로 자동 지급·환불하지 않고 health 에 드러낸다."""

    @pytest.mark.parametrize("with_order", [False, True], ids=["no_order", "waiting_order"])
    @pytest.mark.parametrize("delivery", [
        _delivered(),
        {"status": "success", "requestPayload": {"eventId": "x"}},
        {"status": "FAILED", "httpStatus": 204},
    ], ids=["SUCCESS_200", "lowercase_success", "http_2xx"])
    def test_not_delivered_nor_refunded_and_alerted(self, client, db_session, fake_sales, admin_headers, with_order, delivery):
        p = make_product(db_session)
        if with_order:
            oid = intent(client, p).json()["orderId"]
            _age_order(db_session, oid, 20)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=50))
        fake_sales.sales[-1]["externalDelivery"] = delivery

        dry = _reprocess(client, admin_headers)
        assert [(a["action"], a["saleId"]) for a in dry["actions"]] == [("delivered_elsewhere", sid)], dry
        run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert run["summary"] == {"delivered_elsewhere": 1}, run
        assert fake_sales.refunds == []
        client.send_mock.assert_not_called()
        if with_order:
            db_session.expire_all()
            assert db_session.scalar(select(V8Order).where(V8Order.uuid == oid)).status == V8OrderStatus.PENDING
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["ok"] is False and h["reprocess"]["stale"] is False, h
        assert [x["saleId"] for x in h["deliveredElsewhere"]] == [sid], h
        # 다음 실행에서도 그대로(보고만) — 판매가 스캔 범위에 있는 동안 경보가 남는다
        assert _reprocess(client, admin_headers, dry_run=False, scheduled="true")["summary"] == {"delivered_elsewhere": 1}
        assert fake_sales.refunds == []

    def test_delivery_this_iap_received_is_processed_as_before(self, client, db_session, fake_sales, admin_headers):
        """우리가 2xx 로 받은 알림(이벤트 행 있음 — 예: 판매를 안 잡고 풀어 둔 보류)은 예전대로 재처리가 처리한다."""
        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        fake_sales.sales[-1]["externalDelivery"] = _delivered("our-event")
        db_session.add(V8Event(event_id="our-event", verse_id=VERSE, payload={}, result="held_released",
                               processed_at=datetime.now(timezone.utc)))
        db_session.commit()
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("refund_orphan", "refunded")], run
        assert fake_sales.refunds == [sid]

    @pytest.mark.parametrize("delivery", [None, "oops", {"status": "EXHAUSTED", "httpStatus": 500}, {"status": "FAILED"}],
                             ids=["none", "not_dict", "exhausted_500", "failed"])
    def test_without_successful_delivery_unchanged(self, client, db_session, fake_sales, admin_headers, delivery):
        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        fake_sales.sales[-1]["externalDelivery"] = delivery
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("refund_orphan", "refunded")], run
        assert fake_sales.refunds == [sid]


class TestOldBodyLaterSale:
    """🟡2 purchaseId 없는 예전 본문 이벤트가 미처리로 남았다가, 주문을 못 찾은 채 그보다 한참 뒤의 판매(다른 결제)를
    가져가 환불하던 것 — 이벤트 시각 + 허용 오차보다 뒤에 생긴 판매는 이 이벤트의 판매일 수 없다. 붙이지 않고 미룬다."""

    def _old_event(self, db_session, sku, minutes_ago):
        ts = int((datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).timestamp())
        body = {"eventId": "old-body-1", "eventType": "vx_shop.purchase", "verseId": VERSE, "account": PLAYER.address,
                "productId": sku, "quantity": 1, "stage": "PROD", "timestamp": ts}
        db_session.add(V8Event(event_id="old-body-1", verse_id=VERSE, payload=body,
                               created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)))
        db_session.commit()

    def test_later_sale_is_not_taken_and_its_order_gets_it(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        self._old_event(db_session, p.google_sku, 60)  # 판매 1(이미 다른 경로로 처리돼 목록 범위 밖)의 예전 알림
        oid = intent(client, p).json()["orderId"]  # 그 뒤 새 주문 + 결제(판매 2) — 알림 미도착
        _age_order(db_session, oid, 20)
        sid2 = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=15))

        run = _reprocess(client, admin_headers, dry_run=False)
        got = [(a["action"], a.get("result")) for a in run["actions"]]
        assert ("reprocess_event", "sale_after_event") in got, run
        assert fake_sales.refunds == []  # 판매 2 를 '주문 없는 결제'로 환불하지 않는다
        assert ("deliver_orphan", "delivered") in got, run  # 판매 2 는 제 주문에 지급
        db_session.expire_all()
        o = db_session.scalar(select(V8Order).where(V8Order.uuid == oid))
        assert o.status == V8OrderStatus.DELIVERED and o.sale_id == sid2
        ev = db_session.scalar(select(V8Event).where(V8Event.event_id == "old-body-1"))
        assert ev.processed_at is None and ev.sale_id is None  # 운영 확인 대상으로 남는다(health unprocessedEvents)
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert [e["eventId"] for e in h["unprocessedEvents"]] == ["old-body-1"], h

    def test_sale_within_tolerance_is_still_refunded_as_orderless(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        self._old_event(db_session, p.google_sku, 60)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(minutes=59))
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("reprocess_event", "no_order_refunded")], run
        assert fake_sales.refunds == [sid]


class TestOrphanScanIsolation:
    """🟢 판매 단위 처리 전체가 항목 격리(_Guard) 안 — 한 판매의 예외가 실행 전체를 500 으로 끝내지 않는다."""

    def test_one_bad_sale_does_not_stop_the_scan(self, client, db_session, fake_sales, admin_headers, monkeypatch):
        import app.api.v8 as v8mod

        p = make_product(db_session)
        bad = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=2))
        p2 = make_product(db_session, sku="g_pkg_v8test02")
        good = fake_sales.add(p2.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        real = v8mod._orphan_order

        def poison(sess, verse, sale):
            if str(sale.get("id")) == bad:
                raise RuntimeError("poison")
            return real(sess, verse, sale)

        monkeypatch.setattr(v8mod, "_orphan_order", poison)
        run = _reprocess(client, admin_headers, dry_run=False)
        got = {a["saleId"]: (a["action"], a["result"], a.get("error")) for a in run["actions"]}
        assert got == {bad: ("scan_sale", "error", "RuntimeError"), good: ("refund_orphan", "refunded", None)}, run
        assert fake_sales.refunds == [good]

    def test_used_lookup_failure_is_isolated_and_blocks_heartbeat(self, client, db_session, fake_sales, admin_headers,
                                                                  monkeypatch):
        import app.api.v8 as v8mod

        p = make_product(db_session)
        fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        db_session.execute(V8Event.__table__.update().where(V8Event.event_id == "v8:reprocess:heartbeat")
                           .values(processed_at=old))
        db_session.commit()

        def boom(*a, **k):
            raise RuntimeError("db hiccup")

        monkeypatch.setattr(v8mod, "_used_sale_ids", boom)
        run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert run["summary"] == {"scan_sales:error": 1}, run
        assert fake_sales.refunds == []
        h = client.get("/api/admin/v8/health", headers=admin_headers).json()
        assert h["reprocess"]["stale"] is True, h  # 스캔을 못 한 실행은 성공으로 치지 않는다


# ───────────────────────────────────────────── 여섯째 리뷰(12/10) — 요청자 증명·아바타 확인 · 같은 이벤트 동시 처리 · IAP 밖 판매


def _mileage_product(db_session, sku="g_pkg_v8mile"):
    return make_product(db_session, sku=sku, usd=None, vx=None, ptype=ProductType.MILEAGE, mileage=0, mileage_price=100)


def _free_product(db_session, sku="g_pkg_v8free2"):
    return make_product(db_session, sku=sku, usd=None, vx=None, ptype=ProductType.FREE, mileage=0)


def _count(db_session, model, product):
    db_session.expire_all()
    return db_session.scalar(select(func.count(model.id)).where(model.product_id == product.id))


class TestIntentRequesterAuth:
    """🔴 intent 는 V8 게임 토큰(V8 계정)만 보고 몸통의 9c agent 를 믿었다 — 남의 agent 로 그 사람의 마일리지를 쓰거나 무료 한도를
    가져갈 수 있었다(2026-12-07 /purchase/mileage 탈취와 같은 구조). 무료·마일리지는 요청자 증명을 늘 강제하고, 유도 관계·노드
    소유는 결제 전에 강제한다."""

    def test_cannot_spend_another_agents_mileage(self, client, db_session):
        p = _mileage_product(db_session)
        db_session.add(Mileage(agent_addr=AGENT, mileage=1000))
        db_session.commit()
        attacker = ec.generate_private_key(ec.SECP256K1())
        # 공격자가 피해자 agent·아바타를 몸통에 적고 자기 키로 서명 — 자기 V8 계정이든 아니든
        for token in (game_token(), game_token(account=Account.create().address)):
            r = intent(client, p, token=token, auth=requester_token(attacker))
            assert r.status_code == 403 and r.json()["detail"]["code"] == "REQUESTER_FORBIDDEN", r.text
        # 공격자 agent 를 서명자로, 피해자 아바타로 받으려는 시도 — 아바타가 공격자 agent 의 유도 주소가 아니다
        r = intent(client, p, agentAddress=_key_address(attacker), auth=requester_token(attacker))
        assert r.status_code == 400 and r.json()["detail"]["code"] == "AVATAR_NOT_DERIVED", r.text
        assert db_session.scalar(select(Mileage).where(Mileage.agent_addr == AGENT)).mileage == 1000
        assert _count(db_session, Receipt, p) == 0 and _count(db_session, V8Order, p) == 0
        client.send_mock.assert_not_called()
        # 본인 서명이면 차감·지급
        r = intent(client, p)
        assert r.status_code == 200 and r.json()["status"] == "DELIVERED", r.text
        db_session.expire_all()
        assert db_session.scalar(select(Mileage).where(Mileage.agent_addr == AGENT)).mileage == 900
        client.send_mock.assert_called_once()

    def test_free_and_mileage_require_auth_regardless_of_setting(self, client, db_session, v8_config, monkeypatch):
        monkeypatch.setattr(v8_config, "require_requester_auth_for_purchase", False)
        db_session.add(Mileage(agent_addr=AGENT, mileage=1000))
        db_session.commit()
        expired = requester_token(AGENT_KEY, iat=int(time.time()) - 7200)
        for p in (_free_product(db_session), _mileage_product(db_session)):
            for auth in (None, "Bearer not.a.token", expired):
                r = intent(client, p, auth=auth)
                assert r.status_code == 401 and r.json()["detail"]["code"] == "REQUESTER_UNAUTHORIZED", (auth, r.text)
            assert _count(db_session, Receipt, p) == 0 and _count(db_session, V8Order, p) == 0
        client.send_mock.assert_not_called()
        db_session.expire_all()
        assert db_session.scalar(select(Mileage).where(Mileage.agent_addr == AGENT)).mileage == 1000

    def test_paid_follows_the_setting(self, client, db_session, v8_config, monkeypatch):
        """유료는 결제자가 V8 계정이다 — 요청자 증명은 설정(require_requester_auth_for_purchase)을 따른다(기본 꺼짐 = 로그만)."""
        monkeypatch.setattr(v8_config, "require_requester_auth_for_purchase", False)
        assert intent(client, make_product(db_session, sku="g_pkg_v8p1"), auth=None).status_code == 200
        monkeypatch.setattr(v8_config, "require_requester_auth_for_purchase", True)
        p = make_product(db_session, sku="g_pkg_v8p2")
        r = intent(client, p, auth=None)
        assert r.status_code == 401 and r.json()["detail"]["code"] == "REQUESTER_UNAUTHORIZED", r.text
        r = intent(client, p, auth=requester_token(ec.generate_private_key(ec.SECP256K1())))
        assert r.status_code == 403 and r.json()["detail"]["code"] == "REQUESTER_FORBIDDEN", r.text
        assert _count(db_session, V8Order, p) == 0
        assert intent(client, p).status_code == 200

    def test_token_is_passed_through_to_the_free_endpoint(self, client, db_session, v8_config, monkeypatch):
        """intent 가 /free 본체를 직접 부를 때 Authorization 을 넘긴다 — 안 넘기면 안쪽 확인이 늘 '증명 없음'(설정을 켜면 401)."""
        import app.api.purchase as pm

        monkeypatch.setattr(v8_config, "require_requester_auth_for_purchase", True)
        seen = []
        real = pm.check_requester

        def spy(authorization, agent, **kw):
            seen.append((kw["endpoint"], authorization))
            return real(authorization, agent, **kw)

        monkeypatch.setattr(pm, "check_requester", spy)
        auth = requester_token(AGENT_KEY)
        r = intent(client, _free_product(db_session), auth=auth)
        assert r.status_code == 200 and r.json()["status"] == "DELIVERED", r.text
        assert seen == [("POST /purchase/free", auth)]

    def test_non_derived_avatar_rejected_before_payment(self, client, db_session):
        paid, free = make_product(db_session), _free_product(db_session)
        for avatar in ("0x" + "4" * 40, derive_avatar_address("0x" + "2" * 40, 0)):  # 아무 주소 · 다른 agent 의 아바타
            for p in (paid, free):
                r = intent(client, p, avatarAddress=avatar)
                assert r.status_code == 400 and r.json()["detail"]["code"] == "AVATAR_NOT_DERIVED", r.text
        for p in (paid, free):
            assert _count(db_session, V8Order, p) == 0 and _count(db_session, Receipt, p) == 0
        client.send_mock.assert_not_called()

    def test_paid_checks_avatar_owner_on_node_before_payment(self, client, db_session):
        import app.api.purchase as pm
        from shared.enums import PlanetID

        p = make_product(db_session)
        for answer, status, code in [(pm.AVATAR_NOT_OWNED, 403, "AVATAR_NOT_OWNED"),
                                     (pm.AVATAR_NOT_FOUND, 400, "AVATAR_NOT_FOUND"),
                                     (f"{pm.AVATAR_LOOKUP_FAILED} :: ReadTimeout", 503, "AVATAR_LOOKUP_FAILED")]:
            with patch("app.api.purchase.verify_avatar_owner_of", return_value=answer) as owner:
                r = intent(client, p)
            assert r.status_code == status and r.json()["detail"]["code"] == code, r.text
            owner.assert_called_once_with(PlanetID(PLANET.encode()), AGENT, AVATAR)
        assert _count(db_session, V8Order, p) == 0
        r = intent(client, p)  # 본인 소유(픽스처)면 주문
        assert r.status_code == 200 and r.json()["status"] == "PENDING", r.text


def _set_claim(db_session, event_id, token, age_seconds=0):
    db_session.execute(V8Event.__table__.update().where(V8Event.event_id == event_id).values(
        result=f"delivering:{token}", updated_at=datetime.now(timezone.utc) - timedelta(seconds=age_seconds)))
    db_session.commit()


class TestDeliveryClaim:
    """🟡 같은 이벤트를 두 처리기가 동시에 처리 — 영수증 INSERT 커밋에서 잠금이 풀린 뒤 발행 표시 전 구간에 두 번째가 같은 영수증을
    이어 받아(resume) 마일리지 이중 적립·시즌패스 지급+환불이 날 수 있었다. 이벤트를 조건부 UPDATE 로 선점한다."""

    def _transient_once(self, monkeypatch):
        import app.api.purchase as pm

        real = pm.check_required_level
        state = {"n": 0}

        def flaky(sess, receipt, product):
            state["n"] += 1
            if state["n"] == 1:
                raise RuntimeError("node hiccup")  # 영수증 INSERT 뒤·발행 표시 전의 일시 오류
            return real(sess, receipt, product)

        monkeypatch.setattr(pm, "check_required_level", flaky)

    def test_fresh_claim_blocks_and_stale_claim_is_taken_over(self, client, db_session, fake_sales, monkeypatch):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        sid = fake_sales.add(p.google_sku, 299)
        self._transient_once(monkeypatch)
        body = {"purchaseId": int(sid), "clientReference": oid}
        eid = str(uuid4())
        w, _ = webhook_request(client, sku=p.google_sku, event_id=eid, extra=body)
        assert w.status_code == 503 and w.json()["result"] == "delivery_error", w.text
        ev = db_session.scalar(select(V8Event).where(V8Event.event_id == eid))
        db_session.refresh(ev)
        assert ev.result is None and ev.processed_at is None  # 일시 오류는 자기 선점을 지운다(재시도가 유예를 안 기다림)

        _set_claim(db_session, eid, "other-handler")  # 다른 처리기가 방금 선점
        w, _ = webhook_request(client, sku=p.google_sku, event_id=eid, extra=body)
        assert w.status_code == 503 and w.json()["result"] == "delivery_in_progress", w.text
        client.send_mock.assert_not_called()
        db_session.refresh(ev)
        assert ev.result == "delivering:other-handler"  # 남의 선점은 건드리지 않는다

        _set_claim(db_session, eid, "other-handler", age_seconds=300)  # 그 처리기가 죽었다(유예 지남) → 넘겨받는다
        w, _ = webhook_request(client, sku=p.google_sku, event_id=eid, extra=body)
        assert w.status_code == 200 and w.json()["result"] == "delivered", w.text
        client.send_mock.assert_called_once()
        assert db_session.scalar(select(Mileage).where(Mileage.agent_addr == AGENT)).mileage == 48

    def test_claim_lost_before_publish_does_not_publish(self, client, db_session, fake_sales, monkeypatch):
        """선점을 넘겨받긴 뒤에도 앞 처리기는 발행 직전 확인(_check_v8_claim)에서 멈춘다."""
        import app.api.purchase as pm

        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        sid = fake_sales.add(p.google_sku, 299)
        eid = str(uuid4())
        real = pm.check_required_level
        state = {"n": 0}

        def taken_over(sess, receipt, product):
            state["n"] += 1
            if state["n"] == 1:  # 이 처리기가 멈춘 사이 다른 처리기가 선점을 가져갔다
                sess.execute(V8Event.__table__.update().where(V8Event.event_id == eid)
                             .values(result="delivering:newer-handler"))
            return real(sess, receipt, product)

        monkeypatch.setattr(pm, "check_required_level", taken_over)
        body = {"purchaseId": int(sid), "clientReference": oid}
        w, _ = webhook_request(client, sku=p.google_sku, event_id=eid, extra=body)
        assert w.status_code == 503 and w.json()["result"] == "delivery_in_progress", w.text
        client.send_mock.assert_not_called()
        r = db_session.scalar(select(Receipt).where(Receipt.order_id == f"v8:{VERSE}:{sid}"))
        assert r.tx_status is None and not pm.v8_publish_attempted(r)
        w, _ = webhook_request(client, sku=p.google_sku, event_id=eid, extra=body)
        assert w.status_code == 200 and w.json()["result"] == "delivered", w.text
        client.send_mock.assert_called_once()


class TestTwoHandlersRace:
    """같은 이벤트를 **두 커넥션**에서 동시에(실제 커밋) — 처리기 A 를 영수증 INSERT 뒤·발행 전(`check_required_level`)에 세워 두고
    B 를 돌린다. 선점이 없을 때의 실측: B 가 진행 중인 영수증을 이어 받아 발행·지급하고(delivered), A 는 깨어난 뒤 발행 단계에서
    오류로 끝났다(delivery_error) — A 가 다른 경로(거절)로 빠졌으면 같은 판매를 지급하고 환불까지 할 수 있었다."""

    @staticmethod
    def _order(db_engine, fake_sales):
        """실제 커밋하는 상품·주문·판매와 웹훅 본문. 끝나면 `cleanup()` 으로 지운다."""
        from sqlalchemy import delete
        from sqlalchemy.orm import Session

        key = ec.generate_private_key(ec.SECP256K1())
        agent = _key_address(key)
        account = Account.create().address.lower()
        sku = f"g_pkg_v8race{uuid4().hex[:8]}"
        eid = f"race-{uuid4()}"
        setup = Session(db_engine)
        ids = {"product": None, "order": None}

        def cleanup():
            setup.rollback()
            setup.execute(delete(V8Event).where(V8Event.event_id == eid))
            if ids["order"] is not None:
                setup.execute(delete(V8Order).where(V8Order.id == ids["order"]))
            if ids["product"] is not None:
                setup.execute(delete(Receipt).where(Receipt.product_id == ids["product"]))
                setup.execute(delete(Product).where(Product.id == ids["product"]))
            setup.execute(delete(Mileage).where(Mileage.agent_addr == agent))
            setup.commit()
            setup.close()

        try:
            p = Product(name=sku, google_sku=sku, apple_sku=sku + "_a", apple_sku_k=sku + "_k", product_type=ProductType.IAP,
                        active=True, size=ProductAssetUISize.ONE_BY_ONE, path=f"test/{sku}.png", l10n_key=sku.upper(),
                        mileage=48)
            setup.add(p)
            setup.commit()
            ids["product"] = p.id
            order = V8Order(verse_id=VERSE, v8_account=account, product_id=p.id, sku=sku, agent_addr=agent,
                            avatar_addr=derive_avatar_address(agent, 0), planet_id=PLANET, price_vx=299,
                            status=V8OrderStatus.PENDING, expires_at=datetime.now(timezone.utc) + timedelta(minutes=30))
            setup.add(order)
            setup.commit()
            ids["order"] = order.id
            sid = fake_sales.add(sku, 299, account=account)
        except Exception:
            cleanup()
            raise
        body = {"eventId": eid, "eventType": "vx_shop.purchase", "verseId": VERSE, "account": account,
                "productId": sku, "quantity": 1, "stage": "PROD", "timestamp": int(time.time()),
                "purchaseId": int(sid), "clientReference": str(order.uuid)}
        return {"setup": setup, "body": body, "eid": eid, "agent": agent, "product_id": ids["product"],
                "order_id": ids["order"], "cleanup": cleanup}

    @staticmethod
    def _run(db_engine, body, results, name):
        from sqlalchemy.orm import Session

        from app.api.v8 import process_event

        s = Session(db_engine)
        try:
            r = process_event(s, dict(body))
            results[name] = (r.status_code, json.loads(r.body)["result"])
        except Exception as e:  # noqa: BLE001
            results[name] = ("raised", repr(e))
        finally:
            s.close()

    def _pause_a(self, monkeypatch, on_wake=None):
        """처리기 A 를 `check_required_level` 에서 세운다. 깨어나면 `on_wake(sess, receipt)` 를 먼저 부른다."""
        import threading

        import app.api.purchase as pm

        reached, release = threading.Event(), threading.Event()
        real_level = pm.check_required_level

        def paused(sess, receipt, product):
            if threading.current_thread().name == "handler-a":
                reached.set()
                assert release.wait(20)
                if on_wake is not None:
                    on_wake(sess, receipt)
            return real_level(sess, receipt, product)

        monkeypatch.setattr(pm, "check_required_level", paused)
        return reached, release

    def _check_delivered_once(self, db_engine, ctx, send_mock, fake_sales):
        from sqlalchemy.orm import Session

        assert send_mock.call_count == 1
        assert fake_sales.refunds == []
        check = Session(db_engine)
        try:
            assert check.scalar(select(Mileage.mileage).where(Mileage.agent_addr == ctx["agent"])) == 48
            assert check.scalar(select(func.count(Receipt.id)).where(Receipt.product_id == ctx["product_id"])) == 1
            r = check.scalar(select(Receipt).where(Receipt.product_id == ctx["product_id"]))
            assert r.status == ReceiptStatus.VALID
            o = check.get(V8Order, ctx["order_id"])
            assert o.status == V8OrderStatus.DELIVERED, o.msg
            ev = check.scalar(select(V8Event).where(V8Event.event_id == ctx["eid"]))
            assert (ev.result, ev.processed_at is not None) == ("delivered", True)
        finally:
            check.close()

    def test_same_event_from_two_connections_delivers_once(self, db_engine, v8_config, fake_sales, monkeypatch):
        """A 가 선점을 쥔 채 멈춰 있으면(유예 안) B 는 503 으로 물러나고, A 가 깨어나 혼자 지급한다."""
        import threading

        from sqlalchemy.orm import Session

        import app.api.purchase as pm
        from app.api.v8 import process_event

        ctx = self._order(db_engine, fake_sales)
        try:
            reached, release = self._pause_a(monkeypatch)
            send = patch.object(pm, "send_to_worker", return_value="task-1")
            send_mock = send.start()
            results = {}
            try:
                t = threading.Thread(target=self._run, args=(db_engine, ctx["body"], results, "a"), name="handler-a")
                t.start()
                assert reached.wait(20), "handler A never reached the pause point"
                self._run(db_engine, ctx["body"], results, "b")
                release.set()
                t.join(30)
            finally:
                release.set()
                send.stop()

            assert results["b"] == (503, "delivery_in_progress"), results
            assert results["a"] == (200, "delivered"), results
            self._check_delivered_once(db_engine, ctx, send_mock, fake_sales)
            check = Session(db_engine)
            try:  # 세 번째(늦은 재전달)는 이미 처리된 이벤트
                r3 = process_event(check, dict(ctx["body"]))
                assert json.loads(r3.body) == {"result": "delivered", "duplicate": True}
            finally:
                check.close()
        finally:
            ctx["cleanup"]()

    @pytest.mark.parametrize("a_wakes_into", ["publish", "raise_error_reject", "plain_value_error"])
    def test_takeover_after_grace_while_first_handler_alive(self, db_engine, v8_config, fake_sales, monkeypatch,
                                                            a_wakes_into):
        """🟡 유예가 지나 B 가 선점을 넘겨받은 뒤 A 가 살아서 깨어난다 — A 는 발행(`_check_v8_claim`)도, 거절 커밋(`raise_error`)도,
        주문 FAILED·환불(`_renew_claim`)도 하지 않고 503 으로 물러난다. 지급은 B 한 번, 환불 없음. 고치기 전 `raise_error_reject`
        는 A 가 영수증 REQUIRED_LEVEL·주문 REFUNDED 로 VX 를 돌려주고 B 는 지급해 지급+환불이 같이 났다."""
        import threading

        import app.api.purchase as pm

        def on_wake(sess, receipt):
            if a_wakes_into == "raise_error_reject":  # 레벨 미달·조회 실패처럼 raise_error 로 거절
                receipt.status = ReceiptStatus.REQUIRED_LEVEL
                receipt.msg = "stale reject"
                pm.raise_error(sess, receipt, ValueError("stale reject"))
            elif a_wakes_into == "plain_value_error":  # raise_error 를 거치지 않는 거절(웹훅의 ValueError 분기)
                raise ValueError("stale reject")

        ctx = self._order(db_engine, fake_sales)
        try:
            reached, release = self._pause_a(monkeypatch, on_wake)
            send = patch.object(pm, "send_to_worker", return_value="task-1")
            send_mock = send.start()
            results = {}
            try:
                ta = threading.Thread(target=self._run, args=(db_engine, ctx["body"], results, "a"), name="handler-a")
                ta.start()
                assert reached.wait(20), "handler A never reached the pause point"
                setup = ctx["setup"]  # A 의 선점이 유예를 넘긴 것으로(A 는 살아서 멈춰 있다)
                setup.execute(V8Event.__table__.update().where(V8Event.event_id == ctx["eid"])
                              .values(updated_at=datetime.now(timezone.utc) - timedelta(seconds=300)))
                setup.commit()
                tb = threading.Thread(target=self._run, args=(db_engine, ctx["body"], results, "b"), name="handler-b")
                tb.start()
                tb.join(1.5)  # B 가 넘겨받아 A 가 쥔 영수증 쪽에서 기다리게
                release.set()
                ta.join(30)
                tb.join(30)
            finally:
                release.set()
                send.stop()

            assert results["a"] == (503, "delivery_in_progress"), results
            assert results["b"] == (200, "delivered"), results
            self._check_delivered_once(db_engine, ctx, send_mock, fake_sales)
        finally:
            ctx["cleanup"]()


class TestManualReprocessLock:
    def test_manual_run_takes_the_scheduled_lock(self, client, db_session, fake_sales, admin_headers, db_engine):
        """🟡 수동 재처리(dry_run=false)도 정기 실행과 같은 advisory lock — 겹쳐 같은 항목을 두 번 처리하지 않는다. 드라이런은 잠금 없이."""
        import app.api.v8 as v8mod
        from sqlalchemy import text as sqltext

        p = make_product(db_session)
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        hb_before = db_session.scalar(select(V8Event.processed_at).where(V8Event.event_id == "v8:reprocess:heartbeat"))
        with db_engine.connect() as holder:
            assert holder.execute(sqltext("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": v8mod.REPROCESS_LOCK_KEY}).scalar()
            try:
                r = _reprocess(client, admin_headers, dry_run=False)
                assert r["skipped"] == "already_running" and fake_sales.refunds == [], r
                dry = _reprocess(client, admin_headers, dry_run=True)
                assert [a["action"] for a in dry["actions"]] == ["refund_orphan"], dry
            finally:
                holder.execute(sqltext("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": v8mod.REPROCESS_LOCK_KEY})
        r = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in r["actions"]] == [("refund_orphan", "refunded")], r
        assert fake_sales.refunds == [sid]
        db_session.expire_all()
        # 수동 실행은 정기 실행 성공 기록(heartbeat)을 쓰지 않는다
        assert db_session.scalar(select(V8Event.processed_at).where(V8Event.event_id == "v8:reprocess:heartbeat")) == hb_before


class TestReprocessDedicatedConnection:
    def test_engine_bound_session_takes_lock_on_its_own_connection(self, db_engine, v8_config, monkeypatch):
        """운영처럼 세션이 Engine 에 묶여 있으면 advisory lock 을 전용 커넥션에서 잡고(세션 커넥션과 다름) 끝나면 풀고 닫는다."""
        import app.api.v8 as v8mod
        from sqlalchemy import text as sqltext
        from sqlalchemy.orm import Session

        seen = {}

        def fake_reprocess(sess, dry_run, stale_minutes, orphan_hours, scheduled):
            # 같은 백엔드면 advisory lock 은 재진입되어 True — False 면 다른(전용) 커넥션이 쥐고 있다
            seen["session_can_lock"] = sess.execute(sqltext("SELECT pg_try_advisory_lock(hashtext(:k))"),
                                                    {"k": v8mod.REPROCESS_LOCK_KEY}).scalar()
            seen["checked_out"] = db_engine.pool.checkedout()
            return {"dryRun": dry_run, "actions": [], "summary": {}}

        monkeypatch.setattr(v8mod, "_reprocess", fake_reprocess)
        base = db_engine.pool.checkedout()
        sess = Session(bind=db_engine)
        try:
            assert isinstance(sess.get_bind(), type(db_engine))
            out = v8mod.v8_reprocess(dry_run=False, stale_minutes=15, orphan_hours=24, scheduled=False, sess=sess)
            assert out["actions"] == [] and "skipped" not in out
            assert seen["session_can_lock"] is False
            assert seen["checked_out"] == base + 2  # 세션 커넥션 + 전용 커넥션
        finally:
            sess.rollback()
            sess.execute(sqltext("SELECT pg_advisory_unlock_all()"))  # 실패했을 때 세션 커넥션이 잠금을 쥔 채 풀로 돌아가지 않게
            sess.close()
        assert db_engine.pool.checkedout() == base  # 전용 커넥션은 닫혔다
        with db_engine.connect() as c:  # 잠금도 풀렸다
            assert c.execute(sqltext("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": v8mod.REPROCESS_LOCK_KEY}).scalar()
            c.execute(sqltext("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": v8mod.REPROCESS_LOCK_KEY})


class TestNonIapSales:
    """🟡 IAP 상품 SKU 가 아닌 판매(같은 verse 상점의 다른 항목)는 이 IAP 가 환불할 판매가 아니다 — 보고만."""

    SKU = "vx_shop_hat01"  # Product.google_sku 에 없는 V8 상점 항목

    @staticmethod
    def _health(client, admin_headers):
        return client.get("/api/admin/v8/health", headers=admin_headers).json()

    @staticmethod
    def _ack(client, admin_headers, event_id, dry_run):
        return client.post(f"/api/admin/v8/non-iap-sales/{event_id}/ack?reason=hat%20item%20off&"
                           f"dry_run={'true' if dry_run else 'false'}", headers=admin_headers)

    def test_orphan_non_iap_sale_is_recorded_once_and_acked(self, client, db_session, fake_sales, admin_headers, monkeypatch):
        """알림 미도착 스캔 — 판매를 이벤트 행으로 한 번 남기고(로그 한 번), 다음 실행부터는 다시 보지 않는다. health 는 시간 창
        없이 확인 안 된 것을 보고하고, 운영자 확인(ack)으로 내린다."""
        import app.api.v8 as v8mod

        logged = []
        real_error = v8mod.logger.error
        monkeypatch.setattr(v8mod.logger, "error", lambda msg, *a, **k: (logged.append(msg), real_error(msg, *a, **k))[1])
        sid = fake_sales.add(self.SKU, 500, created=datetime.now(timezone.utc) - timedelta(hours=1))
        dry = _reprocess(client, admin_headers, dry_run=True)
        assert [(a["action"], a["saleId"]) for a in dry["actions"]] == [("not_iap_sku", sid)], dry
        assert db_session.scalar(select(func.count(V8Event.id)).where(V8Event.sale_id == sid)) == 0  # 드라이런은 안 남긴다

        run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert [(a["action"], a["saleId"], a.get("result")) for a in run["actions"]] == [("not_iap_sku", sid, "recorded")], run
        run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert run["actions"] == [], run  # 이미 '쓴 판매' — 다시 보지 않는다
        assert fake_sales.refunds == []
        assert len([m for m in logged if "[V8_NOT_IAP_SKU]" in m]) == 1, logged
        eid = f"not-iap:{VERSE}:{sid}"
        ev = db_session.scalar(select(V8Event).where(V8Event.sale_id == sid))
        assert (ev.event_id, ev.result, ev.processed_at is not None) == (eid, "not_iap_sku", True)
        hb = db_session.scalar(select(V8Event).where(V8Event.event_id == "v8:reprocess:heartbeat"))
        assert "nonIapSales" not in (hb.payload or {})

        h = self._health(client, admin_headers)
        assert h["ok"] is False and [(x["eventId"], x["saleId"], x["productId"]) for x in h["nonIapSales"]] == \
            [(eid, sid, self.SKU)], h
        # 시간 창이 없다 — 오래된 것도 확인 전까지 남는다
        ev.created_at = datetime.now(timezone.utc) - timedelta(days=30)
        db_session.commit()
        assert [x["eventId"] for x in self._health(client, admin_headers)["nonIapSales"]] == [eid]

        r = self._ack(client, admin_headers, eid, dry_run=True)
        assert r.status_code == 200 and r.json()["result"] == "not_iap_sku_acked: hat item off", r.text
        assert [x["eventId"] for x in self._health(client, admin_headers)["nonIapSales"]] == [eid]  # 드라이런은 그대로
        r = self._ack(client, admin_headers, eid, dry_run=False)
        assert r.status_code == 200, r.text
        h = self._health(client, admin_headers)
        assert h["nonIapSales"] == [] and h["ok"] is True, h
        db_session.expire_all()
        assert db_session.scalar(select(V8Event.sale_id).where(V8Event.event_id == eid)) == sid  # 행·판매는 남는다
        assert _reprocess(client, admin_headers, dry_run=False)["actions"] == []
        assert self._ack(client, admin_headers, eid, dry_run=False).status_code == 409  # 두 번 확인 안 함
        assert self._ack(client, admin_headers, "no-such-event", dry_run=True).status_code == 404

    def test_ack_refuses_other_events(self, client, db_session, fake_sales, admin_headers):
        p = make_product(db_session)
        oid = intent(client, p).json()["orderId"]
        sid = fake_sales.add(p.google_sku, 299)
        w, eid = webhook_request(client, sku=p.google_sku, extra={"purchaseId": int(sid), "clientReference": oid})
        assert w.json()["result"] == "delivered", w.text
        r = self._ack(client, admin_headers, eid, dry_run=False)
        assert r.status_code == 409, r.text

    def test_webhook_for_non_iap_sale_is_reported_not_refunded(self, client, db_session, fake_sales, admin_headers):
        sid = fake_sales.add(self.SKU, 500, created=datetime.now(timezone.utc) - timedelta(hours=1))
        w, eid = webhook_request(client, sku=self.SKU, extra={"purchaseId": int(sid)})
        assert w.status_code == 200 and w.json()["result"] == "not_iap_sku", w.text
        assert fake_sales.refunds == []
        ev = db_session.scalar(select(V8Event).where(V8Event.event_id == eid))
        assert ev.processed_at is not None and ev.sale_id == sid  # 판매를 이 이벤트에 남겨 알림 미도착 스캔이 다시 안 본다
        run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert run["actions"] == [], run
        h = self._health(client, admin_headers)
        assert h["ok"] is False and [(x["eventId"], x["saleId"]) for x in h["nonIapSales"]] == [(eid, sid)], h
        assert self._ack(client, admin_headers, eid, dry_run=False).status_code == 200
        assert self._health(client, admin_headers)["nonIapSales"] == []

    def test_webhook_after_scan_recorded_does_not_report_twice(self, client, db_session, fake_sales, admin_headers):
        """스캔이 먼저 남긴 판매의 알림이 늦게 오면 — 같은 판매를 두 번 보고하지 않는다."""
        sid = fake_sales.add(self.SKU, 500, created=datetime.now(timezone.utc) - timedelta(hours=1))
        run = _reprocess(client, admin_headers, dry_run=False, scheduled="true")
        assert [a.get("result") for a in run["actions"]] == ["recorded"], run
        w, eid = webhook_request(client, sku=self.SKU, extra={"purchaseId": int(sid)})
        assert w.status_code == 200 and w.json()["result"] == "sale_already_handled", w.text
        assert [x["eventId"] for x in self._health(client, admin_headers)["nonIapSales"]] == [f"not-iap:{VERSE}:{sid}"]
        assert fake_sales.refunds == []

    def test_inactive_iap_product_sale_is_still_refunded(self, client, db_session, fake_sales, admin_headers):
        """판매 뒤에 꺼진 IAP 상품은 여전히 IAP 상품 — 주문 없는 판매는 예전대로 환불."""
        p = make_product(db_session, sku="g_pkg_v8off")
        p.active = False
        db_session.commit()
        sid = fake_sales.add(p.google_sku, 299, created=datetime.now(timezone.utc) - timedelta(hours=1))
        run = _reprocess(client, admin_headers, dry_run=False)
        assert [(a["action"], a["result"]) for a in run["actions"]] == [("refund_orphan", "refunded")], run
        assert fake_sales.refunds == [sid]
