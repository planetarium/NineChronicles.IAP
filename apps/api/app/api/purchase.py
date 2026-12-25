import base64
import logging
from dataclasses import dataclass
import os
import urllib.parse
from datetime import datetime, timedelta, timezone
from math import floor
from typing import Annotated, Dict, List, NoReturn, Optional
from uuid import UUID, uuid4

import requests
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from shared._graphql import create_headless_token
from shared.consts import PROD_STAGES
from shared.enums import (
    PackageName,
    PlanetID,
    ProductType,
    PurchaseSignalStatus,
    ReceiptStatus,
    Store,
    TxStatus,
)
from shared.models.mileage import Mileage
from shared.models.product import Price, Product, fixed_pass_kind, is_season_pass_product
from shared.models.purchase_signal import PurchaseSignal
from shared.models.receipt import Receipt
from shared.models.user import AvatarLevel
from shared.schemas.message import SendProductMessage
from shared.schemas.receipt import (
    FreeReceiptSchema,
    PurchaseHistorySchema,
    ReceiptDetailSchema,
    ReceiptSchema,
    SimpleReceiptSchema,
)
from shared.utils.address import (
    format_addr,
    is_derived_avatar,
    is_valid_address,
    short_addr,
)
from shared.utils.apple import get_jwt
from shared.validator.apple import validate_apple
from shared.validator.common import get_order_data
from shared.validator.google import ack_google, validate_google
from shared.validator.onestore import (
    acknowledge_onestore,
    is_onestore_configured,
    validate_onestore,
    resolve_host,
)
from shared.validator.web import validate_web, validate_web_test
from shared.schemas.receipt import V8PurchaseSchema
from shared.utils.v8 import _parse_dt as _v8_dt, validate_v8_sale
from sqlalchemy import desc, func, or_, select, text
from sqlalchemy.orm import joinedload, with_loader_criteria
from starlette.responses import JSONResponse

from app.celery import send_to_worker
from app.config import config
from app.dependencies import session
from app.exceptions import InsufficientUserDataException, ReceiptNotFoundException
from app.fixed_pass import (
    FIXED_PASS_LIMIT_PER_SEASON,
    SeasonLookupError,
    count_granted_in_season,
    fetch_season_for_purchase,
    find_component_product,
)
from app.requester_auth import check_requester
from app.utils import (
    create_season_pass_jwt,
    get_mileage,
    get_purchase_count,
    lock_mileage,
    upsert_mileage,
)

router = APIRouter(
    prefix="/purchase",
    tags=["Purchase"],
)

logger = structlog.get_logger(__name__)


def raise_error(sess, receipt: Receipt, e: Exception):
    # V8 웹훅 지급 중이면 거절 상태를 커밋하기 전에 이벤트 선점이 아직 내 것인지 확인한다 — 유예가 지나 다른 처리기가
    #   넘겨받았으면 아무것도 쓰지 않고 V8DeliveryInProgress(웹훅 503). 그 영수증은 넘겨받은 처리기가 이어 간다.
    _check_v8_claim(sess, receipt, (getattr(sess, "info", None) or {}).get(V8_DELIVERY_SESSION_KEY))
    sess.add(receipt)
    sess.commit()
    logger.error(f"[{receipt.uuid}] :: {e}")
    raise e


def malformed_address_fields(receipt: Receipt) -> List[str]:
    """agent/avatar 중 `0x`+16진 40자가 아닌 필드 이름."""
    return [
        name
        for name, value in (
            ("agent_addr", receipt.agent_addr),
            ("avatar_addr", receipt.avatar_addr),
        )
        if not is_valid_address(value)
    ]


def reject_malformed_address(sess, receipt: Receipt) -> None:
    """agent/avatar 주소가 `0x`+16진 40자가 아니면 영수증을 INVALID 로 닫고 거절한다.

    지급 처리 **전에** 부른다. 2026-12-07 가짜 주소·주입 문자열(`0x2222…") { level }`,
    `0xx'y`)로 구매 API 를 두드린 일이 있었다. 형식이 틀린 주소로는 지급 tx 가 성공할 수 없어서,
    통과시키면 실패 tx 만 쌓인다. 유료 결제(/request)에서는 실제 결제가 걸려 있을 수 있어 영수증을
    감사 흔적으로 남긴다(값은 그대로). 무료·마일리지(/free·/mileage)는 영수증을 만들지 않는
    `reject_fake_request` 쪽을 쓴다.
    """
    bad = malformed_address_fields(receipt)
    if bad:
        receipt.status = ReceiptStatus.INVALID
        receipt.msg = f"Invalid address format: {', '.join(bad)}"
        # 로그는 raise_error 가 남기는 한 줄(영수증 uuid + msg)로 충분하다 — 값은 영수증에 있다.
        raise_error(sess, receipt, ValueError(receipt.msg))


def banned_address_fields(receipt: Receipt) -> List[str]:
    """운영 차단 목록(`API_BANNED_ADDRESSES`)에 든 agent/avatar 필드 이름.

    2026-12-07 마일리지 탈취 뒤에도 같은 agent 가 구매 API 를 계속 두드렸다(12/8).
    무료(/free)·마일리지(/mileage)에서만 본다 — 유료 결제(/request)는 스토어 영수증으로 실제 결제가
    확인된 것만 지급하므로 막지 않는다(운영 결정 2026-12-09).
    """
    banned = config.banned_address_set
    if not banned:
        return []
    return [
        name
        for name, value in (
            ("agent_addr", receipt.agent_addr),
            ("avatar_addr", receipt.avatar_addr),
        )
        if value and value.lower() in banned
    ]


# 테스트 스토어. 운영에서는 결제가 아니다 — WEB_TEST 는 Stripe **테스트 키**로 검증하므로
#   테스트 모드 결제(실돈 없음)만으로 VALID 가 될 수 있다(2026-12-07 점검).
TEST_STORES = (Store.TEST, Store.APPLE_TEST, Store.GOOGLE_TEST, Store.WEB_TEST)


def is_test_store_on_prod(store) -> bool:
    return config.stage in PROD_STAGES and store in TEST_STORES


def reject_test_store_on_prod(sess, receipt: Receipt) -> None:
    """운영(PROD_STAGES)에서 `*_TEST` 스토어 영수증을 스토어 검증 **전에** INVALID 로 닫는다."""
    if not is_test_store_on_prod(receipt.store):
        return
    receipt.status = ReceiptStatus.INVALID
    receipt.msg = f"{receipt.store.name} store is not allowed on {config.stage}"
    raise_error(sess, receipt, ValueError(receipt.msg))


# ---------------------------------------------------------------- 가짜 요청 거절 (/free·/mileage)
#
# 무인증 `/free`·`/mileage` 로 형식만 맞는 가짜 주소·운영망 TEST 스토어 요청이 들어온다(2026-12).
# 이런 요청은 결제도, 유저도 없다 — 영수증 행을 만들면 거절될 때마다 DB 에 행이 쌓이고(그 자체가
# 공격 수단이 된다), 정상 유저의 거절(레벨·한도 등)과 섞여 보안 리포트에서 가려내기 어렵다.
# 그래서 "요청 자체가 가짜인" 거절(주소 형식·차단 목록·TEST 스토어·남의 아바타·agent 에서 유도되지
# 않았고 체인에도 없는 아바타)은 영수증을 만들지 않고 한 줄 로그로만 남긴다. 줄마다 `fake_request`
# 표지가 있어 로그로 셀 수 있다. 정상 유저가 겪을 수 있는 거절(TIME_LIMIT·PURCHASE_LIMIT·
# REQUIRED_LEVEL·NOT_ENOUGH_MILEAGE, 상품 없음, 유도는 맞는데 아직 안 보이는 아바타, 노드 조회 실패)은
# 지금처럼 영수증을 남긴다.

FAKE_REQUEST_MARK = "fake_request"
FREE_ENDPOINT = "/purchase/free"
MILEAGE_ENDPOINT = "/purchase/mileage"
TAG_MALFORMED_ADDRESS = "MALFORMED_ADDRESS"
TAG_AVATAR_NOT_DERIVED = "AVATAR_NOT_DERIVED"
TAG_BANNED_ADDRESS = "BANNED_ADDRESS"
TAG_TEST_STORE = "TEST_STORE_REJECTED"
# 소유 확인 실패 중 노드 조회 자체가 실패한 경우의 사유 머리말(verify_avatar_owner_of 참고).
#   이건 우리 쪽 장애일 수 있어 가짜 요청으로 치지 않는다 — 영수증을 남긴다.
AVATAR_LOOKUP_FAILED = "Avatar lookup failed"
AVATAR_NOT_OWNED = "Avatar is not owned by agent"
AVATAR_NOT_FOUND = "Avatar not found on chain"
_LOG_VALUE_MAX = 128


def _log_value(value, keep_right: bool = False) -> str:
    """로그 한 줄에 넣을 값. 주입 문자열이 줄을 나누거나 길어지지 않게 다듬는다.

    `keep_right` 면 오른쪽 끝을 남긴다 — IP 사슬은 오른쪽이 믿을 수 있는 값이다.
    """
    if value is None:
        return "-"
    s = str(value)
    s = s[-_LOG_VALUE_MAX:] if keep_right else s[:_LOG_VALUE_MAX]
    return s.encode("unicode_escape").decode("ascii").replace(" ", "\\x20") or "-"


# X-Forwarded-For 는 오른쪽 끝이 인그레스가 붙인(믿을 수 있는) 값이고 왼쪽은 클라이언트가 넣을 수 있다.
#   왼쪽을 길게 채워 실제 주소를 밀어내지 못하게 오른쪽 몇 개만, 한 칸씩 잘라 남긴다.
_XFF_KEEP_HOPS = 3
_IP_HOP_MAX = 45  # IPv6 최대 표기 길이


def request_client_ip(request: Optional[Request]) -> Optional[str]:
    """요청 IP. `X-Forwarded-For` 오른쪽 끝 몇 개(쉼표 연결) → `X-Real-IP` → 소켓 상대 주소 순."""
    if request is None:
        return None
    xff = request.headers.get("x-forwarded-for")
    if xff:
        hops = [h.strip()[:_IP_HOP_MAX] for h in xff.split(",") if h.strip()]
        if hops:
            return ",".join(hops[-_XFF_KEEP_HOPS:])
    real = request.headers.get("x-real-ip")
    if real and real.strip():
        return real.strip()[:_IP_HOP_MAX]
    return request.client.host if request.client else None


def reject_fake_request(
    tag: str, endpoint: str, receipt: Receipt, reason: str, client_ip: Optional[str]
) -> NoReturn:
    """영수증을 저장하지 않고 한 줄 로그를 남긴 뒤 거절한다. `receipt` 는 세션에 넣지 않은 상태여야 한다."""
    store = receipt.store.name if isinstance(receipt.store, Store) else receipt.store
    planet = (
        receipt.planet_id.decode("utf-8", "replace")
        if isinstance(receipt.planet_id, bytes)
        else receipt.planet_id
    )
    logger.warning(
        f"[{tag}] {FAKE_REQUEST_MARK} endpoint={endpoint} reason={_log_value(reason)} "
        f"agent={_log_value(receipt.agent_addr)} avatar={_log_value(receipt.avatar_addr)} "
        f"store={_log_value(store)} planet={_log_value(planet)} "
        f"ip={_log_value(client_ip, keep_right=True)}"
    )
    raise ValueError(reason)


def screen_fake_request(
    endpoint: str, receipt: Receipt, client_ip: Optional[str]
) -> None:
    """주소 형식·차단 목록·운영망 TEST 스토어·아바타 주소 유도 관계(강제 설정 시).
    DB·노드를 건드리지 않는 검사라 상품 조회보다도 먼저 한다."""
    bad = malformed_address_fields(receipt)
    if bad:
        reject_fake_request(
            TAG_MALFORMED_ADDRESS,
            endpoint,
            receipt,
            f"Invalid address format: {', '.join(bad)}",
            client_ip,
        )
    hit = banned_address_fields(receipt)
    if hit:
        reject_fake_request(
            TAG_BANNED_ADDRESS,
            endpoint,
            receipt,
            f"Banned address: {', '.join(hit)}",
            client_ip,
        )
    if is_test_store_on_prod(receipt.store):
        name = receipt.store.name if isinstance(receipt.store, Store) else receipt.store
        reject_fake_request(
            TAG_TEST_STORE,
            endpoint,
            receipt,
            f"{name} store is not allowed on {config.stage}",
            client_ip,
        )
    # 유도 안 맞는 정상 아바타는 사실상 없다(운영 결정 2026-12-10) — 노드 조회 전에 끊는다.
    #   설정을 끄면 `check_avatar_owner_before_receipt` 가 노드 답과 함께 판정한다(옛 아바타 허용).
    if config.avatar_derivation_enforce and not is_derived_avatar(
        receipt.agent_addr, receipt.avatar_addr
    ):
        reject_fake_request(
            TAG_AVATAR_NOT_DERIVED,
            endpoint,
            receipt,
            "Avatar address is not derived from agent address",
            client_ip,
        )


def check_avatar_owner_before_receipt(
    sess, tag: str, endpoint: str, receipt: Receipt, client_ip: Optional[str]
) -> None:
    """지급 대상 아바타가 체인에 있고 이 agent 소유인지 영수증 저장 **전에** 확인한다.

    아바타 주소는 보통 agent 주소에서 유도된다(`is_derived_avatar`, lib9c `create_avatar2` 부터).
    메인넷 초기 `create_avatar`(CreateAvatar0)는 클라이언트가 만든 무작위 주소를 받았으므로 유도
    관계가 없는 정상 아바타도 있을 수 있었다. 기본(`avatar_derivation_enforce=True`)은 유도 불일치를
    `screen_fake_request` 가 노드 전에 이미 끊으므로 여기 오는 건 유도가 맞는 쌍뿐이다. 설정을 끄면
    유도 관계만으로 거절하지 않고 아래처럼 노드 답과 함께 판정한다.

    - 본인 소유 → 통과. 유도 관계가 없으면 옛 아바타로 보고 `[LEGACY_AVATAR]` 한 줄을 남긴다.
    - 남의 아바타 → 가짜 요청: 영수증 없이 `[{tag}] fake_request …`.
    - 아바타 없음 + 유도 관계 없음 → 가짜 요청: 영수증 없이 `[AVATAR_NOT_DERIVED] fake_request …`.
    - 아바타 없음 + 유도 관계 맞음 → INVALID 영수증. 헤드리스는 "없음"과 리졸버 오류·뒤처진 노드(막
      만든 아바타가 아직 안 보임)를 같은 `avatar: null` 로 준다 — 정상 유저일 수 있다.
    - 노드 조회 실패 → 지금처럼 거절하되(확인 못 한 채 지급·차감하지 않는다) INVALID 영수증을 남긴다.

    노드를 부르는 동안 DB 연결을 쥐지 않도록 먼저 `sess.rollback()` 으로 읽기 트랜잭션을 끝내 연결을
    풀에 돌려준다(이 시점까지 세션은 상품 SELECT 만 했다). 그 뒤 상품 속성을 읽으면 다시 조회한다.
    """
    sess.rollback()
    owner_error = verify_avatar_owner(receipt)
    derived = is_derived_avatar(receipt.agent_addr, receipt.avatar_addr)
    if not owner_error:
        if not derived:
            logger.info(
                f"[LEGACY_AVATAR] endpoint={endpoint} "
                f"agent={receipt.agent_addr} avatar={receipt.avatar_addr}"
            )
        return
    if owner_error == AVATAR_NOT_OWNED:
        reject_fake_request(tag, endpoint, receipt, owner_error, client_ip)
    if owner_error == AVATAR_NOT_FOUND and not derived:
        reject_fake_request(
            TAG_AVATAR_NOT_DERIVED,
            endpoint,
            receipt,
            f"{owner_error} (address is not derived from agent)",
            client_ip,
        )
    receipt.status = ReceiptStatus.INVALID
    receipt.msg = owner_error
    sess.add(receipt)
    sess.commit()
    sess.refresh(receipt)  # 로그에 uuid 를 남기려고 먼저 저장한다
    logger.warning(
        f"[{tag}] {receipt.uuid} :: {owner_error} :: "
        f"agent={receipt.agent_addr} avatar={receipt.avatar_addr}"
    )
    raise ValueError(owner_error)


# 헤드리스 GraphQL 질의. 주소는 문자열에 끼우지 않고 variables 로 넘긴다 — 예전엔 f-string 으로
#   조립해서 avatar 에 `") { … }` 를 넣으면 질의 모양을 바꿀 수 있었다.
AVATAR_LEVEL_QUERY = (
    "query($avatarAddress: Address!) "
    "{ stateQuery { avatar(avatarAddress: $avatarAddress) { level } } }"
)
AVATAR_OWNER_QUERY = (
    "query($avatarAddress: Address!) "
    "{ stateQuery { avatar(avatarAddress: $avatarAddress) { agentAddress } } }"
)


def verify_avatar_owner(receipt: Receipt) -> Optional[str]:
    """`verify_avatar_owner_of` 를 영수증의 플래닛·agent·avatar 로 부른다."""
    return verify_avatar_owner_of(
        receipt.planet_id, receipt.agent_addr, receipt.avatar_addr
    )


def verify_avatar_owner_of(planet_id, agent_addr: str, avatar_addr: str) -> Optional[str]:
    """아바타가 체인에 있고 `agent_addr` 소유인지 헤드리스에 묻는다.

    None 이면 확인됨. 아니면 거절 사유를 돌려준다 — **노드 조회가 실패해도 거절 사유다**
    (확인 못 한 채 되돌릴 수 없는 차감을 하지 않는다). 없는 아바타면 헤드리스는
    `data.stateQuery.avatar = null` 과 errors 를 준다(2026-12-07 odin 실측).
    """
    resp = None
    try:
        gql_url = config.converted_gql_url_map[planet_id]
        # `GQL(...)` 생성자는 스키마 introspection(timeout 없음)을 한다 — 토큰만 직접 만든다.
        token = create_headless_token(config.headless_jwt_secret)
        resp = requests.post(
            gql_url,
            json={
                "query": AVATAR_OWNER_QUERY,
                "variables": {"avatarAddress": avatar_addr},
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )
    except Exception as e:  # noqa: BLE001 — 어떤 실패든 "확인 못 함"이다
        return f"{AVATAR_LOOKUP_FAILED} :: {type(e).__name__}"
    if resp.status_code != 200:
        return f"{AVATAR_LOOKUP_FAILED} :: status={resp.status_code}"
    try:
        avatar = resp.json()["data"]["stateQuery"]["avatar"]
    except (ValueError, KeyError, TypeError):
        return f"{AVATAR_LOOKUP_FAILED} :: malformed response"
    if avatar is None:
        return AVATAR_NOT_FOUND
    owner = avatar.get("agentAddress") if isinstance(avatar, dict) else None
    if not owner or owner.lower() != agent_addr.lower():
        return AVATAR_NOT_OWNED
    return None


# 시즌패스 `/api/user/upgrade` 가 InvalidUpgradeRequestError 로 거절할 때의 문구. 이 예외는
#   시즌패스 쪽 핸들러가 500 으로 내보내서(season-pass apps/api/main.py) 상태 코드만으로는
#   "지급 전 거절" 과 "지급 커밋 뒤 실패"(Claim 커밋 후 send_to_worker 예외 등)를 못 가른다.
#   그래서 문구로 가른다 — 시즌패스 쪽 문구가 바뀌면 이 목록도 같이 바꿔야 한다
#   (안 바꾸면 "불확실" 로 떨어져 오늘과 같은 동작이 될 뿐, 잘못 환불하지는 않는다).
SEASON_PASS_REJECTED_BEFORE_GRANT = (
    "Duplicated purchase",
    "doesn't request premium",
    "Neither premium nor premium_plus requested",
)

# 지급 결과를 서버가 확정한 뒤에야 결제를 확정(ack)하는 스토어. 둘 다 미확정 결제를
#   스토어가 자동환불한다(Google 3일, 원스토어 3일). Apple/WEB 은 서버 ack 가 없고
#   Apple 은 자동환불도 없어서 여기 넣지 않는다.
DEFERRED_ACK_STORES = (Store.GOOGLE, Store.GOOGLE_TEST, Store.ONESTORE)


def season_pass_rejected_before_grant(status_code: int, text: str) -> bool:
    """시즌패스 upgrade 의 non-200 응답이 **지급이 없었음이 확실한** 거절인가.

    - 4xx: 인증·스키마 검증(422)·시즌 없음(404) — 전부 Claim/USP 쓰기 앞에서 난다.
    - 500 + InvalidUpgradeRequestError 문구: 중복 구매 등, 역시 쓰기 앞.
    - 그 밖의 5xx·204(ReadTimeout) 등은 지급됐을 수도 있다 → False.
    """
    if 400 <= status_code < 500:
        return True
    if status_code == 500:
        return any(x in (text or "") for x in SEASON_PASS_REJECTED_BEFORE_GRANT)
    return False


PURCHASE_SUCCESS_STAGE = "PurchaseSuccess"


def save_purchase_signal(
    sess,
    planet_id: str,
    agent_address: str,
    avatar_address: str,
    product_id: str,
    purchase_token: str,
):
    """결제 성공 신호를 기록해 둔다.

    이 신호가 온 뒤 `/request`가 오지 않으면 영수증이 아예 생기지 않고, 스토어는
    미확인 결제를 자동 환불한다. 배치(`iap.reconcile_purchase_signal`)가 사후에
    그 구간을 메우려면 신호가 남아 있어야 한다.

    이미 같은 토큰의 신호가 있으면 아무것도 하지 않는다. 미소비 결제는 앱을 켤
    때마다 다시 보고되는데, 그때의 agent/avatar는 최초 구매자와 다를 수 있다.
    지급 대상은 최초 신호로 고정한다.
    """
    # 이 신호의 주소가 배치에서 그대로 지급 대상이 된다. 형식이 틀린 주소는 기록하지 않는다
    #   (빈 값은 아래 저장처럼 None 으로 기록한다 — 배치가 알림만 띄운다). 순수 검사라
    #   DB 조회보다 먼저 한다. 검증한 값(`format_addr`)과 같은 값으로 저장한다.
    agent_address = format_addr(agent_address) if agent_address else ""
    avatar_address = format_addr(avatar_address) if avatar_address else ""
    bad = [
        x
        for x in (agent_address, avatar_address)
        if x and not is_valid_address(x)
    ]
    if bad:
        logger.warning(
            "[PURCHASE_LOG] 주소 형식이 틀린 결제 신호는 기록하지 않는다: "
            f"agent={short_addr(agent_address)} avatar={short_addr(avatar_address)}"
        )
        return

    if sess.scalar(
        select(PurchaseSignal.id).where(
            PurchaseSignal.purchase_token == purchase_token
        )
    ):
        return

    # **이 엔드포인트는 무인증 공개 GET 이다.** 그런데 이제 DB 에 쓰고, 그 행이 나중에
    #   지급 대상을 결정한다. 임의의 sku 로 무제한 INSERT 가 가능하면 배치의 처리 창
    #   (10분당 50건, FIFO)을 쓰레기가 채워 **진짜 유실 건이 72시간 자동환불 밖으로 밀린다**
    #   (그리고 Slack 알림이 10분마다 울린다).
    #   실재 상품인지만 확인해도 그 경로가 대부분 닫히고, 원스토어 신호가 GOOGLE 로 오판돼
    #   FAILED 로 쌓이는 노이즈도 같이 줄어든다. 지급 대상이 무인증 입력에서 온다는 사실
    #   자체는 남으므로(구글 경로가 원래 그 수준이다) 이건 완화지 해결이 아니다.
    known_sku = sess.scalar(
        select(Product.id)
        .where(
            or_(
                Product.google_sku == product_id,
                Product.apple_sku == product_id,
                Product.apple_sku_k == product_id,
            )
        )
        .limit(1)
    )
    if known_sku is None:
        logger.warning(
            f"[PURCHASE_LOG] 모르는 sku 의 결제 신호는 기록하지 않는다: {product_id!r}"
        )
        return

    sess.add(
        PurchaseSignal(
            purchase_token=purchase_token,
            sku=product_id,
            planet_id=planet_id,
            agent_addr=agent_address or None,
            avatar_addr=avatar_address or None,
            status=PurchaseSignalStatus.RECEIVED,
        )
    )
    sess.commit()


@router.get("/log")
def log_request_product(
    planet_id: str,
    agent_address: str,
    avatar_address: str,
    product_id: str,
    order_id: Optional[str] = "",
    data: Optional[str] = "",
    authorization: Annotated[Optional[str], Header()] = None,
    sess=Depends(session),
):
    """
    # Purchase log
    ---

    Logs purchase request data
    """
    logger.info(
        f"[PURCHASE_LOG] {planet_id} :: {agent_address} :: {avatar_address} :: {product_id} :: {order_id}"
    )
    if data:
        logger.info(data)

    # 기록 실패가 클라이언트의 구매 흐름을 막아서는 안 된다: 로깅 엔드포인트다.
    if data == PURCHASE_SUCCESS_STAGE and order_id and product_id:
        # 이 신호의 agent/avatar 가 배치에서 지급 대상이 된다. 설정을 켜면 요청자 증명이 있을 때만
        #   기록한다 — 응답은 그대로 200(로깅 엔드포인트라 구매 흐름을 막지 않는다).
        try:
            check_requester(
                authorization,
                agent_address,
                enforce=config.require_requester_auth_for_purchase_signal,
                endpoint="GET /purchase/log",
            )
        except HTTPException:
            logger.warning(
                "[PURCHASE_LOG] 요청자 증명이 없어 결제 신호를 기록하지 않는다: "
                f"order={order_id!r} sku={product_id!r} agent={short_addr(agent_address)}"
            )
            return JSONResponse(
                status_code=200,
                content=f"Order {order_id} for product {product_id} logged.",
            )
        try:
            save_purchase_signal(
                sess, planet_id, agent_address, avatar_address, product_id, order_id
            )
        except Exception as e:  # noqa: BLE001
            sess.rollback()
            logger.error(f"[PURCHASE_LOG] Failed to save purchase signal: {e}")

    return JSONResponse(
        status_code=200, content=f"Order {order_id} for product {product_id} logged."
    )


def fetch_avatar_level(receipt: Receipt) -> Optional[int]:
    """헤드리스에서 아바타 레벨을 읽는다. 노드 오류·아바타 없음·이상한 응답이면 None."""
    gql_url = config.converted_gql_url_map[receipt.planet_id]
    resp = None
    try:
        resp = requests.post(
            gql_url,
            json={
                "query": AVATAR_LEVEL_QUERY,
                "variables": {"avatarAddress": receipt.avatar_addr},
            },
            headers={
                "Authorization": "Bearer "
                + create_headless_token(config.headless_jwt_secret)
            },
            timeout=1,
        )
        level = resp.json()["data"]["stateQuery"]["avatar"]["level"]
    except Exception as e:
        logger.error(f"{resp.status_code} :: {resp.text}" if resp is not None else e)
        return None
    if isinstance(level, bool) or not isinstance(level, int):
        logger.error(f"Unexpected avatar level for {receipt.avatar_addr}: {level!r}")
        return None
    return level


def check_required_level(sess, receipt: Receipt, product: Product) -> Receipt:
    if product.required_level:
        cached_data = sess.scalar(
            select(AvatarLevel).where(
                AvatarLevel.avatar_addr == receipt.avatar_addr,
                AvatarLevel.planet_id == receipt.planet_id,
            )
        )
        level = cached_data.level if cached_data else -1

        # Fetch and update current level
        if level < product.required_level:
            fetched = fetch_avatar_level(receipt)
            # 조회에 실패하면(노드 오류·아바타 없음) 캐시를 만들거나 고치지 않는다 — 예전엔
            #   level=-1 행이 새로 생겨 REQUIRED_LEVEL 영수증과 함께 커밋됐다.
            if fetched is not None:
                level = fetched
                if cached_data is None:
                    cached_data = AvatarLevel(
                        agent_addr=receipt.agent_addr,
                        avatar_addr=receipt.avatar_addr,
                        planet_id=receipt.planet_id,
                        level=fetched,
                    )
                else:
                    cached_data.level = fetched
                # NOTE: Do not commit here to prevent unintended data save during process
                sess.add(cached_data)

        # Final check
        if level < product.required_level:
            receipt.status = ReceiptStatus.REQUIRED_LEVEL
            msg = f"Avatar level {level} does not met required level {product.required_level}"
            receipt.msg = msg
            raise_error(sess, receipt, ValueError(msg))

    return receipt


def check_purchase_limit(
    sess,
    receipt: Receipt,
    product: Product,
    limit_type: str,
    limit: int,
    use_avatar: bool = False,
) -> Receipt:
    purchase_count = get_purchase_count(
        sess,
        product.id,
        planet_id=PlanetID(receipt.planet_id),
        agent_addr=receipt.agent_addr if not use_avatar else None,
        avatar_addr=receipt.avatar_addr if use_avatar else None,
        daily_limit=limit_type == "daily",
        weekly_limit=limit_type == "weekly",
    )
    if purchase_count > limit:
        receipt.status = ReceiptStatus.PURCHASE_LIMIT_EXCEED
        raise_error(
            sess,
            receipt,
            ValueError(f"{limit_type.capitalize()} purchase limit exceeded."),
        )

    return receipt


def check_enough_mileage(
    sess, receipt: Receipt, product: Product, mileage: Mileage
) -> None:
    if mileage.mileage < product.mileage_price:
        receipt.status = ReceiptStatus.NOT_ENOUGH_MILEAGE
        msg = f"{mileage.mileage} is not enough to buy product {product.id}: {product.mileage_price} required"
        receipt.msg = msg
        raise_error(sess, receipt, ValueError(msg))


@router.get("/invalid-receipt-count", response_model=int)
def check_invalid_receipt(
    sess=Depends(session),
):
    """Notify all invalid receipt"""
    invalid_list_count = (
        sess.query(func.count(Receipt.id))
        .join(Product)
        .filter(
            Receipt.status == ReceiptStatus.VALID,
            or_(
                Receipt.tx_status.in_(
                    [TxStatus.INVALID, TxStatus.STAGED, TxStatus.FAILURE]
                ),
                Receipt.tx_status.is_(None),
            ),
            Product.google_sku.notlike("%pass%"),
            Receipt.created_at
            <= (datetime.now(tz=timezone.utc) - timedelta(minutes=5)),
            Receipt.created_at >= datetime(2025, 1, 1),
        )
        .scalar()
    )

    return invalid_list_count


@router.post("/retry", response_model=ReceiptDetailSchema)
def retry_product(
    receipt_data: SimpleReceiptSchema,
    x_iap_packagename: Annotated[
        PackageName | None, Header()
    ] = PackageName.NINE_CHRONICLES_M,
    sess=Depends(session),
):
    """
    # Purchase retry
    ---

    ** Retry from client's pending IAP purchase data.**
    """
    if receipt_data.store in V8_STORES:
        raise ValueError("V8 (VX) payments are retried only by the V8 webhook")
    order_id, product_id, purchased_at = get_order_data(receipt_data)
    prev_receipt = sess.scalar(
        select(Receipt).where(
            Receipt.store == receipt_data.store, Receipt.order_id == order_id
        )
    )

    # Cannot handle missing receipt
    if not prev_receipt:
        raise ReceiptNotFoundException("", order_id)

    # Already handled
    if prev_receipt.tx_status is not None:
        logger.info(
            f"[Retry] {order_id} has already been handled :: {prev_receipt.uuid}"
        )
        return prev_receipt

    # Insufficient user data
    empty_data = []
    if not prev_receipt.planet_id:
        empty_data.append("planet_id")
    if not prev_receipt.agent_addr:
        empty_data.append("agent_addr")
    if not prev_receipt.avatar_addr:
        empty_data.append("avatar_addr")

    if empty_data:
        raise InsufficientUserDataException(prev_receipt.uuid, order_id, empty_data)

    # Only a receipt that was actually delivered may be re-confirmed. Handing a
    # failed/incomplete one back with 200 makes the client confirm (= consume) the
    # store purchase, which also acknowledges it and thereby cancels the store's
    # automatic refund: the buyer would end up paying for nothing, irreversibly.
    # `msg` is only ever written by failure paths for receipts without a tx.
    if prev_receipt.status != ReceiptStatus.VALID or prev_receipt.msg:
        raise ValueError(
            f"Receipt {order_id} is not deliverable: "
            f"status={prev_receipt.status.name} :: {prev_receipt.uuid} :: {prev_receipt.msg}"
        )

    # Can do retry
    logger.info(
        f"[Retry] {order_id} :: {prev_receipt.uuid} :: status={prev_receipt.status.name}"
    )
    receipt_schema = ReceiptSchema(
        data=receipt_data.data,
        store=receipt_data.store,
        agentAddress=prev_receipt.agent_addr,
        avatarAddress=prev_receipt.avatar_addr,
        # `planet_id` is raw bytes from the DB; ReceiptSchema only converts `str`,
        # and `request_product` reads `planetId.value` further down.
        planetId=PlanetID(prev_receipt.planet_id),
    )
    # NOTE: `request_product` is a route handler: calling it directly leaves its
    #  `sess=Depends(session)` default unresolved, so the session must be passed
    #  explicitly. Without this the retry path raises
    #  `AttributeError: 'Depends' object has no attribute 'scalar'` (500).
    return request_product(
        receipt_schema, x_iap_packagename=x_iap_packagename, sess=sess
    )


V8_STORES = (Store.V8, Store.V8_TEST)


@dataclass
class V8Delivery:
    """V8(VX) 결제를 지급 경로로 넘길 때만 쓰는 내부 값 — app/api/v8.py 웹훅이 만든다(공개 경로로는 못 만든다).

    판매 목록은 웹훅이 잠금·트랜잭션 밖에서 한 번 읽은 것을 그대로 쓴다(여기서 다시 V8 에 묻지 않는다).
    금액은 주문 시점 가격(`v8_order.price_vx`) — 주문 뒤 가격표가 바뀌어도 결제한 금액으로 대조한다.
    """

    verse_id: str
    sale_id: str
    v8_account: str
    expected_amount_vx: int
    sales: list
    #: 이 지급을 처리하는 이벤트와 그 처리기의 선점 표(app/api/v8.py `_claim_delivery`). 둘 다 있으면 지급 부작용 직전
    #:   (`_mark_v8_publish`)에 선점이 아직 내 것인지 행 잠금으로 다시 확인한다 — 유예가 지나 다른 처리기가 가져갔으면 멈춘다.
    event_id: Optional[str] = None
    claim_token: Optional[str] = None


class V8DeliveryInProgress(Exception):
    """V8 영수증의 지급 메시지 발행을 최근에 시도했다(다른 시도가 진행 중일 수 있다) — 일시 오류로 다룬다(웹훅 503)."""


class V8NeedsReview(Exception):
    """V8 영수증의 지급 메시지 발행을 시도한 뒤 확정 없이 멈췄다 — 웹훅은 다시 발행하지도 환불하지도 않고 주문을 NEEDS_REVIEW 로 둔다.
    빠져나가는 길: 운영 재처리(`POST /api/admin/v8/reprocess`)가 영수증 tx_status 가 생기면 DELIVERED 로 닫고(VALID·마일리지 마무리),
    없으면 유예 뒤 같은 uuid 로 재발행한다(워커 행 잠금이 tx 를 하나로). 환불은 하지 않는다. 시즌패스 상품은 사람 확인."""


#: 발행 표시 뒤 이 시간 안이면 "진행 중"(503 → V8 재시도), 넘으면 운영 확인. g2-sync timeoutMs(10초)·재시도 간격(30초~)보다 길게.
V8_PUBLISH_GRACE_SECONDS = 120
V8_PUBLISH_MARK = "v8PublishAttemptAt"
#: 발행 호출 자체가 예외로 끝났다(브로커 확인 실패 — 실제로는 들어갔을 수도 있다). 이 표시가 있으면 재시도가 다시 발행한다
#:   (같은 uuid 두 번째 메시지는 워커가 영수증 행 잠금으로 멈춘다). 표시(V8_PUBLISH_MARK)는 그대로 남아 환불은 막힌다.
V8_PUBLISH_RAISED = "v8PublishRaised"


def v8_publish_attempted(receipt: Optional[Receipt]) -> bool:
    """이 V8 영수증으로 지급 부작용(지급 메시지 발행·시즌패스 지급)을 한 번이라도 시도했나 — 그렇다면 환불하지 않는다(운영 확인)."""
    return bool(receipt is not None and (receipt.data or {}).get(V8_PUBLISH_MARK))


#: 웹훅 처리기의 이벤트 선점 표시(`v8_event.result`). 처리기는 `_request_product` 에 들어가기 전에 이 값을 조건부 UPDATE 로
#:   써서 같은 이벤트를 한 처리기만 지급하게 한다(app/api/v8.py `_claim_delivery`).
V8_CLAIM_PREFIX = "delivering:"
#: 선점이 이보다 오래되면 처리기가 죽은 것으로 보고 다른 처리기가 가져간다. 영수증 저장부터 발행 표시까지는 몇 초다
#:   (레벨 조회 1초·DB 몇 번). 가져간 뒤에도 앞 처리기는 발행 직전 확인에서 멈추므로 짧아도 이중 지급은 없다.
V8_CLAIM_GRACE_SECONDS = 120
#: `_request_product` 가 V8 지급을 처리하는 동안 세션(`sess.info`)에 올려 두는 V8Delivery — `raise_error` 가 거절을 커밋하기
#:   전에 선점을 확인하는 데 쓴다. 웹훅(app/api/v8.py `process_event`)이 지급 호출 뒤 지운다.
V8_DELIVERY_SESSION_KEY = "v8_delivery"


def _check_v8_claim(sess, receipt: Receipt, v8: Optional["V8Delivery"]) -> None:
    """발행 직전 — 이 처리기의 이벤트 선점이 아직 유효한가. 이벤트 행을 잠그고 읽어 표시 커밋까지 쥔다(다른 처리기의
    가져가기·확인과 직렬화). 아니면 아무것도 남기지 않고 V8DeliveryInProgress(웹훅 503)."""
    if v8 is None or not v8.event_id or not v8.claim_token:
        return
    held = sess.execute(
        text("SELECT result FROM v8_event WHERE event_id = :e FOR UPDATE"), {"e": v8.event_id}
    ).scalar()
    if held != f"{V8_CLAIM_PREFIX}{v8.claim_token}":
        sess.rollback()
        logger.warning(
            f"[V8_CLAIM_LOST] receipt {receipt.uuid} event={v8.event_id} :: claim now {held!r}, not publishing"
        )
        raise V8DeliveryInProgress(f"event {v8.event_id} is being delivered by another handler")


def _mark_v8_publish(sess, receipt: Receipt, v8: Optional["V8Delivery"] = None) -> None:
    """지급 부작용(지급 메시지 발행·시즌패스 지급) 직전 표시를 커밋한다. 상태는 지급 전(VALIDATION_REQUEST)으로 남긴다 —
    이 뒤에 실패하면 재시도는 '발행됐는지 모름'으로 보고 다시 발행하지 않는다(같은 영수증 uuid 이중 발행 방지).
    `v8` 에 이벤트 선점이 있으면 같은 트랜잭션에서 그 선점이 아직 내 것인지 먼저 확인한다(`_check_v8_claim`)."""
    _check_v8_claim(sess, receipt, v8)
    keep = receipt.status
    receipt.status = ReceiptStatus.VALIDATION_REQUEST
    data = {**(receipt.data or {}), V8_PUBLISH_MARK: int(datetime.now(timezone.utc).timestamp())}
    data.pop(V8_PUBLISH_RAISED, None)  # 새 시도 — 결과는 다시 모른다
    receipt.data = data
    sess.add(receipt)
    sess.commit()
    receipt.status = keep


def _mark_v8_publish_raised(sess, receipt: Receipt) -> None:
    """발행 호출 자체가 예외로 끝났다 — 들어갔는지 모른다(확인 시간 초과 뒤 실제로 들어간 경우). 표시는 지우지 않고
    '발행 예외'를 더한다: 재시도는 다시 발행해도 되지만(워커가 같은 uuid 두 번째 메시지를 행 잠금으로 멈춘다,
    send_product_task), 지급됐을 수 있으니 환불은 하지 않는다(재검증이 거절하면 운영 확인)."""
    sess.rollback()  # 메모리의 상태 복원(위 keep)을 버리고 DB 값(VALIDATION_REQUEST+표시)으로
    receipt.data = {**(receipt.data or {}), V8_PUBLISH_RAISED: True}
    sess.add(receipt)
    sess.commit()


@router.post("/request", response_model=ReceiptDetailSchema)
def request_product(
    receipt_data: ReceiptSchema,
    x_iap_packagename: Annotated[
        PackageName | None, Header()
    ] = PackageName.NINE_CHRONICLES_M,
    sess=Depends(session),
):
    # V8(VX) 결제는 서명된 V8 알림(/api/v8/webhook)으로만 받는다. 공개 경로에 store=V8 을 열어 두면
    #   판매 1건으로 orderId·store 만 바꿔 여러 번 지급받거나 남의 판매를 가로챌 수 있다.
    if receipt_data.store in V8_STORES:
        raise ValueError("V8 (VX) payments are accepted only through /api/v8/webhook")
    return _request_product(receipt_data, x_iap_packagename=x_iap_packagename, sess=sess)


def _request_product(
    receipt_data: ReceiptSchema,
    x_iap_packagename: PackageName = PackageName.NINE_CHRONICLES_M,
    sess=None,
    v8: Optional[V8Delivery] = None,
):
    """
    # Purchase Request
    ---

    **Request receipt validation and unload product from IAP garage to buyer.**

    ### Request Body
    - `store` :: int : Store type in IntEnum Please see StoreType Enum.
    - `agentAddress` :: str : 9c agent address who bought product on store.
    - `avatarAddress` :: str : 9c avatar address to get items in bought product.
    - `data` :: str : JSON serialized string of details of receipt.

        For `TEST` type store, the `data` should have following fields:
            - `productId` :: int : IAP service managed product ID.
            - `orderId` :: str : Unique order ID of this purchase. Sending random UUID string is good.
            - `purchaseTime` :: int : Purchase timestamp in unix timestamp format. Note that not in millisecond, just second.

        For `APPLE`-ish type store, the `data` must have following fields:
            - `Payload` :: str : Encoded full receipt payload data.
            - `Store` :: str : Store name. Should be `AppleAppStore`.
            - `TransactionID` :: str : Apple IAP transaction ID formed like `2000000432373050`.
    """
    if not receipt_data.planetId:
        receipt_data.planetId = (
            PlanetID.ODIN if config.stage == "mainnet" else PlanetID.ODIN_INTERNAL
        )

    order_id, product_id, purchased_at = get_order_data(receipt_data)

    # Serialize concurrent requests for the same purchase.
    #
    # The duplicate check below is a read-then-write: SELECT, and INSERT if nothing was
    # found. There is no unique constraint on (store, order_id), so two requests that
    # arrive together both see "not found" and both insert — two receipts, two
    # deliveries, one payment. Measured on mainnet: 66 duplicate (store, order_id)
    # groups, 34 of which produced two on-chain transactions. 33 of those 34 pairs were
    # created less than a second apart, so this race is the cause, not any re-grant.
    #
    # The client can legitimately call this twice for one purchase: `ProcessPurchase`
    # is invoked again when the store re-delivers an unconfirmed transaction, and its
    # own PlayerPrefs guard is itself a read-then-write.
    #
    # The lock is held until this transaction commits — that is, past the INSERT below —
    # so the second request blocks and then sees the row. Advisory locks are per
    # database, so this holds across API pods.
    #
    # The durable fix is a unique index on (store, order_id), which also makes the
    # INSERT itself safe. It cannot be added yet: the 66 existing duplicates would make
    # the index creation fail, and deciding what to do with the already-delivered pairs
    # is a separate call.
    # `pg_advisory_xact_lock` is the blocking variant, and this database has
    # `lock_timeout = 0`. If a holder stalls, every later request for the same order
    # waits forever, each pinning a pool connection and a threadpool thread. Bound it:
    # the worst case becomes one failed request instead of a slow pile-up. 10s is well
    # above the observed hold time (the dedup SELECT is ~0.2s warm) while staying under
    # the client's own 10s HTTP timeout budget.
    sess.execute(text("SET LOCAL lock_timeout = '10s'"))
    sess.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"{receipt_data.store.value}:{order_id}"},
    )

    is_v8 = receipt_data.store in V8_STORES
    if is_v8:
        # 중복 확인보다 먼저 — 다른 라벨·다른 verse·형식이 다른 order_id 로 이미 있는 영수증에 닿지 못하게
        if v8 is None:
            raise ValueError("V8 (VX) payments are accepted only through /api/v8/webhook")
        if receipt_data.store != config.v8_store:
            raise ValueError(f"V8 store must be {config.v8_store.name} on this deployment")
        if not any(k.lower() == v8.verse_id.lower() for k in config.v8_verses):
            raise ValueError(f"V8 verse not allowed: {v8.verse_id}")
        if order_id != f"v8:{v8.verse_id}:{v8.sale_id}":
            raise ValueError("V8 order_id must be v8:<verseId>:<saleId>")
        sess.info[V8_DELIVERY_SESSION_KEY] = v8
    prev_receipt = sess.scalar(
        select(Receipt).where(
            # V8 은 라벨(V8/V8_TEST)을 합쳐 본다 — 같은 판매(order_id)는 한 영수증만(DB 유일 색인도 같은 범위)
            Receipt.store.in_(V8_STORES) if is_v8 else Receipt.store == receipt_data.store,
            Receipt.order_id == order_id,
        )
    )
    resume_receipt = None
    if prev_receipt and is_v8 and prev_receipt.tx_status is None and prev_receipt.status in (
        ReceiptStatus.INIT,
        ReceiptStatus.VALIDATION_REQUEST,
    ):
        marked = (prev_receipt.data or {}).get(V8_PUBLISH_MARK)
        if marked and (prev_receipt.data or {}).get(V8_PUBLISH_RAISED):
            # 발행 호출이 예외였던 영수증 — 다시 발행한다(워커 행 잠금이 같은 uuid tx 를 하나로). 환불은 막힌 채로(표시 유지).
            logger.warning(f"[V8_REPUBLISH] receipt {prev_receipt.uuid} publish raised before, resuming (no refund)")
            resume_receipt = prev_receipt
        elif marked:
            # 발행을 시도한 뒤 멈춘 영수증 — 발행됐는지 모른다. 다시 발행하지도(이중 지급) 환불하지도(지급+환불) 않는다.
            age = datetime.now(timezone.utc).timestamp() - float(marked)
            if age < V8_PUBLISH_GRACE_SECONDS:
                raise V8DeliveryInProgress(f"receipt {prev_receipt.uuid} publish attempted {int(age)}s ago")
            logger.error(f"[V8_NEEDS_REVIEW] receipt {prev_receipt.uuid} publish attempted {int(age)}s ago, unconfirmed")
            raise V8NeedsReview(f"receipt {prev_receipt.uuid} publish attempted but unconfirmed")
        else:
            # 발행 전에 멈춘 게 확실한 영수증(표시 없음) — 같은 영수증으로 검증·지급을 이어 간다.
            logger.warning(f"[V8_RESUME] resuming receipt {prev_receipt.uuid} status={prev_receipt.status.name}")
            resume_receipt = prev_receipt
    elif prev_receipt:
        logger.debug(f"prev. receipt exists: {prev_receipt.uuid}")
        # This early return exists for idempotency: the same order arriving twice must
        # not create a second receipt. But the client confirms (= consumes and, on
        # Google, acknowledges) the store purchase on any non-null response, and the
        # portal's Stripe webhook turns a 400 here into an automatic refund. So the
        # question this guard must answer is narrow: "is it *certain* nothing was
        # delivered?" Anything less certain has to come back with 200, because both
        # failure modes of guessing wrong are irreversible — a delivered purchase
        # refunded, or a paid purchase confirmed with nothing given.
        #
        # Delivery already dispatched -> return it. This gate must come first: `msg` is
        # not a failure signal once a tx exists. `track_tx` writes
        # `json.dumps(exceptionNames)` unconditionally and a successful tx yields
        # "[null, null, ...]" (truthy), so 98% of delivered receipts carry a `msg`.
        if prev_receipt.tx_status is not None:
            return prev_receipt

        # INVALID is the only status that proves nothing was delivered. Every
        # assignment of it in this function happens before the delivery side effects
        # (the season-pass POST and `send_to_worker`), so it cannot coexist with a
        # delivery. The one assignment after the season-pass POST is gated on
        # `season_pass_rejected_before_grant` — a response that proves the pass was
        # not granted.
        #
        # Deliberately NOT rejected:
        #   INIT / VALIDATION_REQUEST — these do not prove non-delivery. `status =
        #     VALID` is set in memory well before the only `sess.commit()` that
        #     persists it, and the delivery side effects run in between, so a crash
        #     after delivering leaves INIT in the DB. Season-pass products never get a
        #     `tx_status`, so the gate above cannot rescue those — and for WEB orders a
        #     400 would fire an unattended Stripe refund on a delivered pass.
        #   TIME_LIMIT / REQUIRED_LEVEL / PURCHASE_LIMIT_EXCEED / REFUNDED_* — these are
        #     set after validation, and on Google `ack_google` has already run by then
        #     (except for season-pass products, whose ack is deferred until the grant
        #     succeeds), so refusing returns nothing to the buyer. For those deferred
        #     season-pass receipts a 400 here *would* keep the store refund alive for
        #     old clients (470.0.11+ already skip confirming non-VALID); left as 200
        #     for now — widen only after checking the old-client share. REFUNDED_* also has to stay
        #     reachable as an operator release valve.
        if prev_receipt.status == ReceiptStatus.INVALID:
            raise ValueError(
                f"Receipt {order_id} is not deliverable: "
                f"status={prev_receipt.status.name} :: {prev_receipt.uuid}"
            )

        return prev_receipt

    if not receipt_data.agentAddress:
        raise ReceiptNotFoundException("", order_id)

    product = None
    # If prev. receipt exists, check current status and returns result
    # 원스토어는 Google Play SKU 를 그대로 등록해 쓴다(전용 SKU 컬럼 없음) → 같은 조회.
    if receipt_data.store in (Store.GOOGLE, Store.GOOGLE_TEST, Store.ONESTORE):
        product = sess.scalar(
            select(Product)
            .options(joinedload(Product.fav_list))
            .options(joinedload(Product.fungible_item_list))
            .where(Product.active.is_(True), Product.google_sku == product_id)
        )
    elif receipt_data.store in (Store.APPLE, Store.APPLE_TEST):
        # NOTE: We can get productId after validation in apple.
        #  So validate this later in apple.
        # product = sess.scalar(
        #     select(Product)
        #     .options(joinedload(Product.fav_list)).options(joinedload(Product.fungible_item_list))
        #     .where(Product.active.is_(True), Product.apple_sku == product_id)
        # )
        pass
    elif receipt_data.store in (Store.WEB, Store.WEB_TEST):
        # Validate package name for web payment - only NINE_CHRONICLES_WEB is allowed
        if x_iap_packagename != PackageName.NINE_CHRONICLES_WEB:
            raise_error(
                sess,
                receipt,
                ValueError(f"Invalid package name for web payment: {x_iap_packagename}. Only NINE_CHRONICLES_WEB is allowed."),
            )

        product = sess.scalar(
            select(Product)
            .options(joinedload(Product.fav_list))
            .options(joinedload(Product.fungible_item_list))
            .where(Product.active.is_(True), Product.id == product_id)
        )
    elif is_v8:
        # V8 VX 결제 — /api/v8/webhook 이 판매를 주문에 붙인 뒤 V8Delivery 와 함께 넘긴다(공개 경로는 위에서 거절).
        #   영수증을 만들기 전에 끝내야 하는 전제조건이라 raise_error 가 아니라 ValueError 다.
        if x_iap_packagename != PackageName.NINE_CHRONICLES_V8:
            raise ValueError(
                f"Invalid package name for V8 payment: {x_iap_packagename}. Only NINE_CHRONICLES_V8 is allowed."
            )
        product = sess.scalar(
            select(Product)
            .options(joinedload(Product.fav_list))
            .options(joinedload(Product.fungible_item_list))
            .where(Product.active.is_(True), Product.id == product_id)
        )
    elif receipt_data.store == Store.TEST:
        product = sess.scalar(
            select(Product)
            .options(joinedload(Product.fav_list))
            .options(joinedload(Product.fungible_item_list))
            .where(Product.active.is_(True), Product.id == product_id)
        )

    # 원스토어는 **영수증을 만들기 전에** 전제조건을 본다. 여기서 만들어 두고 아래 검증에서
    #   실패하면 그 영수증이 INVALID 로 굳는데, dedup 게이트는 INVALID 를 종단으로 취급한다
    #   (위 prev_receipt 주석). 그러면 시크릿을 나중에 넣어도 그 사이 들어온 구매는 영영
    #   지급되지 않는다. 아직 아무것도 저장하지 않은 지금 끝내면 클라이언트가 소비하지 않고
    #   다음 회수에서 그대로 재시도한다.
    if receipt_data.store == Store.ONESTORE:
        if not is_onestore_configured(
            config.onestore_host,
            config.onestore_client_id,
            config.onestore_client_secret,
        ):
            # 알람을 붙일 수 있게 구분되는 문구로 남긴다 — 이 실패는 invalid-receipt-count
            # 에 안 잡힌다(영수증을 안 만드니까).
            logger.error(
                "[ONESTORE_NOT_CONFIGURED] rejecting purchase before persisting :: "
                f"{order_id}"
            )
            raise ValueError("ONE Store credentials are not configured")
        if not (product_id and order_id and receipt_data.order.get("purchaseToken")):
            raise ValueError(
                "Invalid Receipt: productId, purchaseId and purchaseToken must be "
                "present in receipt data"
            )

    # Save incoming data first
    if resume_receipt is not None:
        receipt = resume_receipt
        receipt.msg = None
    else:
        receipt = Receipt(
            store=receipt_data.store,
            package_name=x_iap_packagename.value,
            data=receipt_data.data,
            agent_addr=receipt_data.agentAddress.lower(),
            avatar_addr=receipt_data.avatarAddress.lower(),
            order_id=order_id,
            purchased_at=purchased_at,
            product_id=product.id if product is not None else None,
            planet_id=receipt_data.planetId.value,
        )
    sess.add(receipt)
    sess.commit()
    sess.refresh(receipt)

    # 스토어 검증(= Google 일반 상품 ack) 전에 끊는다 — 확정 안 된 결제는 스토어가 자동환불한다.
    reject_malformed_address(sess, receipt)
    reject_test_store_on_prod(sess, receipt)
    # 유료 결제는 스토어 영수증으로 결제가 확인된 것만 지급하므로 막지 않는다 — 관찰용 경고만.
    if not is_derived_avatar(receipt.agent_addr, receipt.avatar_addr):
        logger.warning(
            f"[REQUEST_AVATAR_NOT_DERIVED] {receipt.uuid} :: "
            f"agent={receipt.agent_addr} avatar={receipt.avatar_addr} "
            f"store={getattr(receipt.store, 'name', receipt.store)}"
        )

    if receipt_data.store not in (Store.APPLE, Store.APPLE_TEST, Store.WEB, Store.WEB_TEST) and not product:
        receipt.status = ReceiptStatus.INVALID
        raise_error(
            sess,
            receipt,
            ValueError(
                f"{product_id} is not valid product ID for {receipt_data.store.name} store."
            ),
        )

    receipt.status = ReceiptStatus.VALIDATION_REQUEST
    deferred_google_ack = None  # (sku, token) — 시즌패스 Google 결제의 미뤄둔 ack
    purchase = None  # 스토어 검증 결과. 스토어마다 아래에서 채운다(TEST 는 없음).

    def confirm_store_purchase():
        """스토어에 결제를 확정한다(= 자동환불을 끈다). 지급이 나갔거나 나갔을 수 있을 때만 부른다.

        - Google: 시즌패스만 여기로 미뤄 온다. 일반 상품은 검증 직후에 이미 ack 했다.
        - 원스토어: 모든 상품이 여기서 확정한다(아래 commit 뒤 블록 주석).
        - Apple/WEB: 서버 확정이 없다.
        실패해도 로그만 남긴다 — 지급 상태는 이미 DB 에 있다.
        """
        if deferred_google_ack:
            ack_google(config.google_credential, x_iap_packagename, *deferred_google_ack)
        if receipt.store == Store.ONESTORE:
            acked, ack_msg = acknowledge_onestore(
                resolve_host(
                    config.onestore_host,
                    config.onestore_sandbox_host,
                    receipt_data.order["purchaseToken"],
                    config.stage in PROD_STAGES,
                ),
                config.onestore_client_id,
                config.onestore_client_secret,
                product_id,
                receipt_data.order["purchaseToken"],
                config.onestore_market_code,
            )
            if not acked:
                logger.error(
                    f"[ONESTORE_ACK_FAILED] {receipt.uuid} :: {order_id} :: {ack_msg} "
                    "— 3일 내 자동환불 대상으로 남는다(지급은 이미 나갔을 수 있음)"
                )

    # validate
    ## Google
    if receipt_data.store in (Store.GOOGLE, Store.GOOGLE_TEST):
        token = receipt_data.order.get("purchaseToken")
        if not (product_id and token):
            receipt.status = ReceiptStatus.INVALID
            raise_error(
                sess,
                receipt,
                ValueError(
                    "Invalid Receipt: Both productId and purchaseToken must be present en receipt data"
                ),
            )

        success, msg, purchase = validate_google(
            config.google_credential, receipt.package_name, order_id, product_id, token
        )
        # 응답 productId 와 요청 SKU 대조는 validate_google 이 한다(응답에 있을 때).
        if success:
            # 시즌패스는 지급(시즌패스 API) 결과를 본 뒤에 ack 한다 — 아래 시즌패스 분기와
            #   commit 뒤 블록. 여기서 ack 하면 지급이 막힌 결제(구매제한·중복 구매 등)의
            #   자동환불까지 지워져 유저는 돈만 내고 끝난다. product 가 None 이면 위에서
            #   이미 INVALID 로 빠졌다.
            if is_season_pass_product(product):
                deferred_google_ack = (product_id, token)
            else:
                ack_google(config.google_credential, x_iap_packagename, product_id, token)
    ## ONE Store
    elif receipt_data.store == Store.ONESTORE:
        # 전제조건(시크릿·필수 필드)은 영수증을 만들기 전에 이미 봤다.
        success, msg, purchase = validate_onestore(
            resolve_host(
                config.onestore_host,
                config.onestore_sandbox_host,
                receipt_data.order["purchaseToken"],
                config.stage in PROD_STAGES,
            ),
            config.onestore_client_id,
            config.onestore_client_secret,
            product_id,
            receipt_data.order["purchaseToken"],
            order_id,
            config.onestore_market_code,
        )
        if purchase is not None:
            # 조회 결과를 영수증에 남긴다. 실패한 건도 남겨야 CS 때 상태를 볼 수 있다.
            #   Apple/Web 처럼 평평하게 합치지 않고 키 하나에 넣는다 — 봉투(Store/
            #   TransactionID/Payload)와 필드명이 겹칠 여지를 아예 없앤다.
            data = receipt_data.data.copy()
            data["OneStoreVerification"] = purchase.json_data
            receipt.data = data

        if success:
            # 구매시각은 **원스토어가 준 값**으로 덮는다. 영수증 안의 purchaseTime 은
            #   서명 검증을 안 하는 이상 클라이언트가 고칠 수 있는 값인데, 일/주 구매
            #   제한이 purchased_at 으로 걸린다(utils.get_purchase_count) — 시각을 밀면
            #   제한을 넘길 수 있다. Apple/Web 도 검증 결과로 덮는다.
            #   아래 check_purchase_limit 이 이 값을 보려면 flush 가 먼저 일어나야 하는데,
            #   sessionmaker 가 기본 autoflush 라 쿼리 시점에 자동으로 나간다.
            receipt.purchased_at = datetime.fromtimestamp(
                purchase.purchaseTime // 1000, tz=timezone.utc
            )
    ## Apple
    elif receipt_data.store in (Store.APPLE, Store.APPLE_TEST):
        encoded_tx_id = urllib.parse.quote_plus(order_id)
        success, msg, purchase = validate_apple(
            get_jwt(
                base64.b64decode(config.apple_credential)
                .decode("utf-8")
                .replace("\\n", "\n"),
                receipt.package_name,
                config.apple_key_id,
                config.apple_issuer_id,
            ),
            config.apple_validation_url.format(transactionId=encoded_tx_id),
            order_id,
        )
        if success:
            data = receipt_data.data.copy()
            data.update(**purchase.json_data)
            receipt.data = data
            receipt.purchased_at = purchase.originalPurchaseDate
            # Get product from validation result and check product existence.
            stmt = (
                select(Product)
                .options(joinedload(Product.fav_list))
                .options(joinedload(Product.fungible_item_list))
                .where(Product.active.is_(True))
            )

            if x_iap_packagename == PackageName.NINE_CHRONICLES_M:
                stmt = stmt.where(Product.apple_sku == purchase.productId)
            elif x_iap_packagename == PackageName.NINE_CHRONICLES_K:
                stmt = stmt.where(Product.apple_sku_k == purchase.productId)
            else:
                raise_error(
                    sess,
                    receipt,
                    ValueError(f"{x_iap_packagename} is not valid package name."),
                )
            product = sess.scalar(stmt)

        if not product:
            receipt.status = ReceiptStatus.INVALID
            raise_error(
                sess,
                receipt,
                ValueError(
                    f"{purchase.productId} is not valid product ID for {receipt_data.store.name} store."
                ),
            )
        receipt.product_id = product.id
    ## Web (Stripe)
    elif receipt_data.store in (Store.WEB, Store.WEB_TEST):
        payment_intent_id = order_id

        # 상품이 없으면 에러
        if not product:
            receipt.status = ReceiptStatus.INVALID
            raise_error(
                sess,
                receipt,
                ValueError(f"Product not found: {product_id}"),
            )

        # Stripe 키 선택
        stripe_key = (
            config.stripe_test_secret_key
            if receipt_data.store == Store.WEB_TEST
            else config.stripe_secret_key
        )

        # 상품 가격 조회 — USD 행만(V8 VX 가격 행 Price(store=V8, currency=VX) 이 잡히면 VX 정수를 달러로 읽어
        #   Stripe 금액 대조가 깨진다). 예전엔 "스토어 무시하고 첫 번째 행"이었다.
        price = sess.scalar(
            select(Price)
            .where(Price.product_id == product.id, Price.currency == "USD", Price.store.notin_((Store.V8, Store.V8_TEST)))
            # 구글 가격 동기화가 매번 새 행을 넣고 옛 행을 끈다 → 켜진 최신 USD 행(/admin/prices/v8/sync 와 같은 기준)
            .order_by(Price.active.desc(), Price.id.desc())
            .limit(1)
        )
        if not price:
            receipt.status = ReceiptStatus.INVALID
            raise_error(
                sess,
                receipt,
                ValueError(f"Price not found for product {product.id}"),
            )

        # Decimal을 직접 센트 단위로 변환 (정밀도 문제 방지)
        expected_amount_cents = int(price.price * 100)

        # 가격이 0원 이하인 경우 차단
        if expected_amount_cents <= 0:
            receipt.status = ReceiptStatus.INVALID
            raise_error(
                sess,
                receipt,
                ValueError(f"Price must be greater than 0. Current price: {price.price}"),
            )

        # Stripe 검증
        success, msg, purchase = validate_web(
            stripe_secret_key=stripe_key,
            stripe_api_version=config.stripe_api_version,
            payment_intent_id=payment_intent_id,
            expected_product_id=int(product_id),  # int로 변환
            expected_amount_cents=expected_amount_cents,
            db_product=product
        )

        if success and config.stage in PROD_STAGES and not purchase.livemode:
            # 운영은 실결제만. 운영 키로 조회하면 원래 livemode 결제만 나오지만, 키 설정 사고에도
            #   테스트 모드 결제가 지급으로 새지 않게 한 번 더 막는다.
            success, msg = False, "payment is not livemode"
        if success:
            # 영수증 데이터 업데이트
            data = receipt_data.data.copy()
            data.update(**purchase.json_data)
            receipt.data = data
            receipt.purchased_at = purchase.purchaseDate
            receipt.product_id = product.id
        else:
            receipt.status = ReceiptStatus.INVALID
            raise_error(
                sess,
                receipt,
                ValueError(f"Stripe payment validation failed: {msg}"),
            )
    ## V8 (VX)
    elif is_v8:
        # validate_web 의 자리 — 결제 상대(V8)가 확인해 준 판매가 이 주문의 결제가 맞는가.
        #   판매 목록은 웹훅이 잠금 밖에서 읽어 넘긴 것(V8Delivery.sales), 금액은 주문 시점 가격.
        if not product:
            receipt.status = ReceiptStatus.INVALID
            raise_error(sess, receipt, ValueError(f"Product not found: {product_id}"))
        sale_id = v8.sale_id
        verse_id = v8.verse_id
        v8_account = v8.v8_account.lower()
        sales = v8.sales
        sale = next((x for x in sales if str(x.get("id")) == sale_id), None)
        success, msg = validate_v8_sale(
            sale,
            account=v8_account,
            sku=product.google_sku,
            expected_amount_vx=int(v8.expected_amount_vx),
            allowed_stages=config.v8_sale_stages,
            mainnet=config.stage in PROD_STAGES,
        )
        if success:
            purchase = V8PurchaseSchema(
                orderId=order_id,
                saleId=sale_id,
                productId=product.id,
                sku=product.google_sku,
                purchaseDate=_v8_dt(sale.get("createdAt")) or datetime.now(timezone.utc),
                amount=int(round(float(sale.get("unitPrice")))),
                status=str(sale.get("status")),
                stage=sale.get("stage"),
                verseId=verse_id,
                v8Account=v8_account,
            )
            prior = receipt.data or {}
            data = dict(receipt_data.data)
            data.update(**purchase.json_data)
            for k in (V8_PUBLISH_MARK, V8_PUBLISH_RAISED):  # 재개한 영수증의 발행 표시는 지우지 않는다(환불 금지 근거)
                if k in prior:
                    data[k] = prior[k]
            receipt.data = data
            receipt.purchased_at = purchase.purchaseDate
            receipt.product_id = product.id
    ## Test
    elif receipt_data.store == Store.TEST:
        if config.stage == "mainnet":
            success, msg = False, f"{receipt.store} is not allowed."
        else:
            success, msg = True, "This is test"
    ## INVALID
    else:
        receipt.status = ReceiptStatus.UNKNOWN
        success, msg = False, f"{receipt.store} is not validatable store."

    if not success:
        receipt.msg = msg
        receipt.status = ReceiptStatus.INVALID
        raise_error(sess, receipt, ValueError(f"Receipt validation failed: {msg}"))

    # Check product type - /request endpoint should only handle IAP products
    if product and product.product_type != ProductType.IAP:
        receipt.status = ReceiptStatus.INVALID
        receipt.msg = f"Product type {product.product_type.value} is not allowed via /request endpoint. Use /free or /mileage endpoint instead."
        raise_error(
            sess,
            receipt,
            ValueError(
                f"Requested product {product.id}::{product.name} (type: {product.product_type.value}) cannot be processed via /request endpoint. "
                f"Please use /free endpoint for FREE products or /mileage endpoint for MILEAGE products."
            ),
        )

    receipt.status = ReceiptStatus.VALID
    logger.info(f"Send voucher request: {receipt.uuid}")

    now = datetime.now(timezone.utc)
    if (product.open_timestamp and product.open_timestamp > now) or (
        product.close_timestamp and product.close_timestamp < datetime.now(timezone.utc)
    ):
        receipt.status = ReceiptStatus.TIME_LIMIT
        raise_error(sess, receipt, ValueError(f"Not in product opening time"))

    receipt = check_required_level(sess, receipt, product)

    # Handle season pass products differently
    #   판별은 shared.models.product.is_season_pass_product 한 곳에 둔다 — 바우처 발급 워커도
    #   같은 집합을 알아야 하는데(시즌패스는 tx_status 가 NULL 로 남는다) 규칙을 복제하면 어긋난다.
    if is_season_pass_product(product):
        """
        SKU Rule : {store}_pkg_{passType}{seasonIndex}{suffix}
        passType : [[seasonpass | couragepass] | adventurebosspass | worldclearpass]
        seasonIndex: integer. Season index is sequential for each type.
        suffix:
          - "" : premium
          - "plus": premium+ for premium
          - "all" : premium & premium+
          - "premium": new premium type. premium & premium+
        """
        # NOTE: Check purchase limit using avatar_addr, not agent_addr
        #   고정 SKU 행은 account_limit 을 비워 두고 시즌당 1회 제한을 시즌패스 서버에 맡긴다 —
        #   상품 단위 누적은 시즌을 넘어 쌓여, 고정 SKU 에선 몇 시즌 뒤 영영 못 사게 된다.
        #   비패스 분기와 같은 가드다(None 이면 `purchase_count > None` 이 TypeError).
        if product.account_limit:
            receipt = check_purchase_limit(
                sess,
                receipt,
                product,
                limit_type="account",
                limit=product.account_limit,
                use_avatar=True,
            )

        prefix, body = product.google_sku.split("pass")
        try:
            if "season" in prefix or "courage" in prefix:
                pass_type = "CouragePass"
            elif "adventure" in prefix:
                pass_type = "AdventureBossPass"
            elif "world" in prefix:
                pass_type = "WorldClearPass"
            else:
                pass_type = None
            season_index = int("".join([x for x in body if x.isdigit()]))
        except:
            pass_type = None
            season_index = 0

        # 고정 SKU: 위 SKU 파싱은 숫자가 없어 pass_type=None·season_index=0 이 된다. 시즌 번호는
        #   **결제 시각**의 시즌(시즌패스 서버)에서, 구성품은 그 회차 행에서 읽는다(app/fixed_pass.py).
        #   고정 행 자체엔 구성품이 없다.
        reward_product = product
        fixed_kind = fixed_pass_kind(product.google_sku)
        if fixed_kind:

            def reject_not_granted(reason: str, transient: bool = False) -> NoReturn:
                # 시즌패스를 부르기 전이라 지급이 없었음이 확실하다. #497 의 "지급 전 거절"과
                #   같은 규칙: Google/원스토어는 INVALID(확정 안 함 → 자동환불), Apple/WEB 은
                #   예전 시즌패스 실패와 같은 모양(VALID+msg, 500).
                #   V8 은 환불 API 가 있다: 확실한 미지급은 INVALID(→ 웹훅이 VX 환불), 시즌 조회 실패 같은
                #   일시 오류는 지급 전 상태로 남겨(VALID 로 굳히지 않음) 웹훅 503 → 재시도가 같은 영수증으로 이어 간다.
                receipt.msg = reason
                logger.error(f"[FIXED_PASS_REJECTED] {receipt.uuid} :: {reason}")
                if is_v8:
                    if transient:
                        receipt.status = ReceiptStatus.VALIDATION_REQUEST
                        raise_error(sess, receipt, Exception(reason))
                    receipt.status = ReceiptStatus.INVALID
                    raise_error(sess, receipt, ValueError(reason))
                if receipt.store in DEFERRED_ACK_STORES:
                    receipt.status = ReceiptStatus.INVALID
                    raise_error(sess, receipt, ValueError(reason))
                raise_error(sess, receipt, Exception(reason))

            # 시즌 귀속 시각은 스토어가 검증해 준 값만 쓴다. Google 의 receipt.purchased_at 은
            #   클라 Payload 그대로라(서명 검증 없음) 시즌을 고르게 둘 수 없다.
            if (
                receipt.store in (Store.GOOGLE, Store.GOOGLE_TEST)
                and purchase is not None
                and purchase.purchaseTimeMillis
            ):
                granted_at = datetime.fromtimestamp(
                    int(purchase.purchaseTimeMillis) / 1000, tz=timezone.utc
                )
            else:
                granted_at = receipt.purchased_at
            if granted_at.tzinfo is None:
                granted_at = granted_at.replace(tzinfo=timezone.utc)

            try:
                window = fetch_season_for_purchase(
                    fixed_kind.pass_type, PlanetID(receipt.planet_id), granted_at
                )
            except SeasonLookupError as e:
                reject_not_granted(f"season lookup failed :: {e}", transient=True)
            if window is None:
                # 결제 시각에 진행 중인 시즌이 없다(경계 공백·시즌 미등록). 회차 SKU 시절에
                #   끝난 시즌 결제가 /upgrade 404 로 끝나던 것과 같은 결과다.
                reject_not_granted(f"no season at {granted_at.isoformat()}")
            reward_product = find_component_product(
                sess, product, fixed_kind, window.season_index
            )
            if reward_product is None:
                reject_not_granted(
                    f"no component row for season {window.season_index}"
                )
            # 아바타당 시즌당 1회 — 시즌패스가 중복을 거절하기 전에 IAP 가 먼저 막는다. 결제 확정
            #   전이다. Google/원스토어는 INVALID 로 닫는다(재진입 400 → 어떤 클라도 consume 안 함 →
            #   자동환불). PURCHASE_LIMIT_EXCEED 는 재진입 때 200 이라 구버전 클라(470.0.11 前)가
            #   consume 해 버린다. Apple/WEB 은 기존 한도 초과와 같은 PURCHASE_LIMIT_EXCEED(400).
            if (
                count_granted_in_season(
                    sess, product, receipt, window.season_index, reward_product
                )
                >= FIXED_PASS_LIMIT_PER_SEASON
            ):
                reason = f"already purchased in season {window.season_index}"
                receipt.msg = reason
                logger.info(f"[FIXED_PASS_LIMIT] {receipt.uuid} :: {reason}")
                receipt.status = (
                    ReceiptStatus.INVALID
                    if receipt.store in DEFERRED_ACK_STORES
                    else ReceiptStatus.PURCHASE_LIMIT_EXCEED
                )
                raise_error(
                    sess,
                    receipt,
                    ValueError("Season pass already purchased for this season."),
                )
            pass_type = fixed_kind.pass_type
            season_index = window.season_index
            # CS·감사용 — 영수증은 고정 행을 가리키므로 몇 회차 구성품이 나갔는지 여기 남긴다.
            data = dict(receipt.data or {})
            data["SeasonPassGrant"] = {
                "season_index": season_index,
                "component_product_id": reward_product.id,
                "component_sku": reward_product.google_sku,
            }
            receipt.data = data

        season_pass_host = config.season_pass_host
        claim_list = [
            {"ticker": x.fungible_item_id,
             "amount": x.amount * (2 if receipt.planet_id in (PlanetID.THOR, PlanetID.THOR_INTERNAL) else 1),
             "decimal_places": 0}
            for x in reward_product.fungible_item_list
        ]
        claim_list.extend([
            {"ticker": x.ticker,
             "amount": floor(x.amount * (2 if receipt.planet_id in (PlanetID.THOR, PlanetID.THOR_INTERNAL) else 1)),
             "decimal_places": x.decimal_places}
            for x in reward_product.fav_list
        ])
        season_pass_type = "".join([x for x in body if x.isalpha()])
        if is_v8:
            _mark_v8_publish(sess, receipt, v8)
        try:
            resp = requests.post(
                f"{season_pass_host}/api/user/upgrade",
                json={
                    "planet_id": receipt_data.planetId.value.decode("utf-8"),
                    "agent_addr": receipt.agent_addr.lower(),
                    "avatar_addr": receipt.avatar_addr.lower(),
                    "pass_type": pass_type,
                    "season_index": int(season_index),
                    "is_premium": season_pass_type in ("", "all", "premium"),
                    "is_premium_plus": season_pass_type in ("plus", "all", "premium"),
                    "g_sku": product.google_sku,
                    "a_sku": product.apple_sku,
                    # SeasonPass only uses claims
                    "reward_list": claim_list,
                },
                headers={"Authorization": f"Bearer {create_season_pass_jwt()}"},
            )
        except requests.RequestException as e:
            # 요청이 시즌패스에 닿았는지 모른다(연결 중 끊김 등) → 지급됐을 수 있다.
            #   아래 "불확실" non-200 과 똑같이 VALID+msg 로 commit 하고 결제를 확정한다(무료
            #   지급을 막는 쪽). commit 을 먼저 해서 advisory 락을 푼 뒤에 외부 왕복을 한다.
            #   연결 자체가 안 된 경우(ConnectTimeout 등)도 구분하지 않고 보수적으로 확정한다.
            receipt.msg = f"request failed :: {e}"
            logger.error(
                f"[SP_GRANT_UNKNOWN] {receipt.uuid} :: season-pass request failed: {e}"
            )
            sess.add(receipt)
            sess.commit()
            confirm_store_purchase()
            raise
        if resp.status_code != 200:
            receipt.msg = f"{resp.status_code} :: {resp.text}"
            msg = f"SeasonPass Upgrade Failed: {resp.text}"
            logging.error(msg)
            if (receipt.store in DEFERRED_ACK_STORES or is_v8) and season_pass_rejected_before_grant(
                resp.status_code, resp.text
            ):
                if is_v8:
                    # 지급이 없었음이 확실하다 — 발행 표시를 지워 웹훅이 VX 를 환불하게 한다.
                    data = dict(receipt.data or {})
                    data.pop(V8_PUBLISH_MARK, None)
                    data.pop(V8_PUBLISH_RAISED, None)
                    receipt.data = data
                # 지급이 없었음이 확실하다 → 결제를 확정하지 않고(ack 안 함) INVALID 로 닫는다.
                #   설정 오류(JWT 시크릿·시계 차이 401, 라우트 404)면 **모든** 시즌패스 결제가
                #   여기로 와서 조용히 환불된다 — 태그로 급증 알람을 붙일 수 있게 남긴다.
                #   스토어가 3일 뒤 자동환불하고, 같은 결제로 다시 들어오면 dedup 게이트가
                #   400 으로 거절해 클라이언트도 consume 하지 않는다. 예전엔 VALID+msg 로 남아
                #   재진입 시 200 VALID → 클라 consume → 돈만 내고 끝났다(중복 구매 사례).
                logger.error(
                    f"[SP_REJECTED_BEFORE_GRANT] {receipt.uuid} :: "
                    f"status={resp.status_code} store={getattr(receipt.store, 'name', receipt.store)}"
                )
                receipt.status = ReceiptStatus.INVALID
                raise_error(sess, receipt, ValueError(msg))
            # 지급 여부가 불확실하다(Apple/WEB 은 전부 여기) → 예전과 같이 VALID+msg 로 남기고
            #   결제를 확정한다(운영 확인 대상, /retry 는 msg 를 보고 거절한다). commit 뒤에 확정.
            logger.error(
                f"[SP_GRANT_UNKNOWN] {receipt.uuid} :: status={resp.status_code}"
            )
            sess.add(receipt)
            sess.commit()
            confirm_store_purchase()
            logger.error(f"[{receipt.uuid}] :: {msg}")
            raise Exception(msg)
    else:
        if product.daily_limit:
            receipt = check_purchase_limit(
                sess, receipt, product, "daily", product.daily_limit
            )
        if product.weekly_limit:
            receipt = check_purchase_limit(
                sess, receipt, product, "weekly", product.weekly_limit
            )
        if product.account_limit:
            receipt = check_purchase_limit(
                sess, receipt, product, "account", product.account_limit
            )

        msg = {
            "agent_addr": receipt_data.agentAddress.lower(),
            "avatar_addr": receipt_data.avatarAddress.lower(),
            "product_id": product.id,
            "uuid": str(receipt.uuid),
            "planet_id": receipt_data.planetId.decode("utf-8"),
            "package_name": receipt.package_name,
        }

        send_product_message = SendProductMessage(uuid=str(receipt.uuid))
        if is_v8:
            _mark_v8_publish(sess, receipt, v8)
        try:
            task_id = send_to_worker("iap.send_product", send_product_message.model_dump())
        except Exception:
            if is_v8:
                _mark_v8_publish_raised(sess, receipt)
            raise
        logging.debug(
            f"Task for product {receipt.uuid} sent to Celery worker with task_id: {task_id}"
        )

    # 지급을 내보낸 뒤에 원스토어 구매확인을 친다. 원스토어는 3일 안에 소비/승인되지 않은
    #   구매를 자동 환불하는데, 클라이언트가 consume 을 안 하면(앱을 죽이거나 호출을 막으면)
    #   **지급은 나갔는데 결제만 사라진다.** 정상 흐름에서는 클라이언트 consume 이 먼저
    #   닫지만, 그걸 믿을 수 없으니 서버가 같은 창을 닫는다.
    #   Google 일반 상품(`ack_google`)과 달리 검증 직후가 아니라 여기서 하는 이유는, 검증만 되고
    #   지급이 막힌 건(TIME_LIMIT·구매제한·시즌패스 실패 등)은 환불되게 두려는 것이다 —
    #   그 경로들은 위에서 raise_error 로 빠져나가 여기까지 오지 않는다.
    #   실패해도 지급은 이미 나갔으므로 로그만 남기고 진행한다.
    receipt = upsert_mileage(sess, product, receipt)
    sess.add(receipt)
    sess.commit()
    sess.refresh(receipt)

    #   ⚠️ commit **뒤**에 둔다. 이 호출은 외부 HTTP 왕복(최악 토큰 5s + POST 5s)인데,
    #   커밋 전에 두면 그동안 트랜잭션과 `pg_advisory_xact_lock`(#482)을 계속 쥔다.
    #   #482 가 lock_timeout 을 10s 로 고른 근거가 "dedup SELECT 는 웜 0.2s" 였으니
    #   원스토어 경로가 그 예산을 혼자 넘긴다. API 풀은 기본(5+10)이라 원스토어가 느려지면
    #   Google/Apple 요청까지 커넥션 체크아웃에서 대기한다.
    #   순서를 바꿔도 안전한 이유: 실패해도 로그만 남기고 진행하므로 DB 상태에 의존하지 않는다.
    #   시즌패스 Google 결제의 미뤄둔 ack 도 같은 이유로 여기서 친다(시즌패스 지급 성공 뒤).
    confirm_store_purchase()

    return receipt


@router.post("/free", response_model=ReceiptDetailSchema)
def free_product(
    receipt_data: FreeReceiptSchema,
    x_iap_packagename: Annotated[
        PackageName | None, Header()
    ] = PackageName.NINE_CHRONICLES_M,
    authorization: Annotated[Optional[str], Header()] = None,
    sess=Depends(session),
    # FastAPI 는 타입이 `Request` 인 것으로 주입한다 — `Optional[Request]` 로 바꾸면 주입되지 않는다.
    request: Request = None,
):
    """
    # Purchase Free Product
    ---

    **Purchase free product and unload product from IAP garage to buyer.**

    ### Request Body
    - `store` :: int : Store type in IntEnum. Please see `StoreType` Enum.
    - `agentAddress` :: str : 9c agent address of buyer.
    - `avatarAddress` :: str : 9c avatar address to get items.
    - `sku` :: str : Purchased product SKU
    """
    if not receipt_data.planetId:
        raise ReceiptNotFoundException("", "")

    # 요청자가 이 agent 의 주인인지(app/requester_auth.py). 설정을 켜면 영수증을 만들기 전에 거절한다.
    check_requester(
        authorization,
        receipt_data.agentAddress,
        enforce=config.require_requester_auth_for_purchase,
        endpoint="POST /purchase/free",
    )

    order_id = f"FREE-{uuid4()}"
    receipt = Receipt(
        store=receipt_data.store,
        package_name=x_iap_packagename.value,
        data={"SKU": receipt_data.sku, "OrderId": order_id},
        agent_addr=receipt_data.agentAddress.lower(),
        avatar_addr=receipt_data.avatarAddress.lower(),
        order_id=order_id,
        purchased_at=datetime.now(timezone.utc),
        planet_id=receipt_data.planetId.value,
    )
    client_ip = request_client_ip(request)

    # Validation
    # 요청 자체가 가짜인 거절(주소 형식·차단 목록·운영망 TEST 스토어)은 영수증을 만들지 않는다
    #   — 위 "가짜 요청 거절" 설명 참고. DB·노드를 쓰지 않는 검사라 상품 조회보다 먼저 한다.
    #   영수증은 소유 확인까지 지난 뒤에 저장한다.
    screen_fake_request(FREE_ENDPOINT, receipt, client_ip)

    product = sess.scalar(
        select(Product)
        .options(joinedload(Product.fav_list))
        .options(joinedload(Product.fungible_item_list))
        .where(
            Product.active.is_(True),
            or_(
                Product.google_sku == receipt_data.sku,
                Product.apple_sku == receipt_data.sku,
                Product.apple_sku_k == receipt_data.sku,
            ),
        )
    )
    receipt.product_id = product.id if product is not None else None
    if not product:
        receipt.status = ReceiptStatus.INVALID
        receipt.msg = f"Product {receipt_data.sku} not exists or inactive"
        raise_error(
            sess,
            receipt,
            ValueError(f"Product {receipt_data.sku} not found or inactive"),
        )

    if product.product_type != ProductType.FREE:
        receipt.status = ReceiptStatus.INVALID
        receipt.msg = "This product it not for free"
        raise_error(
            sess,
            receipt,
            ValueError(
                f"Requested product {product.id}::{product.name} is not for free"
            ),
        )

    # `/free` 도 무인증이라 남의 agent 로 그 사람의 무료 한도를 쓰고 내 아바타로 받을 수 있다
    #   (2026-12-07 `/mileage` 탈취와 같은 구조). 시간·한도·레벨 검사보다 **먼저** 소유를 확인한다
    #   — 없는 아바타가 레벨 -1 로 REQUIRED_LEVEL 이 되거나 한도에 걸려 정상 거절처럼 보이지 않게.
    check_avatar_owner_before_receipt(
        sess, "FREE_AVATAR_REJECTED", FREE_ENDPOINT, receipt, client_ip
    )
    sess.add(receipt)
    sess.commit()
    sess.refresh(receipt)

    if (
        product.open_timestamp and product.open_timestamp > datetime.now(timezone.utc)
    ) or (
        product.close_timestamp and product.close_timestamp < datetime.now(timezone.utc)
    ):
        receipt.status = ReceiptStatus.TIME_LIMIT
        raise_error(sess, receipt, ValueError(f"Not in product opening time"))

    # Purchase Limit
    if product.daily_limit:
        receipt = check_purchase_limit(
            sess, receipt, product, limit_type="daily", limit=product.daily_limit
        )
    if product.weekly_limit:
        receipt = check_purchase_limit(
            sess, receipt, product, limit_type="weekly", limit=product.weekly_limit
        )
    if product.account_limit:
        receipt = check_purchase_limit(
            sess, receipt, product, limit_type="account", limit=product.account_limit
        )

    # Required level
    receipt = check_required_level(sess, receipt, product)

    receipt.status = ReceiptStatus.VALID
    receipt = upsert_mileage(sess, product, receipt)
    sess.add(receipt)
    sess.commit()
    sess.refresh(receipt)

    msg = {
        "agent_addr": receipt_data.agentAddress.lower(),
        "avatar_addr": receipt_data.avatarAddress.lower(),
        "product_id": product.id,
        "uuid": str(receipt.uuid),
        "planet_id": receipt_data.planetId.decode("utf-8"),
        "package_name": receipt.package_name,
    }

    send_product_message = SendProductMessage(uuid=str(receipt.uuid))
    task_id = send_to_worker("iap.send_product", send_product_message.model_dump())
    logging.debug(
        f"Task for product {receipt.uuid} sent to Celery worker with task_id: {task_id}"
    )

    return receipt


@router.post("/mileage", response_model=ReceiptDetailSchema)
def mileage_product(
    receipt_data: FreeReceiptSchema,
    x_iap_packagename: Annotated[
        PackageName | None, Header()
    ] = PackageName.NINE_CHRONICLES_M,
    authorization: Annotated[Optional[str], Header()] = None,
    sess=Depends(session),
    # FastAPI 는 타입이 `Request` 인 것으로 주입한다 — `Optional[Request]` 로 바꾸면 주입되지 않는다.
    request: Request = None,
):
    """
    # Purchase Mileage Product
    ---

    **Purchase mileage product and unload product from IAP garage to buyer.**

    ### Request Body
    - `store` :: int : Store type in IntEnum. Please see `StoreType` Enum.
    - `agentAddress` :: str : 9c agent address of buyer.
    - `avatarAddress` :: str : 9c avatar address to get items.
    - `sku` :: str : Purchased product SKU
    """
    if not receipt_data.planetId:
        raise ReceiptNotFoundException("", "")

    # 요청자가 이 agent 의 주인인지(app/requester_auth.py). 설정을 켜면 영수증을 만들기 전에 거절한다.
    check_requester(
        authorization,
        receipt_data.agentAddress,
        enforce=config.require_requester_auth_for_purchase,
        endpoint="POST /purchase/mileage",
    )

    order_id = f"MILE-{uuid4()}"
    receipt = Receipt(
        store=receipt_data.store,
        package_name=x_iap_packagename.value,
        data={"SKU": receipt_data.sku, "OrderId": order_id},
        agent_addr=receipt_data.agentAddress.lower(),
        avatar_addr=receipt_data.avatarAddress.lower(),
        order_id=order_id,
        purchased_at=datetime.now(timezone.utc),
        planet_id=receipt_data.planetId.value,
    )
    client_ip = request_client_ip(request)

    # Validation
    # 요청 자체가 가짜인 거절(주소 형식·차단 목록·운영망 TEST 스토어)은 영수증을 만들지 않는다
    #   — 위 "가짜 요청 거절" 설명 참고. DB·노드를 쓰지 않는 검사라 상품 조회보다 먼저 한다.
    #   영수증은 소유 확인까지 지난 뒤에 저장한다.
    screen_fake_request(MILEAGE_ENDPOINT, receipt, client_ip)

    product = sess.scalar(
        select(Product)
        .options(joinedload(Product.fav_list))
        .options(joinedload(Product.fungible_item_list))
        .where(
            Product.active.is_(True),
            or_(
                Product.google_sku == receipt_data.sku,
                Product.apple_sku == receipt_data.sku,
                Product.apple_sku_k == receipt_data.sku,
            ),
        )
    )
    receipt.product_id = product.id if product is not None else None
    if not product:
        receipt.status = ReceiptStatus.INVALID
        receipt.msg = f"Product {receipt_data.sku} not exists or inactive"
        raise_error(
            sess,
            receipt,
            ValueError(f"Product {receipt_data.sku} not found or inactive"),
        )

    if product.product_type != ProductType.MILEAGE:
        receipt.status = ReceiptStatus.INVALID
        receipt.msg = "This product it not for free"
        raise_error(
            sess,
            receipt,
            ValueError(
                f"Requested product {product.id}::{product.name} is not mileage product"
            ),
        )

    # 마일리지 차감은 되돌릴 수 없다. 지급 대상 아바타가 체인에 있고 이 agent 소유인지 확인한다
    #   — 없는 아바타로 사면 차감만 되고 지급 tx 는 FailedLoadStateException 으로 실패한다
    #   (2026-12-07 receipt 3008441). 노드 조회가 실패해도 차감하지 않는다.
    #   잔액·레벨·한도 검사보다 **먼저** 한다: 가짜 agent 는 잔액이 0 이라 잔액 검사가 먼저면
    #   NOT_ENOUGH_MILEAGE 로 정상 거절처럼 보이고, `get_mileage` 가 그 agent 의 Mileage 행까지 만든다.
    check_avatar_owner_before_receipt(
        sess, "MILEAGE_AVATAR_REJECTED", MILEAGE_ENDPOINT, receipt, client_ip
    )
    sess.add(receipt)
    sess.commit()
    sess.refresh(receipt)

    if (
        product.open_timestamp and product.open_timestamp > datetime.now(timezone.utc)
    ) or (
        product.close_timestamp and product.close_timestamp < datetime.now(timezone.utc)
    ):
        receipt.status = ReceiptStatus.TIME_LIMIT
        raise_error(sess, receipt, ValueError(f"Not in product opening time"))

    # Fetch and validate mileage
    target_mileage = get_mileage(sess, receipt_data.agentAddress)

    check_enough_mileage(sess, receipt, product, target_mileage)

    # Required level
    receipt = check_required_level(sess, receipt, product)

    # 레벨 조회(노드 왕복)가 끝난 뒤에 잠그고 잔액을 다시 본다. 여기부터 commit 까지는 DB 작업만 한다.
    #   구매 한도도 이 잠금 안에서 센다. 거절(raise_error)은 commit 하므로 잠금도 함께 풀린다.
    lock_mileage(sess, target_mileage)
    check_enough_mileage(sess, receipt, product, target_mileage)

    # Purchase Limit
    if product.daily_limit:
        receipt = check_purchase_limit(
            sess, receipt, product, limit_type="daily", limit=product.daily_limit
        )
    if product.weekly_limit:
        receipt = check_purchase_limit(
            sess, receipt, product, limit_type="weekly", limit=product.weekly_limit
        )
    if product.account_limit:
        receipt = check_purchase_limit(
            sess, receipt, product, limit_type="account", limit=product.account_limit
        )

    # Handle mileage
    target_mileage.mileage -= product.mileage_price
    receipt = upsert_mileage(sess, product, receipt, target_mileage)
    receipt.status = ReceiptStatus.VALID
    sess.commit()
    sess.refresh(receipt)

    msg = {
        "agent_addr": receipt_data.agentAddress.lower(),
        "avatar_addr": receipt_data.avatarAddress.lower(),
        "product_id": product.id,
        "uuid": str(receipt.uuid),
        "planet_id": receipt_data.planetId.decode("utf-8"),
        "package_name": receipt.package_name,
    }

    send_product_message = SendProductMessage(uuid=str(receipt.uuid))
    task_id = send_to_worker("iap.send_product", send_product_message.model_dump())
    logging.debug(
        f"Task for product {receipt.uuid} sent to Celery worker with task_id: {task_id}"
    )

    return receipt


@router.get("/history", response_model=List[PurchaseHistorySchema])
def purchase_history(
    agent_addr: str,
    offset: int = 0,
    limit: int = 10,
    epoch: Optional[datetime] = None,
    product_id: Optional[int] = None,
    authorization: Annotated[Optional[str], Header()] = None,
    sess=Depends(session),
):
    """
    Get succeeded IAP type purchase list.

    :param agent_addr: Agent address to find.
    :param offset: Offset to find. Ignore latest K receipts
    :param limit: Limit to get receipt. Maximum 100 receipt can be fetched.
    :param epoch: Optional. If provided, search only purchased after epoch.
    :param product_id: Optional. If product_id provided, search only this product's purchase history.
    :return: receipt detail list.
    """
    # 무인증 조회라 남의 구매 이력을 훑는 데 쓰였다(2026-12-07). 주소 형식이 틀리면 DB 전에 거절하고,
    #   설정을 켜면 본인(또는 서비스)만 조회한다. 영수증은 `0x`+소문자로 저장돼 있어 같은 값으로 찾는다.
    agent_addr = format_addr(agent_addr)
    if not is_valid_address(agent_addr):
        raise ValueError("Invalid address format: agent_addr")
    check_requester(
        authorization,
        agent_addr,
        enforce=config.require_requester_auth_for_lookup,
        endpoint="GET /purchase/history",
    )
    q = (
        select(Receipt)
        .join(Receipt.product)  # Receipt -> Product
        .where(
            Receipt.agent_addr == agent_addr,
            Receipt.status == ReceiptStatus.VALID,
            Product.product_type == ProductType.IAP,
        )
        .options(
            joinedload(Receipt.product).joinedload(Product.price_list),
            with_loader_criteria(Price, Price.currency == "USD"),
        )
    )

    if epoch:
        q = q.filter(Receipt.purchased_at >= epoch)
    if product_id:
        q = q.filter(Receipt.product_id == product_id)
    if offset:
        q = q.offset(offset)
    if limit:
        q = q.limit(min(limit, 100))

    return sess.scalars(q.order_by(desc(Receipt.id))).unique().all()


@router.get("/status", response_model=Dict[UUID, Optional[ReceiptDetailSchema]])
def purchase_status(uuid: Annotated[List[UUID], Query()] = ..., sess=Depends(session)):
    """
    Get current status of receipt.
    You can validate multiple UUIDs at once.

    **NOTE**
    For the non-existing UUID, response body of that UUID would be `null`. Please be aware client must handle `null`.
    """
    receipt_dict = {
        x.uuid: x
        for x in sess.scalars(select(Receipt).where(Receipt.uuid.in_(uuid))).fetchall()
    }
    return {x: receipt_dict.get(x, None) for x in uuid}
