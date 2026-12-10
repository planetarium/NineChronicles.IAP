"""2026-12-07 마일리지 탈취 뒤 보안 보강 회귀 테스트 (#507 핫픽스 다음 단계).

## 고정하는 계약

1. **요청자 증명** (`app.requester_auth`)
   - 유저 토큰: Unity `ArenaServiceManager.CreateJwt` 와 같은 ES256K 토큰(agent 개인키로 서명).
     서명자 주소가 요청의 agent 와 같아야 한다.
   - 서비스 토큰: 포탈 `get9cIapHeader` 와 같은 HS256(aud=iap, 백오피스 시크릿) — 어떤 agent 든 허용.
   - 설정이 꺼져 있으면(기본) 검증·로그만 하고 거절하지 않는다. 켜면 없으면 401, 남의 서명이면 403.
2. 무인증 조회: `GET /mileage` 는 행을 만들지 않고, 주소·플래닛 형식이 틀리면 DB 전에 400.
   `GET /purchase/history` 도 주소 형식을 본다.
3. 500 응답에 예외 원문을 싣지 않는다. 운영(stage mainnet/production)은 API 문서를 끈다.
4. 운영에서 `*_TEST` 스토어 영수증은 스토어 검증 전에 거절한다. WEB 은 livemode 결제만.
5. 구글 검증 응답의 productId 가 요청 SKU 와 다르면 거절한다.
6. 리딤 프록시는 외부 API(= 코드 소진) 호출 전에 입력 형식과 아바타 소유를 확인한다.

실행: 리포 루트에서 `PYTHONPATH=apps/api:apps/shared pytest tests/api/test_security_hardening.py`
"""

import base64
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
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
# AGENT 의 아바타 슬롯 0 주소(lib9c `avatar-state-0` 유도) — /free·/mileage 는 유도 관계부터 본다.
AVATAR = "0x1a3e21fd1332f3b17602bb291a4cbed4ff05e6f1"
PLANET = PlanetID.ODIN_INTERNAL

# ArenaService.Tests/Auth/ES256KAuthenticationHandlerTests.cs 의 실제 토큰(C# Libplanet 이 서명).
#   서명 형식(DER, SHA256(payload))이 Unity 클라이언트와 같은지 이 값으로 고정한다.
ARENA_TOKEN = (
    "eyJhbGciOiJFUzI1NksiLCJ0eXAiOiJKV1QifQ==."
    "eyJpc3MiOiJ1c2VyIiwiYXZ0X2FkciI6IjczNGQ4NzI4NWQ1ODEwOTdFMjQ3MGYzNjQ4MTBkNzYxMkMxRDJlMzgi"
    "LCJzdWIiOiIwMjc4NzZhNWVhMzI1OWQ5NGM5NTU0NDU3ZmIxNzliMzBiZmRlY2ZlYjg1Yzk0ZmNhN2NiOGFjNDNi"
    "OWFmZjVkNjQiLCJyb2xlIjoiVXNlciIsImlhdCI6MTczOTI1NDkzMSwiZXhwIjoxNzM5MjU4NTMxfQ==."
    "MEQCIDEiTFJdpYRYQ4ksR1EUu2hIWh2AqHc3ZOdEKhJcKZ2NAiBLs2Xp5mQ8DJtAFtXa8Jf8YGq7g6ieHZuVgyClsSs8Vw=="
)
ARENA_TOKEN_SIGNER = "0x8a0568ad5f797de58e24be8059e0bfcb504b1d6c"
ARENA_TOKEN_IAT = 1739254931


def _import(name):
    sys.path.insert(0, API_ROOT)
    try:
        return __import__(name, fromlist=["*"])
    finally:
        sys.path.remove(API_ROOT)


@pytest.fixture(scope="module")
def auth():
    return _import("app.requester_auth")


@pytest.fixture(scope="module")
def purchase_api():
    return _import("app.api.purchase")


@pytest.fixture(scope="module")
def mileage_api():
    return _import("app.api.mileage")


@pytest.fixture(scope="module")
def redeem_api():
    return _import("app.api.redeem")


@pytest.fixture(scope="module")
def main_module():
    return _import("main")


@pytest.fixture
def cfg(purchase_api):
    return purchase_api.config


# ---------------------------------------------------------------- 토큰 도우미


def address_of(private_key) -> str:
    from eth_keys import keys

    raw = private_key.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint
    )
    return keys.PublicKey(raw[1:]).to_address().lower()


def user_token(
    private_key=None,
    *,
    iat=None,
    exp=None,
    aud=None,
    urlsafe=False,
    tamper=False,
    alg="ES256K",
    claims=None,
):
    """Unity `ArenaServiceManager.CreateJwt` 와 같은 모양의 토큰. (헤더값, 서명자 주소)."""
    private_key = private_key or ec.generate_private_key(ec.SECP256K1())
    now = int(time.time())
    iat = now if iat is None else iat
    exp = iat + 3600 if exp is None else exp
    payload = {
        "iss": "user",
        "avt_adr": AVATAR[2:],
        "sub": private_key.public_key()
        .public_bytes(Encoding.X962, PublicFormat.CompressedPoint)
        .hex(),
        "role": "User",
        "iat": iat,
        "exp": exp,
    }
    if aud is not None:
        payload["aud"] = aud
    payload.update(claims or {})
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode()
    signature = private_key.sign(payload_bytes, ec.ECDSA(hashes.SHA256()))
    if tamper:  # 서명 뒤에 내용을 바꾼다
        payload["exp"] = exp + 1
        payload_bytes = json.dumps(payload, separators=(",", ":")).encode()
    enc = base64.urlsafe_b64encode if urlsafe else base64.b64encode
    header = enc(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    token = b".".join([header, enc(payload_bytes), enc(signature)]).decode()
    return f"Bearer {token}", address_of(private_key)


def service_token(secret=None, *, lifetime=timedelta(seconds=60), aud="iap"):
    """포탈 `get9cIapHeader` 와 같은 서비스 토큰."""
    from app.config import config

    now = datetime.now(tz=timezone.utc)
    data = {"iss": "9C", "iat": now, "exp": now + lifetime}
    if aud:
        data["aud"] = aud
    return "Bearer " + jwt.encode(
        data, secret or config.backoffice_jwt_secret, algorithm="HS256"
    )


# ---------------------------------------------------------------- 1. 토큰 검증


def test_arena_token_from_libplanet_verifies(auth):
    requester = auth.authenticate(f"Bearer {ARENA_TOKEN}", now=ARENA_TOKEN_IAT + 10)
    assert requester.kind == "user"
    assert requester.address == ARENA_TOKEN_SIGNER


def test_arena_token_expired_now(auth):
    with pytest.raises(auth.RequesterAuthError) as e:
        auth.authenticate(f"Bearer {ARENA_TOKEN}")
    assert e.value.status_code == 401


@pytest.mark.parametrize("urlsafe", [False, True])
def test_user_token_verifies_and_yields_signer(auth, urlsafe):
    header, signer = user_token(urlsafe=urlsafe)
    requester = auth.authenticate(header)
    assert requester.kind == "user"
    assert requester.address == signer


@pytest.mark.parametrize("aud", ["iap", ["arena", "iap"]])
def test_user_token_with_iap_audience(auth, aud):
    header, signer = user_token(aud=aud)
    requester = auth.authenticate(header)
    assert requester.address == signer
    assert requester.has_audience is True


def test_user_token_without_audience_is_marked(auth):
    header, _ = user_token()
    assert auth.authenticate(header).has_audience is False


@pytest.mark.parametrize("lifetime, ok", [(3600, True), (3601, True), (3606, False)])
def test_user_token_lifetime_boundary(auth, lifetime, ok):
    """Unity `CreateJwt` 는 iat·exp 를 UtcNow 두 번으로 만들어 가끔 3601 이 된다 — 받아야 한다."""
    now = int(time.time())
    header, _ = user_token(iat=now, exp=now + lifetime)
    if ok:
        assert auth.authenticate(header).kind == "user"
    else:
        with pytest.raises(auth.RequesterAuthError):
            auth.authenticate(header)


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"tamper": True}, id="payload-changed-after-signing"),
        pytest.param({"exp": int(time.time()) - 1}, id="expired"),
        pytest.param(
            {"iat": int(time.time()) + 600, "exp": int(time.time()) + 1200},
            id="issued-in-future",
        ),
        pytest.param(
            {"iat": int(time.time()), "exp": int(time.time()) + 7200},
            id="lifetime-too-long",
        ),
        pytest.param({"aud": "arena"}, id="other-audience"),
        pytest.param({"alg": "none"}, id="alg-none"),
        # NaN 은 모든 비교가 거짓이라 만료·수명 검사를 통과해 버린다(검토 지적)
        pytest.param({"claims": {"exp": float("nan")}}, id="exp-nan"),
        pytest.param({"claims": {"iat": float("nan")}}, id="iat-nan"),
        pytest.param(
            {"claims": {"iat": -(10**400), "exp": float("inf")}},
            id="iat-huge-exp-inf",
        ),
        pytest.param({"claims": {"exp": "9999999999"}}, id="exp-string"),
        pytest.param({"claims": {"exp": True}}, id="exp-bool"),
    ],
)
def test_bad_user_token_is_401(auth, kwargs):
    header, _ = user_token(**kwargs)
    with pytest.raises(auth.RequesterAuthError) as e:
        auth.authenticate(header)
    assert e.value.status_code == 401


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Basic abc",
        "Bearer a.b",
        "Bearer !!!.@@@.###",
        "Bearer x.y.z",
    ],
)
def test_malformed_header_is_401(auth, header):
    with pytest.raises(auth.RequesterAuthError) as e:
        auth.authenticate(header)
    assert e.value.status_code == 401


def nested_part(depth=5000):
    return base64.b64encode(b"[" * depth + b"]" * depth).decode()


ES256K_HEADER = base64.b64encode(b'{"alg":"ES256K","typ":"JWT"}').decode()

# 파싱 중 ValueError 가 아닌 예외(RecursionError 등)를 내던 입력들 — 500 이 아니라 401 이어야 한다.
WEIRD_HEADERS = [
    pytest.param(lambda: f"Bearer {nested_part()}.e30.e30", id="nested-header-json"),
    pytest.param(
        lambda: f"Bearer {ES256K_HEADER}.{nested_part(1500)}.e30",
        id="nested-payload-json",
    ),
    pytest.param(lambda: "Bearer " + "A" * 5000 + ".e30.e30", id="oversized-token"),
    pytest.param(lambda: "Bearer \u00e9\u00e9.\u00e9.\u00e9", id="non-ascii"),
]


@pytest.mark.parametrize("header_fn", WEIRD_HEADERS)
def test_weird_header_is_401(auth, header_fn):
    with pytest.raises(auth.RequesterAuthError) as e:
        auth.authenticate(header_fn())
    assert e.value.status_code == 401


def test_hs256_signed_with_public_key_is_401(auth):
    """알고리즘 혼동 — 유저 공개키를 HMAC 시크릿으로 쓴 HS256 토큰은 서비스로 통하면 안 된다."""
    priv = ec.generate_private_key(ec.SECP256K1())
    pub_hex = (
        priv.public_key()
        .public_bytes(Encoding.X962, PublicFormat.CompressedPoint)
        .hex()
    )
    now = int(time.time())
    token = jwt.encode(
        {"sub": pub_hex, "aud": "iap", "iat": now, "exp": now + 60},
        pub_hex,
        algorithm="HS256",
    )
    with pytest.raises(auth.RequesterAuthError):
        auth.authenticate(f"Bearer {token}")


def test_service_token_is_accepted(auth):
    requester = auth.authenticate(service_token())
    assert requester.kind == "service"
    assert requester.address is None


@pytest.mark.parametrize(
    "header_fn",
    [
        pytest.param(lambda: service_token("wrong-secret"), id="wrong-secret"),
        pytest.param(lambda: service_token(aud=None), id="no-audience"),
        pytest.param(
            lambda: service_token(lifetime=timedelta(hours=2)), id="lifetime-too-long"
        ),
        pytest.param(
            lambda: service_token(lifetime=timedelta(seconds=-10)), id="expired"
        ),
    ],
)
def test_bad_service_token_is_401(auth, header_fn):
    with pytest.raises(auth.RequesterAuthError) as e:
        auth.authenticate(header_fn())
    assert e.value.status_code == 401


# ---------------------------------------------------------------- check_requester


def test_check_requester_matching_signer(auth):
    header, signer = user_token()
    requester = auth.check_requester(header, signer, enforce=True, endpoint="t")
    assert requester.address == signer


def test_check_requester_signer_is_case_insensitive_and_0x_optional(auth):
    header, signer = user_token()
    assert auth.check_requester(header, signer[2:].upper(), enforce=True, endpoint="t")


def test_check_requester_other_agent_is_403(auth):
    header, _ = user_token()
    with pytest.raises(HTTPException) as e:
        auth.check_requester(header, AGENT, enforce=True, endpoint="t")
    assert e.value.status_code == 403


@pytest.mark.parametrize("header_fn", WEIRD_HEADERS)
def test_check_requester_weird_header_is_401_when_enforced(auth, header_fn):
    with pytest.raises(HTTPException) as e:
        auth.check_requester(header_fn(), AGENT, enforce=True, endpoint="t")
    assert e.value.status_code == 401


def test_check_requester_missing_is_401_when_enforced(auth):
    with pytest.raises(HTTPException) as e:
        auth.check_requester(None, AGENT, enforce=True, endpoint="t")
    assert e.value.status_code == 401


def test_check_requester_service_token_any_agent(auth):
    assert auth.check_requester(service_token(), AGENT, enforce=True, endpoint="t")


@pytest.mark.parametrize(
    "header_fn",
    [
        pytest.param(lambda: None, id="missing"),
        pytest.param(lambda: "Bearer x.y.z", id="garbage"),
        pytest.param(lambda: user_token()[0], id="other-signer"),
        *WEIRD_HEADERS,
    ],
)
def test_check_requester_observe_mode_never_rejects(auth, header_fn):
    """기본(꺼짐)은 거절하지 않는다 — 기존 클라이언트(Unity·포탈)가 그대로 동작해야 한다."""
    assert auth.check_requester(header_fn(), AGENT, enforce=False, endpoint="t") is None


# ---------------------------------------------------------------- /free·/mileage 요청자 증명


class FakeSession:
    def __init__(self, *scalars):
        self._scalars = list(scalars)
        self.added = []
        self.commits = 0

    def scalar(self, *_a, **_kw):
        return self._scalars.pop(0) if self._scalars else None

    def scalars(self, *_a, **_kw):
        raise AssertionError("DB must not be queried")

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


def free_schema(agent=AGENT):
    from shared.utils.address import derive_avatar_address

    return FreeReceiptSchema(
        sku="g_test_sku",
        agentAddress=agent,
        # 서명자 agent 가 시험마다 달라서 그 agent 의 슬롯 0 아바타를 쓴다(/free·/mileage 는 유도 관계부터 본다).
        avatarAddress=derive_avatar_address(agent.lower(), 0),
        store=Store.GOOGLE,
        planetId=PLANET.value.decode(),
    )


PURCHASE_ENDPOINTS = ["free_product", "mileage_product"]


@pytest.mark.parametrize("endpoint", PURCHASE_ENDPOINTS)
@pytest.mark.parametrize(
    "header_fn, status",
    [
        pytest.param(lambda: None, 401, id="no-proof"),
        pytest.param(lambda: "Bearer x.y.z", 401, id="garbage-proof"),
        pytest.param(lambda: user_token()[0], 403, id="other-agent-signed"),
    ],
)
def test_purchase_rejects_without_proof_when_enforced(
    purchase_api, cfg, monkeypatch, endpoint, header_fn, status
):
    monkeypatch.setattr(cfg, "require_requester_auth_for_purchase", True)
    sess = FakeSession()

    with pytest.raises(HTTPException) as e:
        getattr(purchase_api, endpoint)(
            free_schema(),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            authorization=header_fn(),
            sess=sess,
        )

    assert e.value.status_code == status
    assert sess.added == []  # 영수증도 만들지 않는다
    assert sess.commits == 0


@pytest.mark.parametrize("endpoint", PURCHASE_ENDPOINTS)
@pytest.mark.parametrize("use_service", [False, True])
def test_purchase_passes_proof_when_enforced(
    purchase_api, cfg, monkeypatch, endpoint, use_service
):
    """증명이 맞으면 기존 흐름으로 들어간다(여기선 상품이 없어 INVALID 로 끝난다)."""
    monkeypatch.setattr(cfg, "require_requester_auth_for_purchase", True)
    if use_service:
        header, agent = service_token(), AGENT
    else:
        header, agent = user_token()
    sess = FakeSession()  # 상품 조회 → None

    with pytest.raises(ValueError, match="not found or inactive"):
        getattr(purchase_api, endpoint)(
            free_schema(agent),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            authorization=header,
            sess=sess,
        )


@pytest.mark.parametrize("endpoint", PURCHASE_ENDPOINTS)
def test_purchase_without_proof_unchanged_by_default(purchase_api, cfg, endpoint):
    assert cfg.require_requester_auth_for_purchase is False
    sess = FakeSession()

    with pytest.raises(ValueError, match="not found or inactive"):
        getattr(purchase_api, endpoint)(
            free_schema(),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )


# ---------------------------------------------------------------- /purchase/log 신호


def test_log_signal_needs_proof_when_enforced(purchase_api, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "require_requester_auth_for_purchase_signal", True)
    saved = []
    monkeypatch.setattr(
        purchase_api, "save_purchase_signal", lambda *a, **kw: saved.append(a)
    )

    resp = purchase_api.log_request_product(
        planet_id=PLANET.value.decode(),
        agent_address=AGENT,
        avatar_address=AVATAR,
        product_id="g_test_sku",
        order_id="GPA.1",
        data=purchase_api.PURCHASE_SUCCESS_STAGE,
        authorization=None,
        sess=FakeSession(),
    )

    assert resp.status_code == 200  # 로깅 엔드포인트라 응답은 그대로
    assert saved == []

    header, signer = user_token()
    purchase_api.log_request_product(
        planet_id=PLANET.value.decode(),
        agent_address=signer,
        avatar_address=AVATAR,
        product_id="g_test_sku",
        order_id="GPA.2",
        data=purchase_api.PURCHASE_SUCCESS_STAGE,
        authorization=header,
        sess=FakeSession(),
    )
    assert len(saved) == 1


@pytest.mark.parametrize("purchase_flag", [False, True])
@pytest.mark.parametrize(
    "header_fn",
    [
        pytest.param(lambda: None, id="no-header"),
        pytest.param(lambda: f"Bearer {nested_part()}.e30.e30", id="nested-json"),
    ],
)
def test_log_signal_recorded_without_proof_by_default(
    purchase_api, cfg, monkeypatch, purchase_flag, header_fn
):
    """신호 기록은 자기 플래그로만 켠다 — 구매 플래그를 켜도, 깨진 헤더가 와도 지금처럼 기록·200."""
    monkeypatch.setattr(cfg, "require_requester_auth_for_purchase", purchase_flag)
    saved = []
    monkeypatch.setattr(
        purchase_api, "save_purchase_signal", lambda *a, **kw: saved.append(a)
    )
    purchase_api.log_request_product(
        planet_id=PLANET.value.decode(),
        agent_address=AGENT,
        avatar_address=AVATAR,
        product_id="g_test_sku",
        order_id="GPA.3",
        data=purchase_api.PURCHASE_SUCCESS_STAGE,
        authorization=header_fn(),
        sess=FakeSession(),
    )
    assert len(saved) == 1


# ---------------------------------------------------------------- 2. GET /mileage


def call_get_mileage(mileage_api, sess, agent=AGENT, planet=None, authorization=None):
    return mileage_api.get_mileage(
        agent_addr=agent,
        planet_id=planet or PLANET.value.decode(),
        authorization=authorization,
        sess=sess,
    )


def test_get_mileage_unknown_agent_returns_zero_without_insert(mileage_api):
    sess = FakeSession()  # 행 없음

    result = call_get_mileage(mileage_api, sess)

    assert result.mileage == 0
    assert result.agent_addr == AGENT
    assert sess.added == [] and sess.commits == 0


def test_get_mileage_existing_row(mileage_api):
    sess = FakeSession(Mileage(id=7, agent_addr=AGENT, mileage=320))

    result = call_get_mileage(mileage_api, sess)

    assert (result.id, result.mileage, result.agent_addr) == (7, 320, AGENT)
    assert result.planet_id == PLANET


def test_get_mileage_accepts_address_without_0x(mileage_api):
    """Unity 는 `Address.ToHex()`(0x 없음)를 보낸다."""
    result = call_get_mileage(mileage_api, FakeSession(), agent=AGENT[2:].upper())
    assert result.agent_addr == AGENT


@pytest.mark.parametrize(
    "agent",
    ["0x../../../../etc/passwd", "0x{{7*7}}", "0x" + "1" * 39, "", "0xx'y"],
)
def test_get_mileage_rejects_malformed_address_before_db(mileage_api, agent):
    sess = FakeSession()
    with pytest.raises(ValueError, match="address"):
        call_get_mileage(mileage_api, sess, agent=agent)
    assert sess.added == [] and sess.commits == 0


def test_get_mileage_rejects_bad_planet_before_db(mileage_api):
    class NoDB(FakeSession):
        def scalar(self, *_a, **_kw):
            raise AssertionError("DB must not be queried")

    with pytest.raises(ValueError):
        call_get_mileage(mileage_api, NoDB(), planet="0xnotaplanet")


def test_get_mileage_lookup_auth_when_enforced(mileage_api, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "require_requester_auth_for_lookup", True)
    with pytest.raises(HTTPException) as e:
        call_get_mileage(mileage_api, FakeSession())
    assert e.value.status_code == 401

    header, signer = user_token()
    with pytest.raises(HTTPException) as e:
        call_get_mileage(mileage_api, FakeSession(), authorization=header)
    assert e.value.status_code == 403

    result = call_get_mileage(
        mileage_api, FakeSession(), agent=signer, authorization=header
    )
    assert result.agent_addr == signer
    assert call_get_mileage(mileage_api, FakeSession(), authorization=service_token())


# ---------------------------------------------------------------- GET /purchase/history


def test_history_rejects_malformed_address(purchase_api):
    with pytest.raises(ValueError, match="address"):
        purchase_api.purchase_history(
            agent_addr="0x{{7*7}}", authorization=None, sess=FakeSession()
        )


def test_history_lookup_auth_when_enforced(purchase_api, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "require_requester_auth_for_lookup", True)
    with pytest.raises(HTTPException) as e:
        purchase_api.purchase_history(
            agent_addr=AGENT, authorization=None, sess=FakeSession()
        )
    assert e.value.status_code == 401


# ---------------------------------------------------------------- 3. 500·API 문서


def test_500_does_not_leak_exception_text(main_module):
    secret = "INSERT INTO receipt (store, order_id) VALUES ('APPLE_TEST', NULL)"
    resp = main_module.handle_500(None, Exception(secret))
    body = resp.body.decode()
    assert resp.status_code == 500
    assert "INSERT" not in body and "APPLE_TEST" not in body
    assert "error_id=" in body


@pytest.mark.parametrize(
    "stage, expose, docs_on",
    [
        ("mainnet", None, False),
        ("production", None, False),
        ("internal", None, True),
        ("development", None, True),
        ("mainnet", True, True),  # 운영에서도 명시적으로 켤 수는 있다
        ("internal", False, False),
    ],
)
def test_api_docs_off_on_prod(main_module, stage, expose, docs_on):
    urls = main_module.api_docs_urls(stage, expose)
    if docs_on:
        assert urls == {
            "docs_url": "/docs",
            "redoc_url": "/redoc",
            "openapi_url": "/openapi.json",
        }
    else:
        assert urls == {"docs_url": None, "redoc_url": None, "openapi_url": None}


# ---------------------------------------------------------------- 4. 운영 *_TEST 스토어


def make_product(product_type=ProductType.IAP, **kw):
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
        mileage=0,
        **kw,
    )


def google_receipt(store):
    order = {
        "orderId": "GPA.0000-0000",
        "productId": "g_test_sku",
        "purchaseToken": "tok",
        "purchaseTime": 0,
    }
    return ReceiptSchema(
        data={
            "Store": "GooglePlay",
            "Payload": json.dumps({"json": json.dumps(order)}),
        },
        store=store,
        agentAddress=AGENT,
        avatarAddress=AVATAR,
        planetId=PLANET.value.decode(),
    )


def forbid(*_a, **_kw):
    raise AssertionError("store validator must not be called")


@pytest.mark.parametrize("stage", ["mainnet", "production"])
def test_prod_rejects_google_test_store_before_validation(
    purchase_api, cfg, monkeypatch, stage
):
    monkeypatch.setattr(cfg, "stage", stage)
    monkeypatch.setattr(purchase_api, "validate_google", forbid)
    monkeypatch.setattr(purchase_api, "ack_google", forbid)
    sess = FakeSession(None, make_product())  # prev_receipt 없음, 상품 있음

    with pytest.raises(ValueError, match="not allowed"):
        purchase_api.request_product(
            google_receipt(Store.GOOGLE_TEST),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )

    receipt = [x for x in sess.added if isinstance(x, Receipt)][0]
    assert receipt.status == ReceiptStatus.INVALID


@pytest.mark.parametrize("stage", ["mainnet", "production"])
def test_prod_rejects_test_store(purchase_api, cfg, monkeypatch, stage):
    monkeypatch.setattr(cfg, "stage", stage)
    data = {"productId": 1, "orderId": "test-order", "purchaseTime": 0}
    sess = FakeSession(None, make_product())

    with pytest.raises(ValueError, match="not allowed"):
        purchase_api.request_product(
            ReceiptSchema(
                data=data,
                store=Store.TEST,
                agentAddress=AGENT,
                avatarAddress=AVATAR,
                planetId=PLANET.value.decode(),
            ),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )


def test_internal_still_validates_google_test_store(purchase_api, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "stage", "internal")
    called = []

    def fake_validate(*a, **kw):
        called.append(a)
        return False, "nope", None

    monkeypatch.setattr(purchase_api, "validate_google", fake_validate)
    sess = FakeSession(None, make_product())

    with pytest.raises(ValueError, match="nope"):
        purchase_api.request_product(
            google_receipt(Store.GOOGLE_TEST),
            x_iap_packagename=PackageName.NINE_CHRONICLES_M,
            sess=sess,
        )
    assert len(called) == 1


def web_receipt():
    return ReceiptSchema(
        data={
            "Store": "WebPayment",
            "orderId": "pi_123",
            "productId": 1,
            "purchaseTime": 0,
        },
        store=Store.WEB,
        agentAddress=AGENT,
        avatarAddress=AVATAR,
        planetId=PLANET.value.decode(),
    )


@pytest.mark.parametrize(
    "stage, livemode, ok",
    [("mainnet", False, False), ("mainnet", True, True), ("internal", False, True)],
)
def test_web_requires_livemode_on_prod(
    purchase_api, cfg, monkeypatch, stage, livemode, ok
):
    from decimal import Decimal

    from shared.models.product import Price
    from shared.schemas.receipt import WebPurchaseSchema

    monkeypatch.setattr(cfg, "stage", stage)
    purchase = WebPurchaseSchema(
        orderId="pi_123",
        productId=1,
        purchaseDate=datetime.now(tz=timezone.utc),
        amount=499,
        currency="usd",
        status="succeeded",
        livemode=livemode,
    )
    monkeypatch.setattr(
        purchase_api, "validate_web", lambda **_kw: (True, "", purchase)
    )
    # 지급 경로는 이 테스트의 관심 밖 — 상품 시간 검사 뒤 첫 단계에서 끊는다.
    monkeypatch.setattr(
        purchase_api,
        "check_required_level",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("reached-grant")),
    )
    sess = FakeSession(None, make_product(), Price(product_id=1, price=Decimal("4.99")))

    expected = RuntimeError if ok else ValueError
    with pytest.raises(expected) as e:
        purchase_api.request_product(
            web_receipt(), x_iap_packagename=PackageName.NINE_CHRONICLES_WEB, sess=sess
        )
    if not ok:
        assert "livemode" in str(e.value)
        receipt = [x for x in sess.added if isinstance(x, Receipt)][0]
        assert receipt.status == ReceiptStatus.INVALID


# ---------------------------------------------------------------- 5. 구글 productId 대조


def google_response(**over):
    resp = {
        "kind": "androidpublisher#productPurchase",
        "purchaseTimeMillis": "1700000000000",
        "purchaseState": 0,
        "consumptionState": 0,
        "orderId": "GPA.1",
        "regionCode": "KR",
        "acknowledgementState": 0,
    }
    resp.update(over)
    return resp


@pytest.mark.parametrize(
    "product_id, ok",
    [("g_cheap_sku", False), ("g_test_sku", True), (None, True)],
)
def test_google_validation_checks_product_id(monkeypatch, product_id, ok):
    from shared.validator import google

    over = {} if product_id is None else {"productId": product_id}

    class Client:
        def purchases(self):
            return self

        def products(self):
            return self

        def get(self, **_kw):
            return self

        def execute(self):
            return google_response(**over)

    monkeypatch.setattr(google, "get_google_client", lambda _c: Client())
    success, msg, _ = google.validate_google(
        "cred", "pkg", "GPA.1", "g_test_sku", "tok"
    )
    assert success is ok
    if not ok:
        assert "Product ID mismatch" in msg


# ---------------------------------------------------------------- 6. 리딤 입력 검증


def redeem_request(**over):
    from shared.schemas.redeem import RedeemRequestSchema

    data = {
        "code": "9C-PLT-A3F7-9B2C-E8D1-4F6A",
        "target_user_id": "8b0e6b8e-3f0a-4f1e-9d55-0a1b2c3d4e5f",
        "service_id": "9C",
        "agent_address": AGENT,
        "avatar_address": AVATAR,
        "planet_id": PLANET.value.decode(),
        "package_name": PackageName.NINE_CHRONICLES_WEB.value,
    }
    data.update(over)
    return RedeemRequestSchema(**data)


@pytest.fixture
def redeem_env(monkeypatch, redeem_api):
    """외부 리딤 API·소유 확인 호출을 기록한다."""

    class Env:
        external = []
        owner_calls = []
        owner_reply = None

    env = Env()
    env.external = []
    env.owner_calls = []

    def fake_owner(planet_id, agent_addr, avatar_addr):
        env.owner_calls.append((planet_id, agent_addr, avatar_addr))
        return env.owner_reply

    monkeypatch.setattr(redeem_api, "verify_avatar_owner_of", fake_owner)
    monkeypatch.setattr(
        redeem_api.requests,
        "post",
        lambda *a, **kw: env.external.append(kw)
        or (_ for _ in ()).throw(
            AssertionError("external redeem API must not be called")
        ),
    )
    monkeypatch.setattr(redeem_api, "generate_redeem_jwt", lambda _sid: "redeem-token")
    return env


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"code": "9C-PLT'; DROP"}, id="code-injection"),
        pytest.param({"code": ""}, id="code-empty"),
        pytest.param({"code": "A" * 65}, id="code-too-long"),
        pytest.param({"target_user_id": "x" * 129}, id="target-too-long"),
        pytest.param({"target_user_id": "a b"}, id="target-space"),
        pytest.param({"planet_id": "0xnotaplanet"}, id="planet-unknown"),
        pytest.param({"package_name": "com.evil.app"}, id="package-unknown"),
    ],
)
def test_redeem_rejects_bad_input_before_consuming_code(redeem_api, redeem_env, over):
    with pytest.raises(HTTPException) as e:
        redeem_api.redeem_code(redeem_request(**over), sess=FakeSession())
    assert e.value.status_code == 400
    assert redeem_env.external == []
    assert redeem_env.owner_calls == []


def test_redeem_code_with_surrounding_spaces_is_passed_through(redeem_api, redeem_env):
    """포탈은 trim 해서 검사하고 원문을 보낸다 — 앞뒤 공백 때문에 거절하지 않는다."""
    redeem_env.owner_reply = None
    with pytest.raises(HTTPException) as e:
        redeem_api.redeem_code(
            redeem_request(code=" 9C-PLT-A3F7-9B2C-E8D1-4F6A "), sess=FakeSession()
        )
    # 입력 검증은 통과하고 외부 API 단계(여기선 AssertionError → 500)까지 간다
    assert e.value.status_code == 500
    assert len(redeem_env.external) == 1
    assert redeem_env.external[0]["json"]["code"] == " 9C-PLT-A3F7-9B2C-E8D1-4F6A "


@pytest.mark.parametrize(
    "reply, status",
    [
        ("Avatar not found on chain", 400),
        ("Avatar is not owned by agent", 400),
        ("Avatar lookup failed :: ConnectionError", 503),
    ],
)
def test_redeem_checks_avatar_owner_before_consuming_code(
    redeem_api, redeem_env, reply, status
):
    redeem_env.owner_reply = reply
    with pytest.raises(HTTPException) as e:
        redeem_api.redeem_code(redeem_request(), sess=FakeSession())
    assert e.value.status_code == status
    assert redeem_env.external == []
    assert redeem_env.owner_calls == [(PLANET, AGENT, AVATAR)]


def test_redeem_requester_auth_when_enforced(redeem_api, redeem_env, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "require_requester_auth_for_purchase", True)
    with pytest.raises(HTTPException) as e:
        redeem_api.redeem_code(redeem_request(), authorization=None, sess=FakeSession())
    assert e.value.status_code == 401
    assert redeem_env.external == [] and redeem_env.owner_calls == []

    header, _ = user_token()
    with pytest.raises(HTTPException) as e:
        redeem_api.redeem_code(
            redeem_request(), authorization=header, sess=FakeSession()
        )
    assert e.value.status_code == 403
    assert redeem_env.external == []
