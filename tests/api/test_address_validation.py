"""구매 계열 엔드포인트의 주소 검증·아바타 소유 확인 회귀 테스트.

## 배경 (2026-12-07)

누군가 가짜 주소(agent 0x1111…, avatar 0x2222…)와 주입 문자열(avatar `0x2222…") { level }`,
agent `0xx'y`)로 IAP API 를 두드렸다. 가짜 아바타로 마일리지 구매가 VALID 가 되어 마일리지 160 이
차감되고, 지급 tx 는 FailedLoadStateException 으로 실패했다(receipt 3008441).

## 고정하는 계약

1. agent/avatar 주소가 `^0x[0-9a-fA-F]{40}$` 가 아니면 지급·마일리지 처리 **전에** 거절한다.
   유료 결제(/request)는 INVALID + msg 영수증을 남기고, 영수증이 없는 곳(/log·redeem)은 경고
   로그를 남긴다. 무료·마일리지(/free·/mileage)는 5 를 따른다.
2. 헤드리스 GraphQL 에 사용자 입력을 문자열로 끼우지 않는다(variables 로 넘긴다).
3. 마일리지 구매는 차감 전에 아바타가 체인에 있고 그 agent 소유인지 확인한다.
   노드 조회가 실패하면 차감하지 않는다.
4. /free·/mileage 는 소유 확인을 시간·잔액·한도·레벨 검사보다 **먼저** 한다 — 없는 아바타가
   REQUIRED_LEVEL·NOT_ENOUGH_MILEAGE 같은 정상 거절로 보이지 않게(2026-12).
5. /free·/mileage 에서 요청 자체가 가짜인 거절(주소 형식·agent 에서 유도되지 않은 아바타 주소·
   차단 목록·운영망 TEST 스토어·남의 아바타)은 영수증을 만들지 않고 `[태그] fake_request …` 한 줄
   로그만 남긴다. 정상 유저가 겪을 수 있는 거절(시간·한도·레벨·잔액, 상품 없음, 아바타 없음,
   노드 조회 실패)은 영수증을 남긴다.
6. 레벨 조회가 실패하면 AvatarLevel 캐시에 level=-1 행을 만들지 않는다.

실행: 리포 루트에서 `PYTHONPATH=apps/api:apps/shared pytest tests/api/test_address_validation.py`
"""

import json
import os
import sys

import pytest
import requests
import structlog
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
from shared.models.user import AvatarLevel
from shared.models.product import Product
from shared.models.receipt import Receipt
from shared.schemas.receipt import FreeReceiptSchema, ReceiptSchema

API_ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "apps", "api")

AGENT = "0x12345678901234567890123456789012345678ab"
# AGENT 의 아바타 슬롯 0 주소(lib9c `avatar-state-0` 유도) — /free·/mileage 는 유도 관계부터 본다.
AVATAR = "0x1a3e21fd1332f3b17602bb291a4cbed4ff05e6f1"
OTHER_AGENT = "0x1111111111111111111111111111111111111111"
DERIVED_SLOT_2 = "0xb7662e3e64bdfb478f251516a1b1f406e13613a2"  # AGENT 의 슬롯 2 아바타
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
        self.rollbacks = 0

    def scalar(self, *_a, **_kw):
        self.scalar_calls += 1
        return self._scalars.pop(0) if self._scalars else None

    def execute(self, stmt=None, *_a, **_kw):
        # `get_mileage` 는 행이 없으면 INSERT … ON CONFLICT 뒤 다시 읽는다 — 그 SELECT 에 새 행을 준다.
        if getattr(stmt, "is_insert", False) and stmt.table.name == "mileage":
            self._scalars.insert(0, Mileage(agent_addr=AGENT, mileage=0))
        return None

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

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
            if callable(self.reply):  # 질의별로 다른 응답(소유·레벨)
                return self.reply(json)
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


def free_schema(agent=AGENT, avatar=AVATAR, store=Store.TEST):
    return FreeReceiptSchema(
        sku="g_test_sku",
        agentAddress=agent,
        avatarAddress=avatar,
        store=store,
        planetId=PLANET.value.decode(),
    )


def fake_request_logs(logs, tag):
    """`[tag] fake_request …` 한 줄 로그들."""
    return [
        x["event"]
        for x in logs
        if x["event"].startswith(f"[{tag}] fake_request ")
    ]


def assert_no_receipt(sess):
    """가짜 요청 거절 — 영수증(그 밖의 행도)을 세션에 넣지도, 커밋하지도 않는다."""
    assert sess.added == []
    assert sess.commits == 0


# 소유 확인에서 "가짜 요청"(남의 아바타 — 영수증 없음)과 정상 유저일 수 있는 거절(아바타 없음·
#   노드 조회 실패 — 영수증 남김)을 가른다. 헤드리스는 "없음"과 리졸버 오류·뒤처진 노드를 같은
#   `avatar: null` + errors 로 준다.
FAKE_AVATAR_REPLIES = [
    pytest.param(avatar_response(OTHER_AGENT), id="avatar-of-other-agent"),
]
NODE_FAILURE_REPLIES = [
    pytest.param(avatar_response(None), id="avatar-null-with-errors"),
    pytest.param(requests.ConnectionError("node down"), id="node-unreachable"),
    pytest.param(FakeResponse({"message": "bad gateway"}, 502), id="node-502"),
    pytest.param(FakeResponse({"data": None}), id="node-no-data"),
]


def owner_then_level(level):
    """소유 질의엔 AGENT 소유로, 레벨 질의엔 `level`(None 이면 아바타 없음 모양)로 답한다."""

    def reply(body):
        if "agentAddress" in body["query"]:
            return avatar_response(AGENT)
        if level is None:
            return FakeResponse({"data": {"stateQuery": {"avatar": None}}})
        return FakeResponse({"data": {"stateQuery": {"avatar": {"level": level}}}})

    return reply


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

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="Invalid address format"
    ):
        call_mileage(purchase_api, sess, free_schema(agent, avatar))

    assert_no_receipt(sess)
    assert len(fake_request_logs(logs, "MALFORMED_ADDRESS")) == 1
    assert wallet.mileage == 500
    assert worker == []
    assert node.calls == []  # 형식이 틀리면 노드까지 가지도 않는다


@pytest.mark.parametrize("reply", FAKE_AVATAR_REPLIES)
def test_mileage_rejects_fake_avatar_without_receipt(
    purchase_api, mileage_setup, node, worker, reply
):
    """남의 아바타는 가짜 요청 — 차감 없이, 영수증도 만들지 않고 태그 로그만 남긴다."""
    product, wallet = mileage_setup
    node.reply = reply
    sess = FakeSession(product)

    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError):
        call_mileage(purchase_api, sess, free_schema())

    assert_no_receipt(sess)
    lines = fake_request_logs(logs, "MILEAGE_AVATAR_REJECTED")
    assert len(lines) == 1
    assert f"agent={AGENT}" in lines[0] and f"avatar={AVATAR}" in lines[0]
    assert "store=TEST" in lines[0]
    assert wallet.mileage == 500
    assert worker == []
    assert len(node.calls) == 1


@pytest.mark.parametrize("reply", NODE_FAILURE_REPLIES)
def test_mileage_node_failure_rejects_with_receipt(
    purchase_api, mileage_setup, node, worker, reply
):
    """아바타 없음(null)·노드 조회 실패는 지금처럼 거절(차감 없음)하되 정상 유저·우리 쪽 장애일 수
    있어 INVALID 영수증을 남긴다."""
    product, wallet = mileage_setup
    node.reply = reply
    sess = FakeSession(product)

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="Avatar lookup failed|Avatar not found"
    ):
        call_mileage(purchase_api, sess, free_schema())

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert receipt.msg.startswith(("Avatar lookup failed", "Avatar not found"))
    assert fake_request_logs(logs, "MILEAGE_AVATAR_REJECTED") == []
    assert any(x["event"].startswith("[MILEAGE_AVATAR_REJECTED] ") for x in logs)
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


def test_mileage_not_enough_balance_keeps_receipt(
    purchase_api, mileage_setup, node, worker
):
    """정상 유저(자기 아바타)의 잔액 부족은 지금처럼 NOT_ENOUGH_MILEAGE 영수증을 남긴다."""
    product, wallet = mileage_setup
    wallet.mileage = 100
    sess = FakeSession(product)

    with pytest.raises(ValueError):
        call_mileage(purchase_api, sess, free_schema())

    assert sess.receipts()[0].status == ReceiptStatus.NOT_ENOUGH_MILEAGE
    assert wallet.mileage == 100
    assert len(node.calls) == 1  # 소유 확인이 잔액 검사보다 먼저다
    assert worker == []


def test_mileage_fake_avatar_rejected_before_balance(
    purchase_api, monkeypatch, node, worker
):
    """가짜 agent 는 잔액이 0 이다. 잔액 검사가 먼저면 NOT_ENOUGH_MILEAGE 로 정상 거절처럼 보이고
    `get_mileage` 가 그 agent 의 Mileage 행까지 만든다 — 소유 확인에서 먼저 끊는다.
    (없는 아바타는 영수증을 남기지만 잔액 조회 전에 끝난다.)"""
    product = make_product(ProductType.MILEAGE, mileage_price=160)
    looked_up = []
    monkeypatch.setattr(
        purchase_api,
        "get_mileage",
        lambda _sess, addr: looked_up.append(addr) or Mileage(agent_addr=addr, mileage=0),
    )
    node.reply = avatar_response(None)
    sess = FakeSession(product)

    with pytest.raises(ValueError, match="Avatar not found"):
        call_mileage(purchase_api, sess, free_schema())

    assert sess.receipts()[0].status == ReceiptStatus.INVALID
    assert looked_up == []
    assert worker == []


def test_mileage_purchase_limit_exceeded_keeps_receipt(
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
    assert len(node.calls) == 1  # 소유 확인이 한도 검사보다 먼저다
    assert worker == []


def test_mileage_fake_avatar_rejected_before_purchase_limit(
    purchase_api, monkeypatch, node, worker
):
    product = make_product(ProductType.MILEAGE, mileage_price=160, daily_limit=1)
    wallet = Mileage(agent_addr=AGENT, mileage=500)
    monkeypatch.setattr(purchase_api, "get_mileage", lambda _sess, _addr: wallet)
    monkeypatch.setattr(purchase_api, "get_purchase_count", lambda *_a, **_kw: 5)
    node.reply = avatar_response(OTHER_AGENT)
    sess = FakeSession(product)

    with pytest.raises(ValueError, match="not owned"):
        call_mileage(purchase_api, sess, free_schema())

    assert_no_receipt(sess)
    assert wallet.mileage == 500


# ---------------------------------------------------------------- /free


@pytest.mark.parametrize("agent, avatar", BAD_ADDRESSES)
def test_free_rejects_malformed_address(purchase_api, worker, agent, avatar):
    sess = FakeSession(make_product(ProductType.FREE))

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="Invalid address format"
    ):
        purchase_api.free_product(
            free_schema(agent, avatar),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )

    assert_no_receipt(sess)
    lines = fake_request_logs(logs, "MALFORMED_ADDRESS")
    assert len(lines) == 1
    assert "\n" not in lines[0]
    assert len(lines[0].split()) == 9  # 주입 문자열이 칸을 늘리지 않는다
    assert worker == []


def call_free(purchase_api, sess, schema):
    return purchase_api.free_product(
        schema, x_iap_packagename=PackageName.NINE_CHRONICLES_M, sess=sess
    )


@pytest.mark.parametrize("reply", FAKE_AVATAR_REPLIES)
def test_free_rejects_fake_avatar_without_receipt(purchase_api, node, worker, reply):
    """남의 agent 로 무료 상품을 받아 내 아바타로 보내는 길(12/7 `/mileage` 와 같은 구조)을 막는다.
    남의 아바타는 가짜 요청이라 영수증을 만들지 않는다."""
    node.reply = reply
    sess = FakeSession(make_product(ProductType.FREE))

    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError):
        call_free(purchase_api, sess, free_schema())

    assert_no_receipt(sess)
    assert len(fake_request_logs(logs, "FREE_AVATAR_REJECTED")) == 1
    assert worker == []
    assert len(node.calls) == 1


@pytest.mark.parametrize("reply", NODE_FAILURE_REPLIES)
def test_free_node_failure_rejects_with_receipt(purchase_api, node, worker, reply):
    node.reply = reply
    sess = FakeSession(make_product(ProductType.FREE))

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="Avatar lookup failed|Avatar not found"
    ):
        call_free(purchase_api, sess, free_schema())

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.INVALID
    assert receipt.msg.startswith(("Avatar lookup failed", "Avatar not found"))
    assert fake_request_logs(logs, "FREE_AVATAR_REJECTED") == []
    assert any(x["event"].startswith("[FREE_AVATAR_REJECTED] ") for x in logs)
    assert worker == []
    assert len(node.calls) == 1


def test_free_fake_avatar_is_not_reported_as_required_level(purchase_api, node, worker):
    """예전엔 레벨 검사가 먼저라 없는 아바타가 레벨 -1 → REQUIRED_LEVEL 로 닫혔고 AvatarLevel(-1)
    행까지 남았다. 소유 확인에서 먼저 끊고(INVALID) 레벨 조회는 하지 않는다."""
    node.reply = avatar_response(None)
    sess = FakeSession(make_product(ProductType.FREE, required_level=50))

    with pytest.raises(ValueError, match="Avatar not found"):
        call_free(purchase_api, sess, free_schema())

    assert [r.status for r in sess.receipts()] == [ReceiptStatus.INVALID]
    assert [x for x in sess.added if isinstance(x, AvatarLevel)] == []
    assert len(node.calls) == 1  # 소유 질의 한 번 — 레벨 질의는 없다
    assert "agentAddress" in node.calls[0]["json"]["query"]


def test_free_low_level_user_keeps_required_level_receipt(purchase_api, node, worker):
    """정상 유저의 레벨 부족은 지금처럼 REQUIRED_LEVEL 영수증을 남긴다."""
    node.reply = owner_then_level(10)
    # scalar 1회차: 상품, 2회차: AvatarLevel 캐시 없음
    sess = FakeSession(make_product(ProductType.FREE, required_level=50), None)

    with pytest.raises(ValueError, match="does not met required level"):
        call_free(purchase_api, sess, free_schema())

    receipt = sess.receipts()[0]
    assert receipt.status == ReceiptStatus.REQUIRED_LEVEL
    cached = [x for x in sess.added if isinstance(x, AvatarLevel)]
    assert [x.level for x in cached] == [10]  # 조회에 성공한 레벨은 캐시한다
    assert worker == []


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
BANNED_AVATAR = "0x9DE3B83C88089073176FB36642A0459CE26DB9D3"  # BANNED_AGENT 의 슬롯 0 아바타


@pytest.fixture
def banned(monkeypatch, purchase_api):
    monkeypatch.setattr(purchase_api.config, "banned_addresses", f" {BANNED_AGENT.lower()} , {BANNED_AVATAR[2:]} ")
    return purchase_api.config


def test_banned_address_set_normalizes(banned):
    s = banned.banned_address_set
    assert BANNED_AGENT.lower() in s
    assert "0x9de3b83c88089073176fb36642a0459ce26db9d3" in s


@pytest.mark.parametrize(
    "ban_list, expected",
    [
        pytest.param(BANNED_AGENT, "agent_addr", id="banned-agent"),
        pytest.param(BANNED_AVATAR, "avatar_addr", id="banned-avatar"),
    ],
)
def test_free_rejects_banned_address_before_node(
    purchase_api, monkeypatch, node, worker, ban_list, expected
):
    monkeypatch.setattr(purchase_api.config, "banned_addresses", ban_list)
    sess = FakeSession(make_product(ProductType.FREE))
    agent, avatar = BANNED_AGENT, BANNED_AVATAR  # 유도 관계가 맞는 쌍 — 차단 목록만 걸린다

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match=f"^Banned address: {expected}$"
    ):
        call_free(purchase_api, sess, free_schema(agent, avatar))

    assert_no_receipt(sess)
    assert len(fake_request_logs(logs, "BANNED_ADDRESS")) == 1
    assert worker == []
    assert node.calls == []


def test_mileage_rejects_banned_agent_without_deducting(purchase_api, banned, mileage_setup, node, worker):
    product, wallet = mileage_setup
    sess = FakeSession(product)

    with pytest.raises(ValueError, match="^Banned address"):
        call_mileage(purchase_api, sess, free_schema(BANNED_AGENT, BANNED_AVATAR))

    assert_no_receipt(sess)
    assert wallet.mileage == 500
    assert worker == []
    assert node.calls == []


def test_no_ban_list_passes(purchase_api, monkeypatch, node, worker):
    monkeypatch.setattr(purchase_api.config, "banned_addresses", "")
    node.reply = avatar_response(BANNED_AGENT)
    sess = FakeSession(make_product(ProductType.FREE))

    receipt = call_free(purchase_api, sess, free_schema(BANNED_AGENT, BANNED_AVATAR))

    assert receipt.status == ReceiptStatus.VALID


def test_request_does_not_apply_ban_list(purchase_api, banned, worker):
    """유료 결제(/request)는 차단 목록과 무관하다 — 스토어 검증 단계로 넘어간다(2026-12-09 운영 결정)."""
    sess = FakeSession(None, make_product(ProductType.IAP))

    try:
        purchase_api.request_product(
            request_schema(BANNED_AGENT, BANNED_AVATAR),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )
    except Exception:  # noqa: BLE001 — 스토어 검증 등 이후 단계의 실패는 이 시험의 관심 밖
        pass

    assert all(not (r.msg or "").startswith("Banned address") for r in sess.receipts())


# ---------------------------------------------------------------- 운영망 TEST 스토어 (/free·/mileage)


@pytest.mark.parametrize("endpoint", ["free", "mileage"])
@pytest.mark.parametrize(
    "store", [Store.TEST, Store.APPLE_TEST, Store.GOOGLE_TEST, Store.WEB_TEST]
)
def test_test_store_rejected_on_prod_without_receipt(
    purchase_api, monkeypatch, mileage_setup, node, worker, endpoint, store
):
    monkeypatch.setattr(purchase_api.config, "stage", "mainnet")
    product = (
        mileage_setup[0] if endpoint == "mileage" else make_product(ProductType.FREE)
    )
    sess = FakeSession(product)
    call = call_mileage if endpoint == "mileage" else call_free

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="store is not allowed on mainnet"
    ):
        call(purchase_api, sess, free_schema(store=store))

    assert_no_receipt(sess)
    lines = fake_request_logs(logs, "TEST_STORE_REJECTED")
    assert len(lines) == 1
    assert f"endpoint=/purchase/{endpoint}" in lines[0]
    assert f"store={store.name}" in lines[0]
    assert node.calls == []
    assert worker == []
    assert mileage_setup[1].mileage == 500


@pytest.mark.parametrize("endpoint", ["free", "mileage"])
def test_real_store_on_prod_is_sent(
    purchase_api, monkeypatch, mileage_setup, node, worker, endpoint
):
    monkeypatch.setattr(purchase_api.config, "stage", "mainnet")
    product = (
        mileage_setup[0] if endpoint == "mileage" else make_product(ProductType.FREE)
    )
    sess = FakeSession(product)
    call = call_mileage if endpoint == "mileage" else call_free

    receipt = call(purchase_api, sess, free_schema(store=Store.GOOGLE))

    assert receipt.status == ReceiptStatus.VALID
    assert len(worker) == 1


def test_test_store_allowed_off_prod(purchase_api, monkeypatch, node, worker):
    monkeypatch.setattr(purchase_api.config, "stage", "internal")
    sess = FakeSession(make_product(ProductType.FREE))

    receipt = call_free(purchase_api, sess, free_schema(store=Store.TEST))

    assert receipt.status == ReceiptStatus.VALID
    assert len(worker) == 1


# ---------------------------------------------------------------- 요청 IP (실제 라우팅)


def test_fake_request_log_has_client_ip_via_route(purchase_api, monkeypatch, node):
    """FastAPI 가 `request: Request` 를 넣어 주는지, 로그에 X-Forwarded-For 가 남는지 실제 라우트로 본다."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(purchase_api.router)
    sess = FakeSession(make_product(ProductType.FREE))
    app.dependency_overrides[purchase_api.session] = lambda: sess
    node.reply = avatar_response(OTHER_AGENT)

    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError):
        TestClient(app).post(
            "/purchase/free",
            json={
                "sku": "g_test_sku",
                "agentAddress": AGENT,
                "avatarAddress": AVATAR,
                "store": int(Store.GOOGLE),
                "planetId": PLANET.value.decode(),
            },
            headers={"X-Forwarded-For": "203.0.113.7, 10.0.0.1"},
        )

    lines = fake_request_logs(logs, "FREE_AVATAR_REJECTED")
    assert len(lines) == 1
    assert "ip=203.0.113.7,10.0.0.1" in lines[0]
    assert "store=GOOGLE" in lines[0]
    assert_no_receipt(sess)


# ---------------------------------------------------------------- AvatarLevel 캐시


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(FakeResponse({"data": {"stateQuery": {"avatar": None}}}), id="avatar-not-on-chain"),
        pytest.param(requests.ConnectionError("node down"), id="node-unreachable"),
        pytest.param(FakeResponse({"message": "bad gateway"}, 502), id="node-502"),
        pytest.param(FakeResponse({"data": {"stateQuery": {"avatar": {"level": None}}}}), id="level-null"),
    ],
)
def test_required_level_lookup_failure_does_not_cache(purchase_api, node, reply):
    node.reply = reply
    product = make_product(ProductType.FREE, required_level=5)
    receipt = Receipt(agent_addr=AGENT, avatar_addr=AVATAR, planet_id=PLANET.value)
    sess = FakeSession(None)  # AvatarLevel 캐시 없음

    with pytest.raises(ValueError, match="Avatar level -1"):
        purchase_api.check_required_level(sess, receipt, product)

    assert receipt.status == ReceiptStatus.REQUIRED_LEVEL  # 레벨을 모르면 지금처럼 막는다
    assert [x for x in sess.added if isinstance(x, AvatarLevel)] == []


def test_required_level_lookup_failure_keeps_existing_cache(purchase_api, node):
    node.reply = requests.ConnectionError("node down")
    product = make_product(ProductType.FREE, required_level=5)
    receipt = Receipt(agent_addr=AGENT, avatar_addr=AVATAR, planet_id=PLANET.value)
    cached = AvatarLevel(agent_addr=AGENT, avatar_addr=AVATAR, planet_id=PLANET.value, level=3)
    sess = FakeSession(cached)

    with pytest.raises(ValueError, match="Avatar level 3"):
        purchase_api.check_required_level(sess, receipt, product)

    assert cached.level == 3


def test_required_level_success_updates_cache(purchase_api, node):
    node.reply = FakeResponse({"data": {"stateQuery": {"avatar": {"level": 7}}}})
    product = make_product(ProductType.FREE, required_level=5)
    receipt = Receipt(agent_addr=AGENT, avatar_addr=AVATAR, planet_id=PLANET.value)
    cached = AvatarLevel(agent_addr=AGENT, avatar_addr=AVATAR, planet_id=PLANET.value, level=3)
    sess = FakeSession(cached)

    assert purchase_api.check_required_level(sess, receipt, product) is receipt
    assert cached.level == 7
    assert receipt.status != ReceiptStatus.REQUIRED_LEVEL


# ---------------------------------------------------------------- 아바타 주소 유도 관계


# 옛 `create_avatar`(CreateAvatar0, 메인넷 초기)는 클라이언트가 만든 무작위 주소를 받았다.
#   운영 결정(2026-12-10)으로 기본은 유도 불일치를 노드 전에 끊는다(`avatar_derivation_enforce`).
#   아래 `derivation_off` 시험들은 설정을 끈 옛 동작 — 노드 답과 함께 판정 — 을 고정한다.
LEGACY_AVATAR = "0x" + "2" * 40  # AGENT 에서 유도되지 않은 주소


@pytest.fixture
def derivation_off(monkeypatch, purchase_api):
    monkeypatch.setattr(purchase_api.config, "avatar_derivation_enforce", False)


def test_derivation_enforced_by_default(purchase_api):
    from app.config import Settings  # noqa: F401 — purchase_api 픽스처가 경로를 잡은 뒤

    assert Settings.model_fields["avatar_derivation_enforce"].default is True


@pytest.mark.parametrize("endpoint", ["free", "mileage"])
@pytest.mark.parametrize(
    "agent, avatar",
    [
        pytest.param(OTHER_AGENT, LEGACY_AVATAR, id="fake-pair"),
        pytest.param(AGENT, LEGACY_AVATAR, id="random-avatar"),
        pytest.param(AGENT, BANNED_AVATAR, id="avatar-of-other-agent"),
    ],
)
def test_enforced_not_derived_rejected_before_db_and_node(
    purchase_api, mileage_setup, node, worker, endpoint, agent, avatar
):
    """강제(기본): 유도 불일치는 상품 조회·노드 조회 없이 영수증 없이 닫는다. 노드가 본인 소유라고
    답할 상황이어도(옛 아바타) 묻지 않는다."""
    node.reply = avatar_response(agent)
    sess, call = _setup(endpoint, mileage_setup)

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="not derived"
    ):
        call(purchase_api, sess, free_schema(agent, avatar))

    assert sess.scalar_calls == 0
    assert node.calls == []
    assert_no_receipt(sess)
    lines = fake_request_logs(logs, "AVATAR_NOT_DERIVED")
    assert len(lines) == 1
    assert f"endpoint=/purchase/{endpoint}" in lines[0]
    assert not any(x["event"].startswith("[LEGACY_AVATAR]") for x in logs)
    assert worker == []
    assert mileage_setup[1].mileage == 500


def test_enforced_ban_list_still_wins(purchase_api, banned, node, worker):
    """차단된 agent 는 유도 관계와 무관하게 BANNED_ADDRESS 로 집계된다."""
    sess = FakeSession(make_product(ProductType.FREE))

    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError, match="^Banned"):
        call_free(purchase_api, sess, free_schema(BANNED_AGENT, LEGACY_AVATAR))

    assert len(fake_request_logs(logs, "BANNED_ADDRESS")) == 1
    assert fake_request_logs(logs, "AVATAR_NOT_DERIVED") == []


def _setup(endpoint, mileage_setup):
    product = (
        mileage_setup[0] if endpoint == "mileage" else make_product(ProductType.FREE)
    )
    call = call_mileage if endpoint == "mileage" else call_free
    return FakeSession(product), call


@pytest.mark.parametrize("endpoint", ["free", "mileage"])
def test_not_derived_and_missing_avatar_is_fake(
    purchase_api, derivation_off, mileage_setup, node, worker, endpoint
):
    """유도 관계도 없고 체인에도 없는 아바타는 가짜 요청 — 영수증 없이 `[AVATAR_NOT_DERIVED]`."""
    node.reply = avatar_response(None)
    sess, call = _setup(endpoint, mileage_setup)

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="Avatar not found"
    ):
        call(purchase_api, sess, free_schema(OTHER_AGENT, LEGACY_AVATAR))

    assert_no_receipt(sess)
    lines = fake_request_logs(logs, "AVATAR_NOT_DERIVED")
    assert len(lines) == 1
    assert f"endpoint=/purchase/{endpoint}" in lines[0]
    assert len(node.calls) == 1
    assert worker == []
    assert mileage_setup[1].mileage == 500


@pytest.mark.parametrize("endpoint", ["free", "mileage"])
def test_not_derived_but_owned_avatar_is_legacy_and_granted(
    purchase_api, derivation_off, mileage_setup, node, worker, endpoint
):
    """유도 관계가 없어도 노드상 본인 소유면 옛 아바타로 보고 정상 지급한다(관찰용 `[LEGACY_AVATAR]`)."""
    node.reply = avatar_response(AGENT)
    sess, call = _setup(endpoint, mileage_setup)

    with structlog.testing.capture_logs() as logs:
        receipt = call(purchase_api, sess, free_schema(AGENT, LEGACY_AVATAR))

    assert receipt.status == ReceiptStatus.VALID
    assert len(worker) == 1
    legacy = [x for x in logs if x["event"].startswith("[LEGACY_AVATAR] ")]
    assert len(legacy) == 1 and legacy[0]["log_level"] == "info"
    assert f"avatar={LEGACY_AVATAR}" in legacy[0]["event"]
    if endpoint == "mileage":
        assert mileage_setup[1].mileage == 340


def test_derived_owned_avatar_has_no_legacy_log(purchase_api, node, worker):
    sess = FakeSession(make_product(ProductType.FREE))

    with structlog.testing.capture_logs() as logs:
        call_free(purchase_api, sess, free_schema())

    assert not any(x["event"].startswith("[LEGACY_AVATAR]") for x in logs)


@pytest.mark.parametrize("avatar", [LEGACY_AVATAR, AVATAR], ids=["not-derived", "derived"])
def test_other_agents_avatar_is_fake_either_way(
    purchase_api, derivation_off, node, worker, avatar
):
    node.reply = avatar_response(OTHER_AGENT)
    sess = FakeSession(make_product(ProductType.FREE))

    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError, match="not owned"):
        call_free(purchase_api, sess, free_schema(AGENT, avatar))

    assert_no_receipt(sess)
    assert len(fake_request_logs(logs, "FREE_AVATAR_REJECTED")) == 1


def test_derived_but_missing_avatar_keeps_receipt(purchase_api, node, worker):
    """유도 관계가 맞는데 체인에 없으면 막 만든 아바타·뒤처진 노드일 수 있다 — INVALID 영수증을 남긴다."""
    node.reply = avatar_response(None)
    sess = FakeSession(make_product(ProductType.FREE))

    with structlog.testing.capture_logs() as logs, pytest.raises(
        ValueError, match="Avatar not found"
    ):
        call_free(purchase_api, sess, free_schema(AGENT, DERIVED_SLOT_2))

    assert [r.status for r in sess.receipts()] == [ReceiptStatus.INVALID]
    assert fake_request_logs(logs, "AVATAR_NOT_DERIVED") == []
    assert len(node.calls) == 1


def test_db_transaction_released_before_node_call(purchase_api, node, worker):
    """노드를 부르는 동안 DB 연결을 쥐지 않는다 — 소유 질의 전에 rollback 으로 읽기 트랜잭션을 끝낸다."""
    sess = FakeSession(make_product(ProductType.FREE))
    seen = []

    def reply(body):
        seen.append(sess.rollbacks)
        return avatar_response(AGENT)

    node.reply = reply

    call_free(purchase_api, sess, free_schema())

    assert seen and seen[0] >= 1


@pytest.mark.parametrize("endpoint", ["free", "mileage"])
@pytest.mark.parametrize(
    "agent, avatar, stage, tag",
    [
        pytest.param("0xx'y", AVATAR, "internal", "MALFORMED_ADDRESS", id="malformed"),
        pytest.param(BANNED_AGENT, LEGACY_AVATAR, "internal", "BANNED_ADDRESS", id="banned-not-derived"),
        pytest.param(AGENT, AVATAR, "mainnet", "TEST_STORE_REJECTED", id="test-store"),
    ],
)
def test_pre_db_screen_skips_product_lookup(
    purchase_api, monkeypatch, banned, mileage_setup, node, worker, endpoint, agent, avatar, stage, tag
):
    """DB·노드가 필요 없는 거절은 상품 조회 전에 끝난다. 차단된 agent 는 유도 관계와 무관하게
    BANNED_ADDRESS 로 집계된다."""
    monkeypatch.setattr(purchase_api.config, "stage", stage)
    sess, call = _setup(endpoint, mileage_setup)

    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError):
        call(purchase_api, sess, free_schema(agent, avatar))

    assert sess.scalar_calls == 0
    assert_no_receipt(sess)
    assert len(fake_request_logs(logs, tag)) == 1
    assert node.calls == []


def test_request_not_derived_avatar_only_warns(purchase_api, monkeypatch, worker):
    """유료 결제(/request)는 유도 관계가 틀려도 막지 않고 관찰용 경고만 남긴다."""
    reached = []
    monkeypatch.setattr(
        purchase_api,
        "check_required_level",
        lambda *_a, **_kw: reached.append(1) or (_ for _ in ()).throw(RuntimeError("reached-grant")),
    )
    monkeypatch.setattr(purchase_api.config, "stage", "internal")
    sess = FakeSession(None, make_product(ProductType.IAP))

    with structlog.testing.capture_logs() as logs, pytest.raises(
        RuntimeError, match="^reached-grant$"
    ):
        purchase_api.request_product(
            request_schema(OTHER_AGENT, AVATAR),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )

    assert reached == [1]  # 막지 않고 지급 단계(레벨 검사)까지 갔다
    assert any(x["event"].startswith("[REQUEST_AVATAR_NOT_DERIVED] ") for x in logs)


def test_request_derived_avatar_no_warning(purchase_api, monkeypatch, worker):
    monkeypatch.setattr(purchase_api.config, "stage", "internal")
    sess = FakeSession(None, make_product(ProductType.IAP))

    with structlog.testing.capture_logs() as logs:
        try:
            purchase_api.request_product(
                request_schema(AGENT, AVATAR),
                x_iap_packagename=PackageName.NINE_CHRONICLES_M,
                sess=sess,
            )
        except Exception:  # noqa: BLE001 — 이후 단계 실패는 관심 밖
            pass

    assert not any(x["event"].startswith("[REQUEST_AVATAR_NOT_DERIVED]") for x in logs)



# ---------------------------------------------------------------- 요청 IP 추출


class _Client:
    host = "10.42.0.9"


class _FakeRequest:
    def __init__(self, headers, client=_Client()):
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.client = client


@pytest.mark.parametrize(
    "headers, expected",
    [
        pytest.param({"X-Forwarded-For": "203.0.113.7"}, "203.0.113.7", id="xff-one"),
        pytest.param(
            {"X-Forwarded-For": "1.1.1.1, 2.2.2.2, 3.3.3.3, 203.0.113.7"},
            "2.2.2.2,3.3.3.3,203.0.113.7",
            id="xff-keeps-rightmost",
        ),
        pytest.param(
            {"X-Forwarded-For": "1.1.1.1," * 200 + "203.0.113.7"},
            "1.1.1.1,1.1.1.1,203.0.113.7",
            id="xff-padded-left",
        ),
        pytest.param(
            {"X-Forwarded-For": "x" * 500 + ", 203.0.113.7"},
            "x" * 45 + ",203.0.113.7",
            id="xff-long-hop-cut",
        ),
        pytest.param({"X-Real-IP": " 198.51.100.4 "}, "198.51.100.4", id="x-real-ip"),
        pytest.param({}, "10.42.0.9", id="peer"),
    ],
)
def test_request_client_ip(purchase_api, headers, expected):
    assert purchase_api.request_client_ip(_FakeRequest(headers)) == expected


def test_request_client_ip_without_request(purchase_api):
    assert purchase_api.request_client_ip(None) is None
    assert purchase_api.request_client_ip(_FakeRequest({}, client=None)) is None


@pytest.mark.parametrize(
    "xff",
    [
        pytest.param("1.1.1.1," * 50 + "203.0.113.7", id="many-hops"),
        # 긴 칸 셋이면 사슬이 로그 값 길이 제한(128)을 넘는다 — 오른쪽 끝이 남아야 한다.
        pytest.param("f" * 45 + "," + "e" * 45 + ",203.0.113.7", id="long-hops"),
    ],
)
def test_padded_xff_keeps_real_ip_in_log_line(purchase_api, node, xff):
    """왼쪽을 길게 채운 X-Forwarded-For 가 로그의 실제(오른쪽) 주소를 밀어내지 못한다."""
    node.reply = avatar_response(OTHER_AGENT)
    sess = FakeSession(make_product(ProductType.FREE))
    request = _FakeRequest({"X-Forwarded-For": xff})

    with structlog.testing.capture_logs() as logs, pytest.raises(ValueError):
        purchase_api.free_product(
            free_schema(),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
            request=request,
        )

    (line,) = fake_request_logs(logs, "FREE_AVATAR_REJECTED")
    assert line.endswith(",203.0.113.7")


# ---------------------------------------------------------------- 엔드포인트 수준 레벨 조회 실패


def test_free_level_lookup_failure_keeps_receipt_without_cache(purchase_api, node, worker):
    """소유 확인은 됐는데 레벨 질의만 실패하면 REQUIRED_LEVEL 영수증은 남고 AvatarLevel 은 없다."""
    node.reply = owner_then_level(None)
    sess = FakeSession(make_product(ProductType.FREE, required_level=50), None)

    with pytest.raises(ValueError, match="Avatar level -1"):
        call_free(purchase_api, sess, free_schema())

    receipts = {id(r): r for r in sess.receipts()}.values()  # 같은 영수증을 여러 번 add 한다
    assert [r.status for r in receipts] == [ReceiptStatus.REQUIRED_LEVEL]
    assert [x for x in sess.added if isinstance(x, AvatarLevel)] == []
    assert worker == []


# ---------------------------------------------------------------- 상품 없음 (영수증 유지)


def test_free_missing_product_keeps_receipt(purchase_api, node, worker):
    """상품 없음은 오래된 상품 목록을 가진 정상 클라이언트도 겪는다 — 지금처럼 INVALID 영수증을 남긴다."""
    sess = FakeSession(None)

    with pytest.raises(ValueError, match="not found or inactive"):
        call_free(purchase_api, sess, free_schema())

    assert [r.status for r in sess.receipts()] == [ReceiptStatus.INVALID]
    assert node.calls == []


# ---------------------------------------------------------------- 실제 세션 (Postgres, CI)


@pytest.mark.parametrize("endpoint", ["free_product", "mileage_product"])
def test_fake_request_leaves_session_clean(
    purchase_api, derivation_off, db_session, node, worker, endpoint
):
    """FakeSession 은 add/commit 호출만 센다. 실제 Session 에서도 가짜 거절 뒤 세션에 들어간 것
    (autoflush·cascade 포함)과 저장된 영수증이 없는지 본다."""
    from sqlalchemy import event, func, select

    product = (
        make_product(ProductType.MILEAGE, mileage_price=160)
        if endpoint == "mileage_product"
        else make_product(ProductType.FREE)
    )
    product.id = None
    product.google_sku = product.apple_sku = product.apple_sku_k = "g_test_sku_session"
    db_session.add(product)
    db_session.commit()
    before = db_session.scalar(select(func.count(Receipt.id)))
    statements = []
    conn = db_session.connection()
    listener = lambda *a, **_kw: statements.append(a[2])  # noqa: E731 — (conn, cursor, statement, …)
    event.listen(conn, "before_cursor_execute", listener)
    node.reply = avatar_response(None)
    try:
        with pytest.raises(ValueError, match="Avatar not found"):
            getattr(purchase_api, endpoint)(
                FreeReceiptSchema(
                    sku="g_test_sku_session",
                    agentAddress=OTHER_AGENT,
                    avatarAddress="0x" + "2" * 40,  # 유도 관계 없음 + 체인에 없음
                    store=Store.TEST,
                    planetId=PLANET.value.decode(),
                ),
                x_iap_packagename=PackageName.NINE_CHRONICLES_M,
                sess=db_session,
            )
    finally:
        event.remove(conn, "before_cursor_execute", listener)

    assert not db_session.new and not db_session.dirty
    assert db_session.scalar(select(func.count(Receipt.id))) == before
    # 상품 SELECT 와 노드 호출 전 rollback(시험 설비에선 savepoint 되돌리기) 말고 쓰기는 없다.
    assert not any(x.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for x in statements)
    assert len(node.calls) == 1


@pytest.mark.parametrize("endpoint", ["free_product", "mileage_product"])
def test_grant_after_rollback_reloads_product(
    purchase_api, monkeypatch, db_session, node, worker, endpoint
):
    """노드 호출 전 rollback 으로 상품 인스턴스가 만료돼도, 뒤 단계가 다시 읽어 정상 지급한다(실제 Session)."""
    from shared.models.mileage import Mileage as MileageModel

    product = (
        make_product(ProductType.MILEAGE, mileage_price=160, mileage=0)
        if endpoint == "mileage_product"
        else make_product(ProductType.FREE)
    )
    product.id = None
    product.google_sku = product.apple_sku = product.apple_sku_k = "g_test_sku_reload"
    db_session.add(product)
    if endpoint == "mileage_product":
        db_session.add(MileageModel(agent_addr=AGENT, mileage=500))
    db_session.commit()
    node.reply = avatar_response(AGENT)

    receipt = getattr(purchase_api, endpoint)(
        FreeReceiptSchema(
            sku="g_test_sku_reload",
            agentAddress=AGENT,
            avatarAddress=AVATAR,
            store=Store.TEST,
            planetId=PLANET.value.decode(),
        ),
        x_iap_packagename=PackageName.NINE_CHRONICLES_M,
        sess=db_session,
    )

    assert receipt.status == ReceiptStatus.VALID
    assert receipt.product_id == product.id
    assert len(worker) == 1



@pytest.mark.parametrize("endpoint", ["free_product", "mileage_product"])
def test_enforced_not_derived_issues_no_sql(purchase_api, db_session, node, worker, endpoint):
    """강제(기본): 실제 Session 에서도 유도 불일치 요청은 SQL 을 하나도 내지 않는다."""
    from sqlalchemy import event

    statements = []
    conn = db_session.connection()
    listener = lambda *a, **_kw: statements.append(a[2])  # noqa: E731
    event.listen(conn, "before_cursor_execute", listener)
    try:
        with pytest.raises(ValueError, match="not derived"):
            getattr(purchase_api, endpoint)(
                free_schema(AGENT, LEGACY_AVATAR),
                x_iap_packagename=PackageName.NINE_CHRONICLES_M,
                sess=db_session,
            )
    finally:
        event.remove(conn, "before_cursor_execute", listener)

    assert statements == []
    assert not db_session.new and not db_session.dirty
    assert node.calls == []
