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

    def scalar(self, *_a, **_kw):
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


class FakeGQL:
    """`GQL(...)` 생성자는 스키마를 받으러 네트워크에 나간다 — 토큰만 쓰므로 바꿔 끼운다."""

    def __init__(self, *_a, **_kw):
        pass

    def create_token(self):
        return "token"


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
            self.calls.append({"url": url, "json": json})
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

    n = Node()
    n.calls = []
    monkeypatch.setattr(purchase_api, "GQL", FakeGQL)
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


# ---------------------------------------------------------------- 레벨 조회 GraphQL


def test_required_level_query_uses_variables(purchase_api, node):
    node.reply = FakeResponse({"data": {"stateQuery": {"avatar": {"level": 10}}}})
    product = make_product(ProductType.FREE, required_level=5)
    receipt = Receipt(agent_addr=AGENT, avatar_addr=AVATAR, planet_id=PLANET.value)
    sess = FakeSession(None)  # AvatarLevel 캐시 없음

    purchase_api.check_required_level(sess, receipt, product)

    body = node.calls[0]["json"]
    assert AVATAR not in body["query"]
    assert body["variables"] == {"avatarAddress": AVATAR}
