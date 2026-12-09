"""구매 계열 엔드포인트의 주소 검증·아바타 소유 확인 회귀 테스트.

## 배경 (2026-12-07)

누군가 가짜 주소(agent 0x1111…, avatar 0x2222…)와 주입 문자열(avatar `0x2222…") { level }`,
agent `0xx'y`)로 IAP API 를 두드렸다. 가짜 아바타로 마일리지 구매가 VALID 가 되어 마일리지 160 이
차감되고, 지급 tx 는 FailedLoadStateException 으로 실패했다(receipt 3008441).

## 고정하는 계약

1. agent/avatar 주소가 `^0x[0-9a-fA-F]{40}$` 가 아니면 지급·마일리지 처리 **전에** 거절한다.
   영수증을 먼저 만드는 엔드포인트(/request·/free·/mileage)는 지금처럼 INVALID + msg 로 남기고,
   영수증이 없는 곳(/log·redeem)은 경고 로그를 남긴다.
2. 헤드리스 GraphQL 에 사용자 입력을 문자열로 끼우지 않는다(variables 로 넘긴다).
3. 마일리지 구매는 차감 전에 아바타가 체인에 있고 그 agent 소유인지 확인한다.
   노드 조회가 실패하면 차감하지 않는다.

실행: 리포 루트에서 `PYTHONPATH=apps/api:apps/shared pytest tests/api/test_address_validation.py`
"""

import json
import os
import sys

import pytest
import requests
from fastapi import HTTPException
from shared.enums import (
    PackageName,
    PlanetID,
    ProductAssetUISize,
    ProductType,
    ReceiptStatus,
    Store,
)
from shared.models.mileage import Mileage
from shared.models.product import Product
from shared.models.receipt import Receipt
from shared.schemas.receipt import FreeReceiptSchema, ReceiptSchema

API_ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "apps", "api")

AGENT = "0x12345678901234567890123456789012345678ab"
AVATAR = "0x0987654321098765432109876543210987654321"
OTHER_AGENT = "0x1111111111111111111111111111111111111111"
PLANET = PlanetID.ODIN_INTERNAL  # config.gql_url_map 기본값에 있는 플래닛

# 12/7 실제로 들어온 값들
INJECTED_AVATAR = '0x2222222222222222222222222222222222222222") { level }'
INJECTED_AGENT = "0xx'y"

BAD_ADDRESSES = [
    pytest.param(INJECTED_AGENT, AVATAR, id="agent-injection"),
    pytest.param(AGENT, INJECTED_AVATAR, id="avatar-injection"),
    pytest.param(AGENT, "0x" + "2" * 39, id="avatar-too-short"),
    pytest.param(AGENT + "0", AVATAR, id="agent-too-long"),
    pytest.param(AGENT, "0x" + "g" * 40, id="avatar-not-hex"),
]


@pytest.fixture(scope="module")
def purchase_api():
    sys.path.insert(0, API_ROOT)
    try:
        from app.api import purchase
    finally:
        sys.path.remove(API_ROOT)
    return purchase


@pytest.fixture(scope="module")
def redeem_api():
    sys.path.insert(0, API_ROOT)
    try:
        from app.api import redeem
    finally:
        sys.path.remove(API_ROOT)
    return redeem


class FakeSession:
    """`scalar` 는 미리 준 값을 차례로 돌려준다(다 쓰면 None)."""

    def __init__(self, *scalars):
        self._scalars = list(scalars)
        self.added = []
        self.commits = 0
        self.scalar_calls = 0

    def scalar(self, *_a, **_kw):
        self.scalar_calls += 1
        return self._scalars.pop(0) if self._scalars else None

    def execute(self, *_a, **_kw):
        return None

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def refresh(self, *_a, **_kw):
        pass

    def receipts(self):
        return [x for x in self.added if isinstance(x, Receipt)]


HEADLESS_SECRET = "test-headless-secret"


def forbid_gql_client(*_a, **_kw):
    """`GQL(...)` 생성자는 헤드리스 스키마를 통째로 받아온다(timeout 없음). 토큰만 필요한
    구매 경로에서 만들면 매 요청이 introspection 을 한다 — 만들면 실패시킨다."""
    raise AssertionError("purchase path must not construct a GQL client")


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


def avatar_response(agent_address):
    """헤드리스 `stateQuery.avatar` 응답. agent_address=None 이면 아바타가 없을 때의 실제 모양."""
    if agent_address is None:
        return FakeResponse(
            {
                "data": {"stateQuery": {"avatar": None}},
                "errors": [
                    {"message": "Error trying to resolve field 'agentAddress'."}
                ],
            }
        )
    return FakeResponse(
        {"data": {"stateQuery": {"avatar": {"agentAddress": agent_address}}}}
    )


@pytest.fixture
def node(monkeypatch, purchase_api):
    """헤드리스 호출을 가로채 기록한다. `node.reply` 로 응답(또는 예외)을 정한다."""

    class Node:
        reply = avatar_response(AGENT)
        calls = []

        def post(self, url, json=None, headers=None, timeout=None, **_kw):
            self.calls.append(
                {"url": url, "json": json, "headers": headers, "timeout": timeout}
            )
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

    import shared._graphql

    n = Node()
    n.calls = []
    monkeypatch.setattr(shared._graphql.GQL, "__init__", forbid_gql_client)
    monkeypatch.setattr(purchase_api.config, "headless_jwt_secret", HEADLESS_SECRET)
    monkeypatch.setattr(purchase_api.requests, "post", n.post)
    return n


@pytest.fixture
def worker(monkeypatch, purchase_api):
    sent = []
    monkeypatch.setattr(
        purchase_api,
        "send_to_worker",
        lambda name, msg: sent.append((name, msg)) or "task",
    )
    return sent


def make_product(product_type, **kw):
    return Product(
        id=1,
        name="test product",
        google_sku="g_test_sku",
        apple_sku="a_test_sku",
        apple_sku_k="a_test_sku_k",
        product_type=product_type,
        active=True,
        size=ProductAssetUISize.ONE_BY_ONE,
        path="test.png",
        l10n_key="TEST",
        mileage=kw.pop("mileage", 0),
        mileage_price=kw.pop("mileage_price", None),
        **kw,
    )


def free_schema(agent=AGENT, avatar=AVATAR):
    return FreeReceiptSchema(
        sku="g_test_sku",
        agentAddress=agent,
        avatarAddress=avatar,
        store=Store.TEST,
        planetId=PLANET.value.decode(),
    )


# ---------------------------------------------------------------- 주소 형식 판정


@pytest.mark.parametrize(
    "addr, ok",
    [
        (AGENT, True),
        ("0xABCDEFabcdef1234567890123456789012345678", True),
        (INJECTED_AGENT, False),
        (INJECTED_AVATAR, False),
        ("0x" + "1" * 39, False),
        ("0x" + "1" * 41, False),
        ("1" * 40, False),  # 0x 없는 값은 format_addr 를 거친 뒤에 판정한다
        ("0x" + "1" * 40 + "\n", False),  # `$` 가 끝 개행을 허용하지 않아야 한다
        ("", False),
        (None, False),
    ],
)
def test_is_valid_address(addr, ok):
    from shared.utils.address import is_valid_address

    assert is_valid_address(addr) is ok


# ---------------------------------------------------------------- /mileage


def call_mileage(purchase_api, sess, schema):
    return purchase_api.mileage_product(
        schema, x_iap_packagename=PackageName.NINE_CHRONICLES_M, sess=sess
    )


@pytest.fixture
def mileage_setup(monkeypatch, purchase_api):
    """마일리지 160 짜리 상품과 잔액 500 인 지갑."""
    product = make_product(ProductType.MILEAGE, mileage_price=160)
    wallet = Mileage(agent_addr=AGENT, mileage=500)
    monkeypatch.setattr(purchase_api, "get_mileage", lambda _sess, _addr: wallet)
    return product, wallet


@pytest.mark.parametrize("agent, avatar", BAD_ADDRESSES)
def test_mileage_rejects_malformed_address_before_deducting(
    purchase_api, mileage_setup, node, worker, agent, avatar
):
    product, wallet = mileage_setup
    sess = FakeSession(product)

    with pytest.raises(ValueError):
        call_mileage(purchase_api, sess, free_schema(agent, avatar))

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert "address" in receipt.msg.lower()
    assert wallet.mileage == 500
    assert worker == []
    assert node.calls == []  # 형식이 틀리면 노드까지 가지도 않는다


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(avatar_response(None), id="avatar-not-on-chain"),
        pytest.param(avatar_response(OTHER_AGENT), id="avatar-of-other-agent"),
        pytest.param(requests.ConnectionError("node down"), id="node-unreachable"),
        pytest.param(FakeResponse({"message": "bad gateway"}, 502), id="node-502"),
        pytest.param(FakeResponse({"data": None}), id="node-no-data"),
    ],
)
def test_mileage_rejects_unverified_avatar_without_deducting(
    purchase_api, mileage_setup, node, worker, reply
):
    product, wallet = mileage_setup
    node.reply = reply
    sess = FakeSession(product)

    with pytest.raises(ValueError):
        call_mileage(purchase_api, sess, free_schema())

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert receipt.msg
    assert wallet.mileage == 500
    assert receipt.mileage_change in (None, 0)
    assert worker == []
    assert len(node.calls) == 1


def test_mileage_owned_avatar_is_deducted_and_sent(
    purchase_api, mileage_setup, node, worker
):
    product, wallet = mileage_setup
    # 헤드리스는 체크섬(대소문자 섞인) 주소를 돌려준다
    node.reply = avatar_response(AGENT[:-2] + "AB")
    sess = FakeSession(product)

    receipt = call_mileage(purchase_api, sess, free_schema())

    assert receipt.status == ReceiptStatus.VALID
    assert wallet.mileage == 340
    assert len(worker) == 1

    # 주소는 문자열에 끼우지 않고 variables 로 넘긴다
    body = node.calls[0]["json"]
    assert AVATAR not in body["query"]
    assert body["variables"] == {"avatarAddress": AVATAR}


def test_avatar_owner_check_signs_token_without_gql_client(
    purchase_api, mileage_setup, node, worker
):
    """소유 확인은 질의 한 번이 전부여야 한다 — `GQL(...)` 생성자(스키마 introspection,
    timeout 없음)를 거치지 않고 헤드리스 JWT 를 직접 만들어 붙인다."""
    import jwt

    product, _wallet = mileage_setup
    sess = FakeSession(product)

    call_mileage(purchase_api, sess, free_schema())  # GQL 을 만들면 AssertionError

    assert len(node.calls) == 1
    call = node.calls[0]
    assert call["timeout"] is not None
    scheme, token = call["headers"]["Authorization"].split(" ", 1)
    assert scheme == "Bearer"
    claims = jwt.decode(token, HEADLESS_SECRET, algorithms=["HS256"])
    assert claims["iss"] == "planetariumhq.com"
    assert claims["exp"] > claims["iat"]


def test_mileage_not_enough_balance_does_not_query_node(
    purchase_api, mileage_setup, node, worker
):
    """`/mileage` 는 무인증이다. 잔액이 모자라는 요청은 DB 에서 끝나고 헤드리스까지 가지 않는다."""
    product, wallet = mileage_setup
    wallet.mileage = 100
    sess = FakeSession(product)

    with pytest.raises(ValueError):
        call_mileage(purchase_api, sess, free_schema())

    assert sess.receipts()[0].status == ReceiptStatus.NOT_ENOUGH_MILEAGE
    assert wallet.mileage == 100
    assert node.calls == []
    assert worker == []


def test_mileage_purchase_limit_exceeded_does_not_query_node(
    purchase_api, monkeypatch, node, worker
):
    product = make_product(ProductType.MILEAGE, mileage_price=160, daily_limit=1)
    wallet = Mileage(agent_addr=AGENT, mileage=500)
    monkeypatch.setattr(purchase_api, "get_mileage", lambda _sess, _addr: wallet)
    monkeypatch.setattr(purchase_api, "get_purchase_count", lambda *_a, **_kw: 5)
    sess = FakeSession(product)

    with pytest.raises(ValueError):
        call_mileage(purchase_api, sess, free_schema())

    assert sess.receipts()[0].status == ReceiptStatus.PURCHASE_LIMIT_EXCEED
    assert wallet.mileage == 500
    assert node.calls == []
    assert worker == []


# ---------------------------------------------------------------- /free


@pytest.mark.parametrize("agent, avatar", BAD_ADDRESSES)
def test_free_rejects_malformed_address(purchase_api, worker, agent, avatar):
    sess = FakeSession(make_product(ProductType.FREE))

    with pytest.raises(ValueError):
        purchase_api.free_product(
            free_schema(agent, avatar),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert "address" in receipt.msg.lower()
    assert worker == []


def call_free(purchase_api, sess, schema):
    return purchase_api.free_product(
        schema, x_iap_packagename=PackageName.NINE_CHRONICLES_M, sess=sess
    )


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(avatar_response(None), id="avatar-not-on-chain"),
        pytest.param(avatar_response(OTHER_AGENT), id="avatar-of-other-agent"),
        pytest.param(requests.ConnectionError("node down"), id="node-unreachable"),
    ],
)
def test_free_rejects_unverified_avatar(purchase_api, node, worker, reply):
    """남의 agent 로 무료 상품을 받아 내 아바타로 보내는 길(12/7 `/mileage` 와 같은 구조)을 막는다."""
    node.reply = reply
    sess = FakeSession(make_product(ProductType.FREE))

    with pytest.raises(ValueError):
        call_free(purchase_api, sess, free_schema())

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert receipt.msg
    assert worker == []
    assert len(node.calls) == 1


def test_free_owned_avatar_is_sent(purchase_api, node, worker):
    node.reply = avatar_response(AGENT[:-2] + "AB")
    sess = FakeSession(make_product(ProductType.FREE))

    receipt = call_free(purchase_api, sess, free_schema())

    assert receipt.status == ReceiptStatus.VALID
    assert len(worker) == 1
    assert node.calls[0]["json"]["variables"] == {"avatarAddress": AVATAR}


# ---------------------------------------------------------------- /request


def request_schema(agent, avatar):
    return ReceiptSchema(
        store=Store.TEST,
        data=json.dumps(
            {"productId": 1, "orderId": "order-addr-test", "purchaseTime": 1790000000}
        ),
        agentAddress=agent,
        avatarAddress=avatar,
        planetId=PLANET.value.decode(),
    )


@pytest.mark.parametrize("agent, avatar", BAD_ADDRESSES)
def test_request_rejects_malformed_address(purchase_api, worker, agent, avatar):
    # scalar 1회차: 같은 주문 영수증 없음, 2회차: 상품
    sess = FakeSession(None, make_product(ProductType.IAP))

    with pytest.raises(ValueError):
        purchase_api.request_product(
            request_schema(agent, avatar),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert "address" in receipt.msg.lower()
    assert worker == []


def google_request_schema(agent, avatar):
    order = {
        "orderId": "GPA.addr-test",
        "productId": "g_test_sku",
        "purchaseTime": 1790000000000,
        "purchaseToken": "token-addr-test",
    }
    payload = {"json": json.dumps(order), "signature": "sig"}
    return ReceiptSchema(
        store=Store.GOOGLE,
        data=json.dumps(
            {
                "Store": "GooglePlay",
                "TransactionID": order["orderId"],
                "Payload": json.dumps(payload),
            }
        ),
        agentAddress=agent,
        avatarAddress=avatar,
        planetId=PLANET.value.decode(),
    )


@pytest.mark.parametrize("agent, avatar", BAD_ADDRESSES)
def test_google_request_rejects_malformed_address_before_store_ack(
    purchase_api, monkeypatch, worker, agent, avatar
):
    """확정(ack) 안 된 Google 결제는 스토어가 자동 환불한다 — 형식이 틀린 주소는 ack·검증 전에 끊는다."""
    store_calls = []
    monkeypatch.setattr(
        purchase_api,
        "validate_google",
        lambda *a, **kw: store_calls.append("validate") or (True, "", {}),
    )
    monkeypatch.setattr(
        purchase_api, "ack_google", lambda *a, **kw: store_calls.append("ack")
    )
    # scalar 1회차: 같은 주문 영수증 없음, 2회차: 상품(google_sku)
    sess = FakeSession(None, make_product(ProductType.IAP))

    with pytest.raises(ValueError):
        purchase_api.request_product(
            google_request_schema(agent, avatar),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert "address" in receipt.msg.lower()
    assert store_calls == []
    assert worker == []


# ---------------------------------------------------------------- /log (결제 신호)


@pytest.mark.parametrize("agent, avatar", BAD_ADDRESSES)
def test_log_does_not_record_signal_with_malformed_address(purchase_api, agent, avatar):
    # scalar 1회차: 같은 토큰 신호 없음, 2회차: 실재 sku
    sess = FakeSession(None, 1)

    response = purchase_api.log_request_product(
        planet_id="0x000000000000",
        agent_address=agent,
        avatar_address=avatar,
        product_id="g_test_sku",
        order_id="token-addr-test",
        data="PurchaseSuccess",
        sess=sess,
    )

    assert response.status_code == 200  # 로깅 엔드포인트 — 클라이언트 흐름은 막지 않는다
    assert sess.added == []
    assert sess.scalar_calls == 0  # 주소 형식은 순수 검사 — DB 조회 전에 끝낸다


def test_log_stores_normalized_address(purchase_api):
    """검증은 `format_addr` 한 값으로 한다 — 저장도 같은 값으로 해야 `/request` 의 Receipt 와
    모양이 맞는다(`0x` 없는 값·대문자 → `0x`+소문자)."""
    from shared.models.purchase_signal import PurchaseSignal

    sess = FakeSession(None, 1)

    purchase_api.log_request_product(
        planet_id="0x000000000000",
        agent_address=AGENT[2:].upper(),
        avatar_address=AVATAR.upper().replace("0X", "0x"),
        product_id="g_test_sku",
        order_id="token-addr-normalize",
        data="PurchaseSuccess",
        sess=sess,
    )

    signals = [x for x in sess.added if isinstance(x, PurchaseSignal)]
    assert len(signals) == 1
    assert signals[0].agent_addr == AGENT
    assert signals[0].avatar_addr == AVATAR


# ---------------------------------------------------------------- redeem


@pytest.mark.parametrize("agent, avatar", BAD_ADDRESSES)
def test_redeem_rejects_malformed_address_before_consuming_code(
    redeem_api, monkeypatch, agent, avatar
):
    from shared.schemas.redeem import RedeemRequestSchema

    called = []
    monkeypatch.setattr(
        redeem_api.requests, "post", lambda *a, **kw: called.append(a) or None
    )
    sess = FakeSession()

    with pytest.raises(HTTPException) as e:
        redeem_api.redeem_code(
            RedeemRequestSchema(
                code="9C-TEST",
                target_user_id="u",
                service_id="9C",
                agent_address=agent,
                avatar_address=avatar,
                planet_id="0x000000000000",
            ),
            sess=sess,
        )

    assert e.value.status_code == 400
    assert called == []  # 외부 API(코드 소진)를 부르기 전에 끝난다
    assert sess.added == []


def test_redeem_stores_normalized_address(redeem_api, monkeypatch):
    """검증한 값(`format_addr`)과 저장하는 값이 같아야 한다 — `0x` 없는 주소도 `0x`+소문자로 남긴다."""
    from shared.schemas.redeem import RedeemRequestSchema

    monkeypatch.setattr(redeem_api, "generate_redeem_jwt", lambda _sid: "redeem-token")
    # 코드 소진 전 아바타 소유 확인은 test_security_hardening.py 가 본다.
    monkeypatch.setattr(redeem_api, "verify_avatar_owner_of", lambda *_a: None)
    monkeypatch.setitem(redeem_api.config.gql_url_map, "0x000000000000", "http://localhost/graphql")
    monkeypatch.setattr(
        redeem_api.requests,
        "post",
        lambda *a, **kw: FakeResponse(
            {
                "success": True,
                "code": "9C-TEST",
                "product_code": "g_test_sku",
                "issued_by": "V8",
                "buyer_user_id": "b",
                "used": True,
                "used_by_user_id": "u",
                "used_at": "2026-12-07T00:00:00Z",
                "metadata": {},
            },
            201,
        ),
    )
    sent = []
    monkeypatch.setattr(
        redeem_api, "send_to_worker", lambda name, msg: sent.append(name) or "task"
    )
    sess = FakeSession(make_product(ProductType.IAP))

    redeem_api.redeem_code(
        RedeemRequestSchema(
            code="9C-TEST",
            target_user_id="u",
            service_id="9C",
            agent_address=AGENT[2:].upper(),
            avatar_address=AVATAR,
            planet_id="0x000000000000",
        ),
        sess=sess,
    )

    receipt = sess.receipts()[0]
    assert receipt.agent_addr == AGENT
    assert receipt.avatar_addr == AVATAR
    assert sent == ["iap.send_product"]


# ---------------------------------------------------------------- 레벨 조회 GraphQL


def test_required_level_query_uses_variables(purchase_api, node):
    node.reply = FakeResponse({"data": {"stateQuery": {"avatar": {"level": 10}}}})
    product = make_product(ProductType.FREE, required_level=5)
    receipt = Receipt(agent_addr=AGENT, avatar_addr=AVATAR, planet_id=PLANET.value)
    sess = FakeSession(None)  # AvatarLevel 캐시 없음

    purchase_api.check_required_level(sess, receipt, product)  # GQL 을 만들면 AssertionError

    body = node.calls[0]["json"]
    assert AVATAR not in body["query"]
    assert body["variables"] == {"avatarAddress": AVATAR}
    assert node.calls[0]["headers"]["Authorization"].startswith("Bearer ")


# ---------------------------------------------------------------- 운영 차단 목록


BANNED_AGENT = "0x6962bc1aE50a1D541Dd0fE6F732A35A9A1A73f23"


@pytest.fixture
def banned(monkeypatch, purchase_api):
    monkeypatch.setattr(purchase_api.config, "banned_addresses", f" {BANNED_AGENT.lower()} , 9DE3B83C88089073176FB36642A0459CE26DB9D3 ")
    return purchase_api.config


def test_banned_address_set_normalizes(banned):
    s = banned.banned_address_set
    assert BANNED_AGENT.lower() in s
    assert "0x9de3b83c88089073176fb36642a0459ce26db9d3" in s


@pytest.mark.parametrize(
    "agent, avatar",
    [
        pytest.param(BANNED_AGENT, AVATAR, id="banned-agent"),
        pytest.param(AGENT, "0x9DE3B83C88089073176FB36642A0459CE26DB9D3", id="banned-avatar"),
    ],
)
def test_free_rejects_banned_address_before_node(purchase_api, banned, node, worker, agent, avatar):
    sess = FakeSession(make_product(ProductType.FREE))

    with pytest.raises(ValueError):
        call_free(purchase_api, sess, free_schema(agent, avatar))

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert receipt.msg.startswith("Banned address")
    assert worker == []
    assert node.calls == []


def test_mileage_rejects_banned_agent_without_deducting(purchase_api, banned, mileage_setup, node, worker):
    product, wallet = mileage_setup
    sess = FakeSession(product)

    with pytest.raises(ValueError):
        call_mileage(purchase_api, sess, free_schema(BANNED_AGENT, AVATAR))

    assert wallet.mileage == 500
    assert worker == []
    assert node.calls == []


def test_no_ban_list_passes(purchase_api, monkeypatch, node, worker):
    monkeypatch.setattr(purchase_api.config, "banned_addresses", "")
    node.reply = avatar_response(BANNED_AGENT)
    sess = FakeSession(make_product(ProductType.FREE))

    receipt = call_free(purchase_api, sess, free_schema(BANNED_AGENT, AVATAR))

    assert receipt.status == ReceiptStatus.VALID


def test_request_does_not_apply_ban_list(purchase_api, banned, worker):
    """유료 결제(/request)는 차단 목록과 무관하다 — 스토어 검증 단계로 넘어간다(2026-12-09 운영 결정)."""
    sess = FakeSession(None, make_product(ProductType.IAP))

    try:
        purchase_api.request_product(
            request_schema(BANNED_AGENT, AVATAR),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )
    except Exception:  # noqa: BLE001 — 스토어 검증 등 이후 단계의 실패는 이 시험의 관심 밖
        pass

    assert all(not (r.msg or "").startswith("Banned address") for r in sess.receipts())
