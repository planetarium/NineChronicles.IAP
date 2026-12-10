"""요청자 증명 — "이 요청을 보낸 쪽이 그 agent 의 주인(또는 우리 서비스)인가".

2026-12-07 무인증 `/purchase/mileage` 로 남의 agent 마일리지가 털렸다. #507 이 아바타 소유를
지급 직전에 확인하지만, "요청자가 그 agent 인가"는 여전히 아무도 묻지 않는다. 이 모듈이 그 증명을
검증한다. 강제 여부는 설정(`require_requester_auth_for_*`)으로 켜고, 기본은 꺼 둔다 — 꺼져 있으면
검증해서 로그만 남긴다(클라이언트가 토큰을 붙였는지 켜기 전에 로그로 확인한다).

## 받는 토큰 (`Authorization: Bearer <token>`)

1. **유저 토큰(ES256K)** — Unity `ArenaServiceManager.CreateJwt` 와 같은 형식이라 클라이언트가
   그대로 재사용할 수 있다.
   - `header.payload.signature`, 각 부분은 base64(표준·URL-safe, 패딩 유무 모두 허용)
   - header: `{"alg": "ES256K", "typ": "JWT"}`
   - payload: `sub`(agent 공개키 hex, 압축 33바이트 또는 비압축 65바이트), `iat`·`exp`(유닉스 초).
     `aud` 는 넣지 않아도 되지만 넣으면 `"iap"` 이어야 한다. 그 밖의 필드(`avt_adr` 등)는 보지 않는다.
   - signature: agent 개인키로 **payload 바이트**(디코딩한 원문)에 한 ECDSA secp256k1 서명, DER.
     Libplanet `PrivateKey.Sign(payloadBytes)` 결과 그대로(SHA-256 후 서명).
   - 서명자 주소(공개키의 keccak256 하위 20바이트)가 요청의 agent 와 같아야 한다.
   - `iat`·`exp` 는 유한한 수. `exp` 가 지났거나, `iat` 가 미래(60초 넘게)이거나, 수명(`exp - iat`)이
     1시간(+5초 여유)을 넘으면 거절.
2. **서비스 토큰(HS256)** — 포탈 `get9cIapHeader` 가 이미 보내는 것과 같다(관리자 API 와 같은
   시크릿·`aud: "iap"`·수명 1시간 이하). 포탈은 자기 쪽에서 유저를 인증한 뒤 부르므로 agent 를 묻지 않는다.
"""

import base64
import binascii
import json
import time
from dataclasses import dataclass
from typing import Optional

import jwt
import structlog
from Crypto.Hash import keccak
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException
from shared.utils.address import format_addr, short_addr

from app.config import config

logger = structlog.get_logger(__name__)

AUDIENCE = "iap"
MAX_TOKEN_LIFETIME_SECONDS = 3600
CLOCK_SKEW_SECONDS = 60
# Unity `CreateJwt` 는 iat·exp 를 UtcNow 두 번 호출로 따로 만든다 — 그 사이 초가 넘어가면 3601.
LIFETIME_SLACK_SECONDS = 5
# 정상 토큰은 수백 바이트다. 깊게 중첩된 JSON(RecursionError) 같은 입력을 파싱 전에 자른다.
MAX_TOKEN_LENGTH = 4096
# json.loads 가 던질 수 있는 것 — RecursionError 는 ValueError 가 아니다.
_PARSE_ERRORS = (ValueError, binascii.Error, RecursionError)


@dataclass(frozen=True)
class Requester:
    kind: str  # "user" | "service"
    address: Optional[str] = None  # user 일 때 서명자 agent 주소(0x + 소문자)
    has_audience: bool = True  # user 토큰에 `aud` 가 있었나(없어도 지금은 받는다)


class RequesterAuthError(Exception):
    def __init__(self, status_code: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


def _fail(reason: str, status_code: int = 401) -> RequesterAuthError:
    return RequesterAuthError(status_code, reason)


def _b64decode(part: str) -> bytes:
    """표준·URL-safe base64 모두, 패딩 유무 상관없이. 틀리면 ValueError."""
    s = part.strip()
    s += "=" * (-len(s) % 4)
    altchars = b"-_" if ("-" in s or "_" in s) else None
    return base64.b64decode(s, altchars=altchars, validate=True)


def public_key_to_address(public_key: ec.EllipticCurvePublicKey) -> str:
    raw = public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    k = keccak.new(digest_bits=256)
    k.update(raw[1:])
    return "0x" + k.hexdigest()[-40:]


def _authenticate_user(parts, now: float) -> Requester:
    try:
        payload_bytes = _b64decode(parts[1])
        signature = _b64decode(parts[2])
        claims = json.loads(payload_bytes)
    except _PARSE_ERRORS:
        raise _fail("malformed token")
    if not isinstance(claims, dict):
        raise _fail("malformed token")

    try:
        public_key = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256K1(), bytes.fromhex(str(claims.get("sub", "")))
        )
    except ValueError:
        raise _fail("invalid public key")
    try:
        public_key.verify(signature, payload_bytes, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        raise _fail("invalid signature")

    # 서명이 맞은 뒤에야 내용을 믿는다.
    iat, exp = claims.get("iat"), claims.get("exp")
    # 정수(또는 유한한 실수)만 — NaN 은 모든 비교가 거짓이라 만료·수명 검사를 통째로 통과하고,
    #   아주 큰 수는 뺄셈에서 OverflowError 가 난다.
    if not all(
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        # NaN·inf 는 이 비교가 거짓이다. isfinite 를 먼저 부르면 아주 큰 int 에서 OverflowError.
        and abs(x) < 2**53
        for x in (iat, exp)
    ):
        raise _fail("iat and exp are required")
    if exp <= now:
        raise _fail("token expired")
    if iat > now + CLOCK_SKEW_SECONDS:
        raise _fail("token issued in the future")
    if exp - iat > MAX_TOKEN_LIFETIME_SECONDS + LIFETIME_SLACK_SECONDS:
        raise _fail("token lifetime too long")
    if "aud" in claims:
        aud = claims["aud"]
        if not (aud == AUDIENCE or (isinstance(aud, list) and AUDIENCE in aud)):
            raise _fail("invalid audience")

    return Requester(
        kind="user",
        address=public_key_to_address(public_key),
        has_audience="aud" in claims,
    )


def _authenticate_service(token: str) -> Requester:
    """`app.utils.verify_token`(관리자 API)과 같은 조건 — 시크릿·HS256·aud=iap·수명 1시간 이하."""
    try:
        claims = jwt.decode(
            token,
            config.backoffice_jwt_secret,
            audience=AUDIENCE,
            algorithms=["HS256"],
            options={"require": ["iat", "exp", "aud"]},
        )
    except jwt.PyJWTError as e:
        raise _fail(f"invalid service token :: {type(e).__name__}")
    if claims["exp"] - claims["iat"] > MAX_TOKEN_LIFETIME_SECONDS:
        raise _fail("token lifetime too long")
    return Requester(kind="service")


def authenticate(
    authorization: Optional[str], now: Optional[float] = None
) -> Requester:
    """`Authorization` 헤더를 검증해 요청자를 돌려준다. 실패하면 RequesterAuthError(401)."""
    if not authorization:
        raise _fail("missing Authorization header")
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise _fail("Authorization must be `Bearer <token>`")
    if len(token) > MAX_TOKEN_LENGTH:
        raise _fail("malformed token")
    parts = token.split(".")
    if len(parts) != 3:
        raise _fail("malformed token")
    try:
        header = json.loads(_b64decode(parts[0]))
    except _PARSE_ERRORS:
        raise _fail("malformed token")
    alg = header.get("alg") if isinstance(header, dict) else None
    if alg == "ES256K":
        return _authenticate_user(parts, time.time() if now is None else now)
    if alg == "HS256":
        return _authenticate_service(token)
    raise _fail("unsupported token algorithm")


def check_requester(
    authorization: Optional[str],
    agent_addr: Optional[str],
    *,
    enforce: bool,
    endpoint: str,
) -> Optional[Requester]:
    """요청자가 `agent_addr` 의 주인(또는 서비스)인지 확인한다.

    - 맞으면 Requester 를 돌려준다.
    - 틀리면 `enforce` 일 때 HTTPException(401 증명 없음·무효 / 403 다른 agent 의 서명).
      `enforce` 가 아니면(기본) 로그만 남기고 None — 기존 클라이언트 동작을 바꾸지 않는다.

    결과는 엔드포인트마다 `[REQUESTER_AUTH] <endpoint> :: outcome=…` 한 줄로 남긴다
    (ok_user·ok_service·missing·invalid·mismatch). 켜기 전에 이 비율로 클라이언트 준비 정도와
    기기 시계 오차로 인한 거절을 본다. 유저 토큰에 `aud` 가 없으면 `aud=none` 을 붙인다
    (나중에 `aud: "iap"` 를 필수로 할 때의 근거).
    """
    agent = format_addr(agent_addr or "")
    try:
        try:
            requester = authenticate(authorization)
        except RequesterAuthError:
            raise
        except Exception as e:  # noqa: BLE001 — 어떤 입력이든 500 이 아니라 "무효 증명"이다
            raise _fail(f"malformed token :: {type(e).__name__}")
        if requester.kind == "user" and requester.address != agent:
            raise _fail("token signer is not the agent", status_code=403)
        aud = "" if requester.has_audience else " aud=none"
        logger.info(
            f"[REQUESTER_AUTH] {endpoint} :: outcome=ok_{requester.kind}{aud} enforce={enforce}"
        )
        return requester
    except RequesterAuthError as e:
        outcome = (
            "missing"
            if not authorization
            else "mismatch"
            if e.status_code == 403
            else "invalid"
        )
        tag = "REQUESTER_AUTH_REJECTED" if enforce else "REQUESTER_AUTH"
        log = logger.warning if (enforce or outcome != "missing") else logger.info
        log(
            f"[{tag}] {endpoint} :: outcome={outcome} enforce={enforce} "
            f"status={e.status_code} reason={e.reason} agent={short_addr(agent)}"
        )
        if enforce:
            raise HTTPException(status_code=e.status_code, detail=e.reason)
        return None
