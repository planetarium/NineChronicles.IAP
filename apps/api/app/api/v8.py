"""
V8(Verse8) VX 결제 연동 — 9c 웹 게임(V8 iframe)의 모바일 상점.

    게임 ─ POST /api/v8/intent (X-V8-Auth: ?auth= 게임 토큰) ─▶ V8Order(PENDING)  [무료·마일리지 상품은 여기서 바로 지급]
    게임 ─ postMessage OPEN_VX_SHOP_DIALOG ─▶ V8 결제 창 → VX 차감
    V8(g2-sync 외부 전달, EXTERNAL_ONLY) ─ POST /api/v8/webhook ─▶ 서명·시각·eventId 멱등 → 주문 대조 → 판매 재조회
                                                                  → request_product(store=V8) → 영수증·마일리지·send_product
                                                                  → 거절이면 V8 환불 API
    게임 ─ GET /api/v8/orders/{id} ─▶ 상태(원작 IsDelivered 판정: 영수증 VALID 또는 tx 있음)

스트라이프 웹 결제(WEB)에서 가져온 규칙: 상품 번호(Product.id)·가격표(Price 행)·구매 한도(check_purchase_limit)·
마일리지(upsert_mileage)·지급(send_product)·중복 방지((store, order_id) lock)·실패 시 환불. 결제 창·차감은 V8 이 한다.

V8 알림 본문에는 9c 아바타가 없다 → 결제 전에 주문으로 묶는다. 알림을 주문에 붙이는 방법은 둘:
  - 본문에 `clientReference`(게임이 결제 창에 넘긴 우리 주문 id — g2-sync·verse8-vibe 참조값 PR)가 있으면 그 주문으로.
    그 주문의 **계정**이 알림과 다르면(남의 주문 id) 지급하지 않고 이벤트를 needs_review 로 보류한다(참조 주문은 그대로) —
    지급이 없었음이 확실하므로 다음 정기 재처리가 유예 없이 그 판매를 환불한다(refund_held). 같은 계정인데 상품·verse 만
    다르거나 붙일 수 없는 상태면 아래 예전 대조로 간다.
  - 없으면(참조값 이전 알림·참조값 없이 연 결제 창) 예전대로 (V8 계정, 상품, 시간). 같은 (계정, 상품)의 대기 주문은
    1개(스트라이프와 같은 규칙)라 보통 후보가 하나다.
판매는 V8 판매 조회로 재확인한다. 본문에 `purchaseId`(V8 판매 id)가 있으면 그 판매만 후보로 본다(없으면 후보 중 가장 오래된 것 —
주문을 못 찾았을 때는 알림 시각 + SALE_AFTER_EVENT_TOLERANCE_SECONDS 안에 생긴 판매만).
알림이 끝내 안 온 판매는 정기 재처리(워커 beat, 10분)가 주문에 지급하거나 환불한다 — `v8_reprocess` 참고.
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional
from uuid import UUID, uuid4

import requests
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from shared._graphql import create_headless_token
from shared.enums import PackageName, PlanetID, ProductType, ReceiptStatus, Store, V8OrderStatus
from shared.models.product import Price, Product, fixed_pass_kind, is_season_pass_product
from shared.models.receipt import Receipt
from shared.models.user import AvatarLevel
from shared.models.v8 import V8Event, V8Order
from shared.schemas.receipt import FreeReceiptSchema, ReceiptSchema
from shared.utils.address import format_addr, is_derived_avatar
from shared.utils.v8 import (
    V8AuthError,
    _parse_dt as _v8_dt,
    find_candidate_sales,
    sale_client_reference,
    sale_is_completed,
    sale_product,
    sale_wallet,
    verify_game_token,
    verify_webhook_signature,
)
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import joinedload
from starlette.responses import JSONResponse

from app.catalog import in_cash_catalog
from app.config import config
from app.dependencies import session
from app.requester_auth import check_requester
from app.utils import get_purchase_count, verify_token
from app.v8_client import get_v8_sales_client
from app.v8_env import (
    DEFAULT,
    UnknownOrigin,
    V8Env,
    V8EnvUnavailable,
    active_envs,
    env_for_origin,
    env_of,
    owner_token_expires_at,
    receipt_order_id,
    same_env_clause,
    scope_like,
    split_scope,
)

router = APIRouter(prefix="/v8", tags=["V8"])
logger = structlog.get_logger(__name__)

EVENT_TYPE = "vx_shop.purchase"
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
ACTIVE_ORDER = (V8OrderStatus.PENDING, V8OrderStatus.PAID)


# ─────────────────────────────────────────────────────────── 공통


def _error(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _request_env(origin: Optional[str]) -> V8Env:
    """게임 요청이 어느 V8 환경에서 왔나(app/v8_env.py). 추가 환경이 없으면 늘 기본."""
    try:
        return env_for_origin(origin)
    except V8EnvUnavailable:
        raise _error(503, "DISABLED", "V8 payment is not configured for this environment")
    except UnknownOrigin as e:
        logger.warning(f"[V8_ENV] unknown request origin :: {str(e)[:200]!r}")
        raise _error(403, "ORIGIN_NOT_ALLOWED", "cannot tell the V8 environment from the request origin")


def _credential(token: Optional[str], env: V8Env):
    try:
        return verify_game_token(token or "", env.game_token_signer, env.verses.keys())
    except V8AuthError as e:
        raise _error(401, "UNAUTHORIZED", str(e))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(d: Optional[datetime]) -> Optional[datetime]:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _v8_price(sess, product_id: int) -> Optional[int]:
    price = sess.scalar(
        select(Price)
        .where(Price.product_id == product_id, Price.store == Store.V8, Price.currency == "VX")
        .order_by(Price.id.desc())
        .limit(1)
    )
    return int(price.price) if price and int(price.price) > 0 else None


def _avatar_level(sess, planet_id: str, agent: str, avatar: str) -> int:
    """purchase.check_required_level 과 같은 출처(AvatarLevel 캐시 → 헤드리스)지만 영수증을 만들지 않는다(결제 전 검사)."""
    cached = sess.scalar(
        select(AvatarLevel).where(AvatarLevel.avatar_addr == avatar, AvatarLevel.planet_id == planet_id.encode())
    )
    level = cached.level if cached else -1
    from app.api.purchase import AVATAR_LEVEL_QUERY  # 순환 임포트 회피

    try:
        gql_url = config.converted_gql_url_map[PlanetID(planet_id.encode())]
        # 주소는 variables 로(질의 문자열에 끼우지 않는다), 토큰은 직접 만든다 — `GQL(...)` 생성자는 timeout 없는
        #   스키마 introspection 을 한다(purchase.fetch_avatar_level 과 같은 방식).
        resp = requests.post(
            gql_url,
            json={"query": AVATAR_LEVEL_QUERY, "variables": {"avatarAddress": avatar}},
            headers={"Authorization": f"Bearer {create_headless_token(config.headless_jwt_secret)}"},
            timeout=1,
        )
        fetched = resp.json()["data"]["stateQuery"]["avatar"]["level"]
        if isinstance(fetched, bool) or not isinstance(fetched, int):
            raise ValueError(f"unexpected level {fetched!r}")
        level = max(level, fetched)
    except Exception as e:  # noqa: BLE001 — 조회 실패는 캐시 값으로(웹훅 단계에서 한 번 더 본다)
        logger.warning(f"[V8] avatar level lookup failed :: {e}")
    return level


class OrderReceipt(BaseModel):
    uuid: UUID
    status: str
    txStatus: Optional[str] = None


class V8OrderSchema(BaseModel):
    orderId: UUID
    status: str
    productId: int
    v8ProductId: str
    priceVx: Optional[int] = None
    currency: str = "VX"
    expiresAt: datetime
    delivered: bool = False
    receipt: Optional[OrderReceipt] = None
    msg: Optional[str] = None


def _order_view(sess, order: V8Order) -> V8OrderSchema:
    receipt = sess.get(Receipt, order.receipt_id) if order.receipt_id else None
    rv = None
    delivered = False
    if receipt is not None:
        rv = OrderReceipt(
            uuid=receipt.uuid,
            status=receipt.status.name,
            txStatus=receipt.tx_status.name if receipt.tx_status is not None else None,
        )
        # 원작 IAPStoreManager.IsDelivered: tx 가 있거나 VALID
        delivered = receipt.tx_status is not None or receipt.status == ReceiptStatus.VALID
    return V8OrderSchema(
        orderId=order.uuid,
        status=order.status.name,
        productId=order.product_id,
        v8ProductId=order.sku,
        priceVx=order.price_vx,
        expiresAt=order.expires_at,
        delivered=delivered,
        receipt=rv,
        msg=order.msg,
    )


# ─────────────────────────────────────────────────────────── 주문(결제 전)


class V8IntentRequest(BaseModel):
    productId: int
    agentAddress: str
    avatarAddress: str
    planetId: str


INTENT_ENDPOINT = "POST /v8/intent"


def _check_intent_requester(authorization: Optional[str], agent: str, *, enforce: bool) -> None:
    """요청자가 agent 의 주인인가(main 의 요청자 증명 — app/requester_auth.py, `Authorization: Bearer <ES256K 유저 토큰>`).
    V8 게임 토큰(X-V8-Auth)은 V8 계정만 증명하고 9c agent 는 증명하지 않는다 — 9c agent 는 몸통에 적은 값일 뿐이다.
    실패를 intent 의 오류 모양({code, message})으로 바꾼다."""
    try:
        check_requester(authorization, agent, enforce=enforce, endpoint=INTENT_ENDPOINT)
    except HTTPException as e:
        code = "REQUESTER_FORBIDDEN" if e.status_code == 403 else "REQUESTER_UNAUTHORIZED"
        raise _error(e.status_code, code, str(e.detail))


def _check_intent_avatar(sess, planet: str, agent: str, avatar: str) -> None:
    """결제 **전에** 지급 대상 아바타가 이 agent 의 것인지 확인한다(유료·무료·마일리지 모두).
    - 유도 관계(lib9c `avatar-state-{slot}`, 슬롯 0~2): 웹 클라는 유도 주소로만 아바타를 만든다 → 설정과 무관하게 강제.
    - 노드 소유 확인(purchase.verify_avatar_owner_of): 없는 아바타면 결제 뒤 지급 tx 가 실패하고, 남의 아바타면 그 agent 의
      한도를 쓰게 된다. 조회 실패도 결제 창을 열지 않는다(503 — 다시 시도).
    노드를 부르는 동안 DB 연결을 쥐지 않게 먼저 읽기 트랜잭션을 끝낸다(지금까지 SELECT 만 했다)."""
    import app.api.purchase as purchase_mod  # 순환 임포트 회피 + 시험이 purchase.verify_avatar_owner_of 를 바꿔 끼운다

    if not is_derived_avatar(agent, avatar):
        logger.warning(f"[V8_INTENT_AVATAR_REJECTED] not derived :: agent={agent} avatar={avatar} planet={planet}")
        raise _error(400, "AVATAR_NOT_DERIVED", "avatar address is not derived from agent address")
    try:
        pid = PlanetID(planet.encode())
    except ValueError:
        raise _error(400, "PLANET_NOT_ALLOWED", f"unknown planet {planet}")
    sess.rollback()
    owner_error = purchase_mod.verify_avatar_owner_of(pid, agent, avatar)
    if not owner_error:
        return
    logger.warning(f"[V8_INTENT_AVATAR_REJECTED] {owner_error} :: agent={agent} avatar={avatar} planet={planet}")
    if owner_error.startswith(purchase_mod.AVATAR_LOOKUP_FAILED):
        raise _error(503, "AVATAR_LOOKUP_FAILED", "could not verify the avatar, try again")
    if owner_error == purchase_mod.AVATAR_NOT_OWNED:
        raise _error(403, "AVATAR_NOT_OWNED", owner_error)
    raise _error(400, "AVATAR_NOT_FOUND", owner_error)


@router.post("/intent", response_model=V8OrderSchema)
def create_intent(
    body: V8IntentRequest,
    x_v8_auth: Annotated[Optional[str], Header()] = None,
    authorization: Annotated[Optional[str], Header()] = None,
    origin: Annotated[Optional[str], Header()] = None,
    sess=Depends(session),
    # FastAPI 는 타입이 `Request` 인 것으로 주입한다(purchase.free_product 와 같은 주의).
    request: Request = None,
):
    """결제 창을 열기 전에 주문을 만든다(누구·어느 아바타·어느 플래닛). 무료·마일리지 상품은 여기서 바로 지급한다.

    인증 둘: `X-V8-Auth`(V8 게임 토큰 — V8 계정)와 `Authorization`(요청자 증명 — 9c agent 의 ES256K 유저 토큰,
    app/requester_auth.py). 무료·마일리지 상품은 요청자 증명을 **설정과 무관하게 늘 강제**한다(2026-12-07 남의 agent
    마일리지 탈취와 같은 구조 — 이 경로는 새 웹 클라이언트만 써서 유예가 필요 없다). 유료는 결제자가 V8 계정이라
    `require_requester_auth_for_purchase` 설정을 따른다(기본 꺼짐 — 로그만). 아바타 유도 관계·노드 소유는 모두 강제."""
    env = _request_env(origin)
    cred = _credential(x_v8_auth, env)
    verse_id = env.scope(cred.verse)
    if not config.v8_payment_enabled:
        raise _error(503, "DISABLED", "V8 payment is disabled")
    planet = body.planetId.lower()
    if planet not in env.allowed_planets(cred.verse):
        raise _error(400, "PLANET_NOT_ALLOWED", f"planet {body.planetId} is not allowed for this verse")
    try:
        agent = format_addr(body.agentAddress).lower()
        avatar = format_addr(body.avatarAddress).lower()
    except Exception:  # noqa: BLE001
        raise _error(400, "BAD_ADDRESS", "invalid address")
    if not ADDR_RE.match(agent) or not ADDR_RE.match(avatar):
        raise _error(400, "BAD_ADDRESS", "address must be 0x + 40 hex")

    product = sess.scalar(
        select(Product)
        .options(joinedload(Product.fav_list), joinedload(Product.fungible_item_list))
        .where(Product.active.is_(True), Product.id == body.productId)
    )
    if not product:
        raise _error(400, "NOT_FOUND", f"product {body.productId} not found or inactive")
    now = _now()
    if (product.open_timestamp and _aware(product.open_timestamp) > now) or (
        product.close_timestamp and _aware(product.close_timestamp) <= now
    ):
        raise _error(400, "EXPIRED", "not in product opening time")
    if not in_cash_catalog(sess, product.id):
        # 게임 상점(GET /api/product)에 안 실리는 상품 — 꺼진 카테고리뿐이거나 포인트샵 전용(app/catalog.py)
        raise _error(400, "NOT_IN_CATALOG", f"product {product.id} is not listed in the shop catalog")

    free_like = product.product_type in (ProductType.FREE, ProductType.MILEAGE)
    _check_intent_requester(authorization, agent, enforce=free_like or config.require_requester_auth_for_purchase)
    product_type, sku = product.product_type, product.google_sku
    _check_intent_avatar(sess, planet, agent, avatar)  # 노드 조회 전에 트랜잭션을 끝낸다 — product 는 다시 읽힌다

    # 무료·마일리지: 결제가 없다 — 기존 /purchase/free·/mileage 본체를 store=V8 로(포탈·무인증 경로를 거치지 않는다).
    #   요청자 증명·요청 IP 를 그대로 넘긴다(직접 부르면 기본값 None 이라 안쪽 확인이 늘 "증명 없음"이 된다).
    if free_like:
        from app.api.purchase import free_product, mileage_product  # 순환 임포트 회피

        fn = free_product if product_type == ProductType.FREE else mileage_product
        try:
            receipt = fn(
                FreeReceiptSchema(sku=sku, agentAddress=agent, avatarAddress=avatar,
                                  store=config.v8_store, planetId=planet),
                x_iap_packagename=PackageName.NINE_CHRONICLES_V8,
                authorization=authorization,
                sess=sess,
                request=request,
            )
        except ValueError as e:
            raise _error(400, "REJECTED", str(e))
        order = V8Order(verse_id=verse_id, v8_account=cred.account, product_id=product.id, sku=product.google_sku,
                        agent_addr=agent, avatar_addr=avatar, planet_id=planet, price_vx=None,
                        status=V8OrderStatus.DELIVERED, expires_at=now, receipt_id=receipt.id)
        sess.add(order)
        sess.commit()
        sess.refresh(order)
        return _order_view(sess, order)

    price_vx = _v8_price(sess, product.id)
    if price_vx is None:
        raise _error(400, "NO_V8_PRICE", f"product {product.id} has no V8 VX price")
    if product.required_level and _avatar_level(sess, planet, agent, avatar) < product.required_level:
        raise _error(400, "LEVEL", f"required level {product.required_level}")

    # 같은 (V8 계정, 상품) 대기 주문 1개(환경별) — 동시 요청은 같은 키로 직렬화한다
    sess.execute(text("SET LOCAL lock_timeout = '10s'"))
    sess.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"v8order:{cred.account}:{product.google_sku}"})
    pending = sess.scalars(
        select(V8Order).where(
            V8Order.v8_account == cred.account,
            V8Order.sku == product.google_sku,
            V8Order.status == V8OrderStatus.PENDING,
            same_env_clause(V8Order.verse_id, env.name),
        ).order_by(V8Order.created_at)
    ).all()
    for o in pending:
        age = (now - _aware(o.created_at)).total_seconds()
        if age < config.v8_order_pending_seconds:
            raise _error(409, "PENDING_EXISTS", "a pending order exists for this product",
                         orderId=str(o.uuid), retryAfterSeconds=int(config.v8_order_pending_seconds - age))
        o.status = V8OrderStatus.CANCELED
        o.msg = "superseded by a new order"

    # 구매 한도: 영수증(구매 이력) + 결제 중인 주문(PAID). 9c 에이전트·아바타의 한도라 V8 환경을 가리지 않고 센다. 기준은 지급(purchase._request_product)·기존 스토어와 같다 —
    #   시즌패스는 account_limit 만 아바타 기준(use_avatar=True, 하루·주간은 안 봄), 그 밖은 하루·주간·누적 모두 에이전트 기준.
    by_avatar = is_season_pass_product(product)
    owner = (V8Order.avatar_addr == avatar) if by_avatar else (V8Order.agent_addr == agent)
    in_flight = sess.scalar(
        select(func.count(V8Order.id)).where(
            owner, V8Order.product_id == product.id, V8Order.planet_id == planet,
            V8Order.status == V8OrderStatus.PAID,
        )
    ) or 0
    limits = (("account", product.account_limit),) if by_avatar else (
        ("daily", product.daily_limit), ("weekly", product.weekly_limit), ("account", product.account_limit))
    for kind, limit in limits:
        if not limit:
            continue
        used = get_purchase_count(sess, product.id, planet_id=PlanetID(planet.encode()),
                                  agent_addr=None if by_avatar else agent, avatar_addr=avatar if by_avatar else None,
                                  daily_limit=kind == "daily", weekly_limit=kind == "weekly")
        if used + in_flight >= limit:
            sess.commit()  # 대체 취소한 주문은 남긴다
            raise _error(400, "LIMIT", f"{kind} purchase limit reached ({used + in_flight}/{limit})")
    _check_fixed_pass_season(sess, product, planet, avatar, in_flight)

    order = V8Order(verse_id=verse_id, v8_account=cred.account, product_id=product.id, sku=product.google_sku,
                    agent_addr=agent, avatar_addr=avatar, planet_id=planet, price_vx=price_vx,
                    status=V8OrderStatus.PENDING, expires_at=now + timedelta(seconds=config.v8_order_match_seconds))
    sess.add(order)
    sess.commit()
    sess.refresh(order)
    logger.info(f"[V8_ORDER] {order.uuid} account={cred.account} sku={order.sku} price={price_vx}VX")
    return _order_view(sess, order)


def _check_fixed_pass_season(sess, product: Product, planet: str, avatar: str, in_flight: int) -> None:
    """고정 SKU 시즌패스: 아바타당 시즌당 1회(지급 경로 purchase.py `count_granted_in_season` 과 같은 쿼리) — 결제 전에 막는다.
    시즌을 못 정하면(시즌패스 서버 조회 실패·이번 시즌 회차 행 없음) 결제 창을 열지 않는다(지급 쪽도 거절·환불이 된다)."""
    kind = fixed_pass_kind(product.google_sku)
    if not kind:
        return
    from app.fixed_pass import (  # 순환 임포트 회피
        FIXED_PASS_LIMIT_PER_SEASON,
        SeasonLookupError,
        count_granted_for_avatar,
        current_season_for_listing,
        find_component_product,
    )

    pid = PlanetID(planet.encode())
    try:
        window = current_season_for_listing(kind.pass_type, pid)
    except SeasonLookupError as e:
        sess.commit()
        raise _error(503, "SEASON_UNAVAILABLE", f"season lookup failed: {e}")
    component = find_component_product(sess, product, kind, window.season_index) if window else None
    if window is None or component is None:
        sess.commit()
        raise _error(400, "NOT_BUYABLE", "no current season for this pass")
    granted = count_granted_for_avatar(sess, product, pid, avatar, window.season_index, component)
    if granted + in_flight >= FIXED_PASS_LIMIT_PER_SEASON:
        sess.commit()
        raise _error(400, "LIMIT", f"season pass already purchased this season ({granted + in_flight}/{FIXED_PASS_LIMIT_PER_SEASON})")


def _owned_order(sess, order_id: UUID, account: str, env: V8Env) -> V8Order:
    order = sess.scalar(select(V8Order).where(V8Order.uuid == order_id))
    if not order or order.v8_account != account or split_scope(order.verse_id)[0] != env.name:
        raise _error(404, "NOT_FOUND", "order not found")
    return order


@router.get("/orders/{order_id}", response_model=V8OrderSchema)
def get_order(order_id: UUID, x_v8_auth: Annotated[Optional[str], Header()] = None,
              origin: Annotated[Optional[str], Header()] = None, sess=Depends(session)):
    env = _request_env(origin)
    cred = _credential(x_v8_auth, env)
    order = _owned_order(sess, order_id, cred.account, env)
    if order.status == V8OrderStatus.PENDING and _aware(order.expires_at) < _now():
        order.status = V8OrderStatus.EXPIRED
        sess.commit()
    return _order_view(sess, order)


@router.post("/orders/{order_id}/cancel", response_model=V8OrderSchema)
def cancel_order(order_id: UUID, x_v8_auth: Annotated[Optional[str], Header()] = None,
                 origin: Annotated[Optional[str], Header()] = None, sess=Depends(session)):
    """결제 창을 그냥 닫았을 때(원작 사용자 취소). PENDING 만 취소된다 — 이미 결제 알림이 붙었으면 그대로."""
    env = _request_env(origin)
    cred = _credential(x_v8_auth, env)
    order = _owned_order(sess, order_id, cred.account, env)
    if order.status == V8OrderStatus.PENDING:
        order.status = V8OrderStatus.CANCELED
        order.msg = "canceled by player"
        sess.commit()
    return _order_view(sess, order)


# ─────────────────────────────────────────────────────────── 결제 알림(외부 전달)


@router.post("/webhook")
async def v8_webhook(request: Request, sess=Depends(session)):
    """g2-sync 외부 전달(EXTERNAL_ONLY). 2xx 가 아니면 V8 이 30초×2ⁿ 재시도한다(maxRetry 기본 5 → 약 7.5분 뒤 EXHAUSTED —
    그 뒤 남은 건 POST /api/admin/v8/reprocess 나 g2-sync 운영자 재전송으로 복구).
    처리 완료·영구 실패 = 200, 일시 오류(판매 조회 실패·판매 아직 안 보임) = 503."""
    raw = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    return await run_in_threadpool(handle_webhook, raw, headers, sess)


def _used_sale_ids(sess, verse_id: str, candidate_ids: list[str]) -> set[str]:
    """후보 판매 중 이미 쓴 것 — 지급에 쓴(주문·영수증) 판매 + 주문 없는 결제로 환불한(이벤트) 판매. 후보 id 만 IN 으로 본다."""
    ids = [str(x) for x in candidate_ids]
    if not ids:
        return set()
    used = {s for (s,) in sess.execute(select(V8Order.sale_id).where(V8Order.sale_id.in_(ids))).all()}
    used |= {s for (s,) in sess.execute(select(V8Event.sale_id).where(V8Event.sale_id.in_(ids))).all()}
    keys = {receipt_order_id(verse_id, i): i for i in ids}
    for (oid,) in sess.execute(
        select(Receipt.order_id).where(Receipt.store.in_((Store.V8, Store.V8_TEST)), Receipt.order_id.in_(keys))
    ).all():
        used.add(keys[oid])
    return used


def _sale_refunded(verse_id: str, sale_id: str, sales: Optional[list] = None) -> Optional[bool]:
    """V8 판매가 이미 환불됐는가(refundedAt 또는 status=refunded). 확인 못 하면 None.
    sales 를 주면 그 목록만 본다(웹훅은 잠금 전에 읽은 목록 — 잠금 안에서 외부 호출 안 함). None 이면 단건 조회."""
    sale = next((x for x in (sales or []) if str(x.get("id")) == str(sale_id)), None)
    if sale is None and sales is None:
        try:
            sale = get_v8_sales_client(verse_id).get_sale(verse_id, sale_id)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[V8] get_sale failed :: {e}")
            return None
    if sale is None:
        return None
    return bool(sale.get("refundedAt")) or str(sale.get("status") or "").lower() == "refunded"


def _refund(sess, verse_id: str, sale_id: str, event_id: str, order_pk: Optional[int], reason: str,
            sales: Optional[list] = None) -> str:
    """V8 환불 — '환불 요청함'(REFUND_REQUESTED)을 먼저 커밋해 잠금을 풀고, 외부 호출은 트랜잭션 밖에서, 결과를 다시 기록한다.
    재처리(웹훅 재시도·운영 재처리)에서 같은 판매가 이미 환불돼 있으면(refundedAt) 다시 부르지 않고 REFUNDED 로 닫는다."""
    order = sess.get(V8Order, order_pk) if order_pk else None
    if order is not None and order.status == V8OrderStatus.REFUNDED:
        return "refunded"
    client = get_v8_sales_client(verse_id)  # 환경이 꺼져 있으면 상태를 바꾸기 전에 예외(재처리가 다시 시도할 수 있게)
    if _sale_refunded(verse_id, sale_id, sales):
        if order is not None:
            order.status = V8OrderStatus.REFUNDED
            order.msg = f"{reason} / already refunded on V8"
        sess.commit()
        return "refunded"
    if order is not None:
        order.status = V8OrderStatus.REFUND_REQUESTED
        order.msg = f"{reason} / refund requested"
    sess.commit()
    ok, msg = client.refund_sale(verse_id, sale_id)
    if not ok and _sale_refunded(verse_id, sale_id) is True:
        ok, msg = True, "already refunded"
    order = sess.get(V8Order, order_pk) if order_pk else None
    if order is not None:
        order.status = V8OrderStatus.REFUNDED if ok else V8OrderStatus.REFUND_FAILED
        order.msg = f"{reason} / refund {'ok' if ok else 'failed: ' + msg}"
    sess.commit()
    if ok:
        logger.warning(f"[V8_REFUNDED] verse={verse_id} sale={sale_id} event={event_id} :: {reason}")
        return "refunded"
    logger.error(f"[V8_REFUND_FAILED] verse={verse_id} sale={sale_id} event={event_id} :: {reason} :: {msg}")
    return "refund_failed"


def _finish(sess, event_id: str, result: str, order_pk: Optional[int] = None, sale_id: Optional[str] = None, status: int = 200, **extra):
    event = sess.scalar(select(V8Event).where(V8Event.event_id == event_id))
    event.result = result
    event.processed_at = _now()
    if order_pk is not None:
        event.order_id = order_pk
    if sale_id is not None and event.sale_id is None:
        event.sale_id = sale_id
    sess.commit()
    return JSONResponse(status_code=status, content={"result": result, **extra})


MATCHABLE = (V8OrderStatus.PENDING, V8OrderStatus.CANCELED, V8OrderStatus.EXPIRED)
#: IAP 상품이 아닌 V8 판매(같은 verse 상점에 IAP 동기화 밖 항목이 올라가 팔림) — 지급할 수도, 우리가 환불할 판매도 아니다.
#:   판매 하나에 이벤트 행 하나(웹훅이면 그 이벤트, 알림 미도착 스캔이면 `not-iap:<verse>:<sale>`)로 남겨 판매를 '쓴 판매'로
#:   만들고(다시 보지 않는다 — 로그도 한 번), health `nonIapSales` 로 보고한다. 운영자가 확인(`POST /non-iap-sales/{id}/ack`)하면
#:   result 가 `not_iap_sku_acked: <사유>` 로 바뀌어 빠진다(행과 sale_id 는 남는다).
NOT_IAP_SKU = "not_iap_sku"
NOT_IAP_SKU_ACKED = "not_iap_sku_acked"


def _is_iap_sku(sess, sku: str) -> bool:
    """V8 productId 가 IAP 상품 SKU(= Product.google_sku — V8 상점 동기화 규칙)인가. 꺼졌거나 기간이 끝난 상품도 IAP 상품이다
    (판매 뒤에 꺼졌을 수 있다 — 그런 판매는 예전대로 주문 대조·환불한다)."""
    return bool(sku) and sess.scalar(select(Product.id).where(Product.google_sku == sku).limit(1)) is not None
#: 예전 본문(purchaseId 없음)이 주문 없이 판매를 고를 때, 알림 시각보다 이만큼 넘게 뒤에 생긴 판매는 붙이지 않는다(시계 차 여유).
SALE_AFTER_EVENT_TOLERANCE_SECONDS = 120


def _client_reference(body: dict) -> Optional[str]:
    """본문의 `clientReference`(g2-sync 가 구매 요청의 값을 그대로 싣는다 — 1~128자 [A-Za-z0-9:_-]). 없거나 문자열이 아니면 None."""
    ref = body.get("clientReference")
    return ref if isinstance(ref, str) and ref else None


def _purchase_id(body: dict) -> Optional[str]:
    """본문의 `purchaseId`(V8 판매 id = VxShopPurchase id). 양의 정수(또는 숫자 문자열)만, 아니면 None(예전 알림).
    돌려주는 값은 본문 verseId 와 같은 환경의 저장 값이다(app/v8_env.py)."""
    raw = _raw_purchase_id(body)
    return scope_like(str(body.get("verseId") or ""), raw) if raw else None


def _raw_purchase_id(body: dict) -> Optional[str]:
    pid = body.get("purchaseId")
    if isinstance(pid, bool):
        return None
    if isinstance(pid, int) and pid > 0:
        return str(pid)
    if isinstance(pid, str) and pid.isdigit() and int(pid) > 0:
        return str(int(pid))
    return None


def _in_match_window(order: V8Order, event_ts: datetime) -> bool:
    created = _aware(order.created_at)
    window = timedelta(seconds=config.v8_order_match_seconds)
    return event_ts - window <= created <= event_ts + timedelta(seconds=60)


def _reference_order(sess, ref: Optional[str], verse_id: str, account: str, sku: str,
                     event_ts: datetime) -> tuple[Optional[V8Order], Optional[str]]:
    """참조값으로 주문을 찾는다 → (주문, 문제).
    - 참조값 없음·UUID 아님·주문 없음 → (None, None): 예전 (계정, 상품, 시간) 대조로.
    - 주문은 있는데 **계정**이 알림과 다름 → (None, "reference_mismatch"): 남의 주문 id — 지급하지 않는다(보류, 재처리가 환불).
    - 같은 계정인데 상품·verse 만 다름(게임이 다른 주문 id 를 넘김) → (None, None): 예전 대조로(그 계정의 맞는 주문을 찾는다).
    - 같은 계정·상품이지만 붙일 수 없는 상태(이미 다른 판매로 지급·환불 등)이거나 대조 시간 밖 → (None, None): 예전 대조로
      (거기서도 없으면 주문 없는 결제 → 환불 — 참조값 이전과 같은 결과)."""
    if not ref:
        return None, None
    try:
        o = sess.scalar(select(V8Order).where(V8Order.uuid == UUID(ref)))
    except ValueError:
        o = None
    if o is None:
        logger.warning(f"[V8_WEBHOOK] clientReference has no order, falling back :: ref={ref}")
        return None, None
    if o.v8_account != account:
        return None, "reference_mismatch"
    if o.sku != sku or o.verse_id.lower() != verse_id.lower():
        logger.warning(f"[V8_WEBHOOK] clientReference order is for another product/verse, falling back :: ref={ref}")
        return None, None
    if o.status not in MATCHABLE or not _in_match_window(o, event_ts):
        logger.warning(f"[V8_WEBHOOK] clientReference order not matchable ({o.status.name}), falling back :: ref={ref}")
        return None, None
    return o, None


def _match_order(sess, account: str, sku: str, event_ts: datetime, verse_id: Optional[str] = None) -> Optional[V8Order]:
    """참조값 없이 알림을 주문에 붙인다(예전 방식). 플레이어가 창을 닫아 취소했거나 조회로 만료가 찍혔어도, 서명 시각 창 안에 온
    결제는 같은 주문에 붙인다(돈은 이미 나갔다). PENDING 먼저, 그다음 오래된 것."""
    window = timedelta(seconds=config.v8_order_match_seconds)
    return sess.scalar(
        select(V8Order)
        .where(
            V8Order.v8_account == account,
            V8Order.sku == sku,
            V8Order.status.in_(MATCHABLE),
            V8Order.created_at >= event_ts - window,
            V8Order.created_at <= event_ts + timedelta(seconds=60),
            *([func.lower(V8Order.verse_id) == verse_id.lower()] if verse_id else []),
        )
        .order_by((V8Order.status != V8OrderStatus.PENDING).asc(), V8Order.created_at.asc())
        .limit(1)
    )


def _claim_delivery(sess, event_id: str, token: str) -> bool:
    """이 이벤트의 지급을 선점한다 — 조건부 UPDATE 의 rowcount 로(`v8_event.result = "delivering:<token>"`).

    같은 이벤트를 두 처리기(g2-sync 재시도·운영 재처리·정기 재처리)가 동시에 처리하면, 지급 경로의 영수증 단위 xact 잠금은
    영수증 INSERT 커밋에서 풀리고 발행 표시(`_mark_v8_publish`)는 그 뒤라, 두 번째가 같은 영수증을 이어 받아(resume) 마일리지
    이중 적립·시즌패스 지급+환불이 날 수 있었다. 그래서 `_request_product` 에 들어가기 **전에** 이벤트를 선점한다:
    - 처리 안 된 이벤트이고, 선점이 없거나 `V8_CLAIM_GRACE_SECONDS` 보다 오래된 경우에만 성공한다(처리기가 죽었으면 넘겨받는다).
    - 호출한 쪽이 커밋한다 — 새 이벤트는 주문 PAID 전환과 같은 커밋이다.
    - 선점한 처리기는 발행 직전(`purchase._check_v8_claim`)에 이벤트 행을 잠그고 선점이 아직 자기 것인지 다시 본다 → 유예가 지나
      넘겨받은 뒤에도 앞 처리기가 발행하지 않는다.
    - 끝(`_finish`)은 결과로 덮어쓰고, 일시 오류로 끝나면 `_release_claim` 이 자기 선점만 지운다."""
    from app.api.purchase import V8_CLAIM_GRACE_SECONDS, V8_CLAIM_PREFIX

    now = _now()
    t = V8Event.__table__
    return bool(sess.execute(
        t.update()
        .where(
            t.c.event_id == event_id,
            t.c.processed_at.is_(None),
            or_(t.c.result.is_(None), ~t.c.result.startswith(V8_CLAIM_PREFIX),
                t.c.updated_at < now - timedelta(seconds=V8_CLAIM_GRACE_SECONDS)),
        )
        .values(result=f"{V8_CLAIM_PREFIX}{token}", updated_at=now)
    ).rowcount)


def _renew_claim(sess, event_id: str, token: str) -> bool:
    """거절·환불을 쓰기 전 — 선점이 아직 내 것인지 행 잠금(조건부 UPDATE)으로 확인하고 유예를 새로 잡는다.

    지급 경로가 오래 걸려 유예가 지나면 다른 처리기가 넘겨받아 같은 영수증을 지급할 수 있다. 그 뒤 앞 처리기가 거절 경로로
    빠져 주문 FAILED·환불을 쓰면 지급과 환불이 둘 다 난다. 그래서 거절 쪽 쓰기도 이 확인을 지나야 한다. 호출한 쪽이 같은
    트랜잭션에서 쓰고 커밋하며, 그 커밋까지 행 잠금을 쥔다. 유예를 새로 잡으므로 뒤이은 환불 왕복 중에도 넘겨받지 못한다."""
    from app.api.purchase import V8_CLAIM_PREFIX

    t = V8Event.__table__
    return bool(sess.execute(
        t.update()
        .where(t.c.event_id == event_id, t.c.processed_at.is_(None), t.c.result == f"{V8_CLAIM_PREFIX}{token}")
        .values(updated_at=_now())
    ).rowcount)


def _claim_lost(sess, event_id: str, order_uuid: str, where: str) -> JSONResponse:
    """선점을 잃은 처리기 — 아무것도 쓰지 않고 503(넘겨받은 처리기가 이어 간다)."""
    sess.rollback()
    logger.warning(f"[V8_CLAIM_LOST] event={event_id} order={order_uuid} :: claim taken over before {where}, not writing")
    return JSONResponse(status_code=503, content={"result": "delivery_in_progress", "orderId": order_uuid})


def _release_claim(sess, event_id: str, token: str) -> None:
    """자기 선점만 지우고 커밋한다(다른 처리기가 넘겨받았으면 그대로). 실패해도 유예 뒤 넘겨받을 수 있어 삼킨다."""
    from app.api.purchase import V8_CLAIM_PREFIX

    t = V8Event.__table__
    try:
        sess.execute(t.update().where(t.c.event_id == event_id, t.c.result == f"{V8_CLAIM_PREFIX}{token}")
                     .values(result=None))
        sess.commit()
    except Exception as e:  # noqa: BLE001
        sess.rollback()
        logger.warning(f"[V8_WEBHOOK] claim release failed event={event_id} :: {type(e).__name__}")


def handle_webhook(raw: bytes, headers: dict, sess) -> JSONResponse:
    envs = [e for e in active_envs() if e.webhook_secret]
    if not envs:
        return JSONResponse(status_code=503, content={"result": "not_configured"})
    ts, sig, hdr_event = headers.get("x-v8-timestamp"), headers.get("x-v8-signature"), headers.get("x-v8-event-id")
    # 환경은 어느 비밀로 서명이 맞는지로만 정한다 — 본문의 verse 는 두 환경이 같다
    env = next((e for e in envs if verify_webhook_signature(e.webhook_secret, ts or "", sig or "", raw)), None)
    if env is None:
        # g2-sync 는 그 verse 의 외부 알림에 비밀이 없으면 서명 머리글을 아예 안 보낸다 — 비밀이 다른 것과 구분해 남긴다
        logger.error("[V8_WEBHOOK] bad signature" + ("" if sig else " (no signature header)"))
        return JSONResponse(status_code=401, content={"result": "bad_signature"})
    try:
        ts_i = int(ts)
    except (TypeError, ValueError):
        return JSONResponse(status_code=401, content={"result": "bad_timestamp"})
    if abs(time.time() - ts_i) > config.v8_webhook_tolerance_seconds:
        logger.error(f"[V8_WEBHOOK] timestamp out of tolerance: {ts_i}")
        return JSONResponse(status_code=401, content={"result": "stale_timestamp"})
    try:
        body = json.loads(raw)
    except ValueError:
        return JSONResponse(status_code=400, content={"result": "bad_json"})
    if str(body.get("eventId") or "") != (hdr_event or "") or not hdr_event:
        return JSONResponse(status_code=400, content={"result": "event_id_mismatch"})
    verse = str(body.get("verseId") or "")
    if split_scope(verse)[0] != DEFAULT:  # 밖에서 온 본문이 저장 값 모양으로 환경을 고르지 못하게
        logger.error(f"[V8_WEBHOOK] verse not allowed: {verse}")
        return JSONResponse(status_code=400, content={"result": "verse_not_allowed"})
    if env.name != DEFAULT:
        body = {**body, "eventId": env.scope(str(body["eventId"])), "verseId": env.scope(verse)}
    return process_event(sess, body)


def process_event(sess, body: dict) -> JSONResponse:
    """서명 확인을 마친 외부 전달 본문 하나를 처리한다. 운영 재처리(`/api/admin/v8/reprocess`)도 저장한 본문으로 이것을 부른다.
    본문의 verseId·eventId 는 저장 값이다(추가 환경이면 `develop:…`) — 환경은 verseId 로 안다(app/v8_env.py).
    같은 이벤트를 몇 번 불러도 결과는 한 번만 일어난다(eventId·판매 id 멱등, 주문 상태로 이어 감)."""
    event_id = str(body.get("eventId") or "")
    if body.get("eventType") != EVENT_TYPE:
        return JSONResponse(status_code=200, content={"result": "ignored_event_type"})
    verse_id = str(body.get("verseId") or "")
    env = env_of(verse_id)
    if env is None or not env.allowed_planets(split_scope(verse_id)[1]):
        logger.error(f"[V8_WEBHOOK] verse not allowed: {verse_id}")
        return JSONResponse(status_code=400, content={"result": "verse_not_allowed"})
    account = str(body.get("account") or "").lower()
    sku = str(body.get("productId") or "")
    stage = str(body.get("stage") or "").upper()
    if not event_id or not ADDR_RE.match(account) or not sku or not stage:
        return JSONResponse(status_code=400, content={"result": "bad_body"})
    try:
        event_ts = datetime.fromtimestamp(int(body.get("timestamp")), tz=timezone.utc)
    except (TypeError, ValueError):
        event_ts = _now()
    stage_ok = stage in {x.upper() for x in env.allowed_stages}
    match_window = timedelta(seconds=config.v8_order_match_seconds)

    # ① 외부 호출(판매 조회)은 잠금·트랜잭션을 쥐기 전에 — 느린 V8 응답이 DB 커넥션·잠금을 붙잡지 않게. 결과는 끝까지 재사용.
    sales: list = []
    if stage_ok:
        prior = sess.scalar(select(V8Order).where(V8Order.event_id == event_id))
        prior_event = sess.scalar(select(V8Event).where(V8Event.event_id == event_id))
        not_before = event_ts - match_window - timedelta(seconds=60)
        if prior is not None:
            not_before = min(not_before, _aware(prior.created_at) - timedelta(seconds=60))
        # 재시도에서 이미 붙인 판매(주문 또는 주문 없는 환불) — 목록에 없으면 단건 확인
        known_sale = (prior.sale_id if prior is not None else None) or (prior_event.sale_id if prior_event is not None else None)
        sess.commit()  # 판매 조회(외부 왕복) 동안 커넥션·트랜잭션을 쥐지 않는다
        try:
            client = get_v8_sales_client(verse_id)
            sales = client.list_sales(verse_id, not_before)
            if known_sale and not any(str(x.get("id")) == known_sale for x in sales):
                one = client.get_sale(verse_id, known_sale)
                if one:
                    sales = sales + [one]
        except Exception as e:  # noqa: BLE001 — 일시 오류: V8 이 재시도
            logger.error(f"[V8_WEBHOOK] sales lookup failed :: {e}")
            sess.rollback()
            return JSONResponse(status_code=503, content={"result": "sales_lookup_failed"})

    # ② 같은 (계정, 상품) 알림은 직렬화 → 같은 이벤트는 한 번만
    sess.execute(text("SET LOCAL lock_timeout = '10s'"))
    sess.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"v8acct:{account}:{sku}"})
    sess.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"v8evt:{event_id}"})
    event = sess.scalar(select(V8Event).where(V8Event.event_id == event_id))
    if event and event.processed_at:
        return JSONResponse(status_code=200, content={"result": event.result, "duplicate": True})
    if not event:
        event = V8Event(event_id=event_id, verse_id=verse_id, payload=body)
        sess.add(event)
        sess.flush()
    if not stage_ok:
        return _finish(sess, event_id, "stage_ignored")

    # ③ 재시도면 이 이벤트로 이미 붙인 주문을 그대로 이어 간다
    order = sess.scalar(select(V8Order).where(V8Order.event_id == event_id))
    if order is not None:
        st = order.status
        if st == V8OrderStatus.DELIVERED:
            return _finish(sess, event_id, "delivered", order.id, order.sale_id, orderId=str(order.uuid))
        if st == V8OrderStatus.NEEDS_REVIEW:
            # 워커가 그사이 지급했으면(tx_status) 여기서 닫는다. 아니면 그대로(재발행·확정은 운영 재처리)
            r = sess.get(Receipt, order.receipt_id) if order.receipt_id else None
            if r is not None and r.tx_status is not None and _close_delivered(sess, order, r):
                return _finish(sess, event_id, "delivered", order.id, order.sale_id, orderId=str(order.uuid))
            return _finish(sess, event_id, "needs_review", order.id, order.sale_id, orderId=str(order.uuid))
        if st in (V8OrderStatus.REFUND_REQUESTED, V8OrderStatus.FAILED, V8OrderStatus.REFUND_FAILED, V8OrderStatus.REFUNDED):
            result = _refund(sess, verse_id, order.sale_id, event_id, order.id, order.msg or "rejected", sales)
            return _finish(sess, event_id, f"rejected_{result}", order.id, order.sale_id, orderId=str(order.uuid))
        sale_id = order.sale_id
        if not any(str(x.get("id")) == sale_id for x in sales):
            sess.commit()
            return JSONResponse(status_code=503, content={"result": "sale_not_visible", "orderId": str(order.uuid)})
    elif event.sale_id:
        # 주문 없는 결제로 환불 중 멈췄던 이벤트 — 같은 판매로 환불만 마무리(refundedAt 이면 다시 안 부름)
        result = _refund(sess, verse_id, event.sale_id, event_id, None, "no matching order", sales)
        return _finish(sess, event_id, f"no_order_{result}", saleId=event.sale_id)
    else:
        ref = _client_reference(body)
        purchase_id = _purchase_id(body)
        if not _is_iap_sku(sess, sku):
            # IAP 상품이 아닌 판매 — 이 IAP 가 지급하거나 환불할 판매가 아니다. 판매 id 가 있으면 이벤트에 남겨 알림 미도착 스캔이
            #   다시 보지 않게 하고, 보고만 한다(health nonIapSales). 200 — V8 재시도 불필요
            if purchase_id and _used_sale_ids(sess, verse_id, [purchase_id]):
                # 알림 미도착 스캔이 먼저 남겼다(`not-iap:` 행) — 같은 판매를 두 번 보고하지 않는다
                logger.warning(f"[V8_NOT_IAP_SKU] sale already recorded :: event={event_id} sale={purchase_id} sku={sku}")
                return _finish(sess, event_id, "sale_already_handled", saleId=purchase_id)
            hold = purchase_id or None
            logger.error(f"[V8_NOT_IAP_SKU] event={event_id} sale={purchase_id} sku={sku} account={account} :: "
                         "not an IAP product, not delivering or refunding")
            return _finish(sess, event_id, NOT_IAP_SKU, sale_id=hold, **({"saleId": purchase_id} if purchase_id else {}))
        order, problem = _reference_order(sess, ref, verse_id, account, sku, event_ts)
        if problem:
            # 참조 주문이 이 결제(계정·상품·verse)의 것이 아니다 — 게임 버그거나 남의 주문 id. 지급도 환불도 하지 않고 운영 확인.
            # 참조 주문은 건드리지 않는다(그 주인의 결제가 따로 올 수 있다). 판매는 이벤트에 남겨 다른 주문·orphan 환불이 쓰지 않게.
            hold = purchase_id if purchase_id and not _used_sale_ids(sess, verse_id, [purchase_id]) else None
            logger.error(f"[V8_NEEDS_REVIEW] event={event_id} sale={purchase_id} :: {problem} ref={ref} "
                         f"account={account} sku={sku}")
            return _finish(sess, event_id, "needs_review", sale_id=hold, reason=problem, clientReference=ref,
                           **({"saleId": purchase_id} if purchase_id else {}))
        if order is None:
            order = _match_order(sess, account, sku, event_ts, verse_id)
        not_before = _aware(order.created_at) if order is not None else event_ts - match_window
        pool = [x for x in sales if sale_wallet(x) == account and sale_product(x) == sku]
        if purchase_id:
            # 판매 재확인: 알림이 가리키는 판매만(같은 계정·상품의 다른 판매를 이 알림이 가져가지 않게)
            pool = [x for x in pool if str(x.get("id")) == purchase_id]
        used = _used_sale_ids(sess, verse_id, [str(x.get("id")) for x in pool])
        if purchase_id and purchase_id in used:
            # 이 판매는 다른 경로(재처리의 알림 미도착 지급·환불 등)가 이미 처리했다 — 늦게 온 알림. 아무것도 하지 않고 닫는다
            logger.warning(f"[V8_WEBHOOK] sale already handled elsewhere :: event={event_id} sale={purchase_id}")
            return _finish(sess, event_id, "sale_already_handled", saleId=purchase_id)
        cands = find_candidate_sales(pool, account=account, sku=sku, stage=stage, not_before=not_before, used_sale_ids=used)
        if cands and order is None and not purchase_id:
            # 예전 본문(purchaseId 없음)이 주문도 못 찾았다. 본문 timestamp 는 g2-sync 가 판매와 같은 트랜잭션에서 찍으므로
            # 그보다 한참 뒤에 생긴 판매는 이 알림의 판매일 수 없다(이 알림의 판매는 이미 다른 경로로 처리돼 목록에서 빠졌고,
            # 남은 것은 같은 계정·상품의 나중 결제). 붙이면 그 결제를 '주문 없는 결제'로 환불해 버린다 → 붙이지 않고 미룬다
            # (503 — 재처리가 다시 보고, 남으면 health unprocessedEvents → 운영 확인·/events/{id}/close).
            latest = event_ts + timedelta(seconds=SALE_AFTER_EVENT_TOLERANCE_SECONDS)
            if _v8_dt(cands[0].get("createdAt")) > latest:
                logger.warning(f"[V8_WEBHOOK] old-body event has only later sales, not attaching :: event={event_id} "
                               f"sale={cands[0].get('id')}")
                sess.commit()
                return JSONResponse(status_code=503, content={"result": "sale_after_event"})
        if not cands:
            sess.commit()
            return JSONResponse(status_code=503, content={"result": "sale_not_visible", **({"orderId": str(order.uuid)} if order else {})})
        sale_id = str(cands[0]["id"])
        if order is None:
            # 주문 없는 결제(V8 판매 창 직접 구매·대조 시간 초과) — 지급 대상 불명 → 환불. 환불한 판매는 이벤트에 남겨 다시 쓰지 않는다
            event.sale_id = sale_id
            result = _refund(sess, verse_id, sale_id, event_id, None, "no matching order", sales)
            return _finish(sess, event_id, f"no_order_{result}", sale_id=sale_id, saleId=sale_id)
        order.status = V8OrderStatus.PAID
        order.sale_id = sale_id
        order.event_id = event_id
        event.order_id = order.id
        event.sale_id = sale_id

    # ④ 지급 선점 — 새 이벤트는 위 PAID 전환과 같은 커밋, 재시도는 여기서. 다른 처리기가 처리 중이면 503(V8·재처리가 다시 온다)
    order_pk = order.id
    order_uuid = str(order.uuid)
    claim_token = uuid4().hex
    if not _claim_delivery(sess, event_id, claim_token):
        sess.rollback()
        logger.warning(f"[V8_WEBHOOK] delivery in progress by another handler :: event={event_id} order={order_uuid}")
        return JSONResponse(status_code=503, content={"result": "delivery_in_progress", "orderId": order_uuid})
    sess.commit()  # 잠금을 푼다 — 아래 지급은 영수증 단위 잠금을 따로 쥔다
    receipt_schema = ReceiptSchema(
        data={
            "Store": "V8Payment",
            "orderId": receipt_order_id(verse_id, sale_id),
            "productId": order.product_id,
            "saleId": sale_id,
            "verseId": verse_id,
            "v8Account": account,
            "eventId": event_id,
            "v8OrderId": order_uuid,
            "priceVx": order.price_vx,
            "purchaseTime": int(event_ts.timestamp()),
            "stage": stage,
        },
        store=config.v8_store,
        agentAddress=order.agent_addr,
        avatarAddress=order.avatar_addr,
        planetId=order.planet_id,
    )
    from app.api.purchase import (  # 순환 임포트 회피
        V8_DELIVERY_SESSION_KEY, V8Delivery, V8DeliveryInProgress, V8NeedsReview, _request_product, v8_publish_attempted,
    )

    order_key = receipt_schema.data["orderId"]
    delivery = V8Delivery(verse_id=verse_id, sale_id=sale_id, v8_account=account,
                          expected_amount_vx=int(order.price_vx or 0), sales=sales,
                          event_id=event_id, claim_token=claim_token)
    try:
        try:
            receipt = _request_product(receipt_schema, x_iap_packagename=PackageName.NINE_CHRONICLES_V8, sess=sess, v8=delivery)
        finally:
            sess.info.pop(V8_DELIVERY_SESSION_KEY, None)
    except V8DeliveryInProgress as e:
        sess.rollback()
        _release_claim(sess, event_id, claim_token)
        logger.warning(f"[V8_WEBHOOK] delivery in progress :: {e}")
        return JSONResponse(status_code=503, content={"result": "delivery_in_progress", "orderId": order_uuid})
    except V8NeedsReview as e:
        sess.rollback()
        order = sess.get(V8Order, order_pk)
        if order.status == V8OrderStatus.PAID:
            order.status = V8OrderStatus.NEEDS_REVIEW
            order.msg = str(e)
        receipt = sess.scalar(select(Receipt).where(Receipt.store.in_((Store.V8, Store.V8_TEST)), Receipt.order_id == order_key))
        if receipt is not None:
            order.receipt_id = receipt.id
        return _finish(sess, event_id, "needs_review", order_pk, sale_id, orderId=order_uuid)
    except ValueError as e:
        # 지급 거절(한도·기간·레벨·금액/상품 불일치 등) — 영수증은 그 상태로 커밋돼 있다. 결제는 됐으니 VX 를 돌려준다.
        sess.rollback()
        if not _renew_claim(sess, event_id, claim_token):
            return _claim_lost(sess, event_id, order_uuid, "reject/refund")
        receipt = sess.scalar(select(Receipt).where(Receipt.store.in_((Store.V8, Store.V8_TEST)), Receipt.order_id == order_key))
        order = sess.get(V8Order, order_pk)
        if receipt is not None:
            order.receipt_id = receipt.id
        if v8_publish_attempted(receipt):
            # 이 영수증으로 지급 발행을 시도한 적이 있다(발행 예외 뒤 재검증 거절 등) — 지급됐을 수 있으니 환불 금지
            order.status = V8OrderStatus.NEEDS_REVIEW
            order.msg = f"rejected after publish attempt: {e}"
            logger.error(f"[V8_NEEDS_REVIEW] order={order_uuid} sale={sale_id} :: rejected after publish attempt :: {e}")
            return _finish(sess, event_id, "needs_review", order_pk, sale_id, orderId=order_uuid)
        order.status = V8OrderStatus.FAILED
        order.msg = f"rejected: {e}"
        sess.commit()
        result = _refund(sess, verse_id, sale_id, event_id, order_pk, f"rejected: {e}", sales)
        return _finish(sess, event_id, f"rejected_{result}", order_pk, sale_id, orderId=order_uuid, saleId=sale_id)
    except Exception as e:  # noqa: BLE001 — 일시 오류(브로커 등): 주문은 PAID·event_id 로 남아 재시도 때 이어 간다
        sess.rollback()
        order = sess.get(V8Order, order_pk)
        order.msg = f"delivery error, will retry: {e}"
        sess.commit()
        _release_claim(sess, event_id, claim_token)  # 재시도가 유예를 기다리지 않게
        logger.error(f"[V8_WEBHOOK] delivery error :: {e}")
        return JSONResponse(status_code=503, content={"result": "delivery_error", "orderId": order_uuid})

    order = sess.get(V8Order, order_pk)
    order.receipt_id = receipt.id
    if receipt.status == ReceiptStatus.VALID and receipt.tx_status is None and receipt.msg:
        # 시즌패스 지급 불확실(5xx·연결 끊김 — 다른 스토어처럼 VALID+msg). 환불하지 않고, 지급으로 단정하지도 않는다 → 운영 확인
        order.status = V8OrderStatus.NEEDS_REVIEW
        order.msg = f"grant uncertain: {receipt.msg}"
        logger.error(f"[V8_NEEDS_REVIEW] order={order_uuid} sale={sale_id} receipt={receipt.uuid} grant uncertain :: {receipt.msg}")
        return _finish(sess, event_id, "needs_review", order_pk, sale_id, orderId=order_uuid)
    if receipt.status == ReceiptStatus.VALID or receipt.tx_status is not None:
        order.status = V8OrderStatus.DELIVERED
        order.msg = None
        logger.info(f"[V8_DELIVERED] order={order_uuid} sale={sale_id} receipt={receipt.uuid}")
        return _finish(sess, event_id, "delivered", order_pk, sale_id, orderId=order_uuid, receiptUuid=str(receipt.uuid))
    # 같은 판매의 이전 영수증이 거절 상태(한도 초과 등 — 전부 지급 앞에서 정해짐)로 돌아온 경우 — 지급 없음 → 환불
    if v8_publish_attempted(receipt):
        order.status = V8OrderStatus.NEEDS_REVIEW
        order.msg = f"receipt status {receipt.status.name} after publish attempt"
        return _finish(sess, event_id, "needs_review", order_pk, sale_id, orderId=order_uuid)
    if not _renew_claim(sess, event_id, claim_token):
        return _claim_lost(sess, event_id, order_uuid, "reject/refund")
    order.status = V8OrderStatus.FAILED
    order.msg = f"receipt status {receipt.status.name}"
    sess.commit()
    result = _refund(sess, verse_id, sale_id, event_id, order_pk, f"receipt status {receipt.status.name}", sales)
    return _finish(sess, event_id, f"rejected_{result}", order_pk, sale_id, orderId=order_uuid, saleId=sale_id)


def _close_delivered(sess, order: V8Order, receipt: Receipt) -> bool:
    """NEEDS_REVIEW 였던 주문을 지급 완료로 닫는다(워커 tx 가 생겼다). 영수증이 아직 VALID 가 아니면(발행 뒤 마일리지·커밋 전에
    멈춤, 발행 뒤 재검증 거절) VALID 로 올리고 그때 빠진 마일리지를 더한다 — VALID 와 마일리지는 정상 흐름에서 같은 커밋이다.
    웹훅 재전달과 운영 재처리가 동시에 닫을 수 있으니 주문·영수증 행을 잠그고 다시 읽은 뒤 판정한다(마일리지 이중 적립 방지)."""
    from app.utils import upsert_mileage

    order = sess.scalar(select(V8Order).where(V8Order.id == order.id).with_for_update().execution_options(populate_existing=True))
    receipt = sess.scalar(select(Receipt).where(Receipt.id == receipt.id).with_for_update().execution_options(populate_existing=True))
    if order.status != V8OrderStatus.NEEDS_REVIEW or receipt.tx_status is None:
        sess.commit()
        return order.status == V8OrderStatus.DELIVERED
    if receipt.status != ReceiptStatus.VALID:
        product = sess.get(Product, receipt.product_id)
        receipt.status = ReceiptStatus.VALID
        receipt.msg = None
        if product is not None:
            upsert_mileage(sess, product, receipt)
        sess.add(receipt)
    order.status = V8OrderStatus.DELIVERED
    order.msg = "delivered (closed from needs_review)"
    order.receipt_id = receipt.id
    if order.event_id:
        ev = sess.scalar(select(V8Event).where(V8Event.event_id == order.event_id))
        if ev is not None:
            ev.result = "delivered"
            ev.processed_at = ev.processed_at or _now()
    sess.commit()
    logger.warning(f"[V8_DELIVERED] order={order.uuid} receipt={receipt.uuid} closed from needs_review")
    return True


V8_REPUBLISH_COUNT = "v8RepublishCount"
V8_REPUBLISH_LIMIT = 5
ORPHAN_LOCK_TIMEOUT = "10s"


def _settle_needs_review(sess, order: V8Order, dry_run: bool) -> dict:
    """운영 재처리의 NEEDS_REVIEW 처리 — 절대 환불하지 않는다.
    - 영수증에 tx_status 가 있으면(워커가 지급) → DELIVERED 로 닫고 VALID·마일리지 마무리
    - 없으면 발행 표시 뒤 유예(V8_PUBLISH_GRACE_SECONDS)가 지났을 때 같은 uuid 로 다시 발행(워커 행 잠금이 tx 를 하나로).
      표시 시각을 새로 찍어 재처리마다 연달아 발행하지 않는다. 다음 재처리(또는 웹훅 재전달)가 tx 를 보고 닫는다.
    - 재발행은 영수증이 지급 전 상태(INIT·VALIDATION_REQUEST)일 때만. 거절 상태(INVALID·TIME_LIMIT·PURCHASE_LIMIT_EXCEED 등 —
      발행 시도 뒤 재검증이 거절, 예: V8 쪽에서 판매가 환불됨)는 다시 발행하면 돌려준 판매에 지급하게 되므로 보고만.
    - 재발행 횟수는 영수증 data 에 세고 V8_REPUBLISH_LIMIT 회를 넘으면 사람 확인.
    - 시즌패스 상품(tx 가 안 생김)·영수증 없음 → 사람 확인(보고만)."""
    import app.api.purchase as purchase_mod
    from shared.models.product import is_season_pass_product
    from shared.schemas.message import SendProductMessage

    out = {"action": "settle_needs_review", "orderId": str(order.uuid)}
    receipt = sess.get(Receipt, order.receipt_id) if order.receipt_id else None
    if receipt is None:
        return {**out, "result": "manual_no_receipt"}
    if receipt.tx_status is not None:
        out["plan"] = "close_delivered"
        if not dry_run:
            out["result"] = "delivered" if _close_delivered(sess, order, receipt) else "skipped_changed"
        return out
    product = sess.get(Product, receipt.product_id)
    if product is None or is_season_pass_product(product):
        return {**out, "result": "manual_season_pass"}
    if receipt.status not in (ReceiptStatus.INIT, ReceiptStatus.VALIDATION_REQUEST):
        return {**out, "result": "manual_rejected_after_publish", "receiptStatus": receipt.status.name}
    count = int((receipt.data or {}).get(V8_REPUBLISH_COUNT) or 0)
    if count >= V8_REPUBLISH_LIMIT:
        return {**out, "result": "manual_republish_limit", "republished": count}
    marked = (receipt.data or {}).get(purchase_mod.V8_PUBLISH_MARK)
    age = time.time() - float(marked) if marked else None
    if age is not None and age < purchase_mod.V8_PUBLISH_GRACE_SECONDS:
        return {**out, "result": "waiting"}
    out["plan"] = "republish"
    if not dry_run:
        receipt.data = {**(receipt.data or {}), V8_REPUBLISH_COUNT: count + 1}
        purchase_mod._mark_v8_publish(sess, receipt)
        sess.commit()
        try:
            purchase_mod.send_to_worker("iap.send_product", SendProductMessage(uuid=str(receipt.uuid)).model_dump())
            out["result"] = "republished"
        except Exception as e:  # noqa: BLE001
            purchase_mod._mark_v8_publish_raised(sess, receipt)
            sess.commit()
            out["result"] = f"republish_failed: {e}"
    return out


# ─────────────────────────────────────────────────────────── 운영(관리자 인증)

admin_router = APIRouter(prefix="/admin/v8", tags=["Admin"], dependencies=[Depends(verify_token)])
ORPHAN_EVENT_TYPE = "v8.orphan_refund"


def _stale(minutes: int) -> datetime:
    return _now() - timedelta(minutes=minutes)


def _orderless_refund_failed(sess):
    """주문 없는 결제(또는 orphan 판매) 환불이 실패한 이벤트 — 주문 쪽 REFUND_FAILED 와 따로 봐야 한다."""
    return select(V8Event).where(V8Event.order_id.is_(None), V8Event.result.like("%refund_failed"), V8Event.sale_id.isnot(None))


@admin_router.get("/health")
def v8_health(stale_minutes: int = 15, limit: int = 50, reprocess_stale_minutes: int = 30, sess=Depends(session)):
    """경보용 조회(정기 작업이 부른다). 0 이 아니면 운영 확인:
    - 정기 재처리(워커 beat iap.v8_reprocess, 10분)가 `reprocess_stale_minutes` 넘게 끝까지 돈 적이 없음(reprocess.stale —
      한 번도 안 돌았어도 stale). V8 이 설정된 배포(웹훅 비밀·verse)에서만 경보
    - 오래된 PAID(지급 중 멈춤)·REFUND_REQUESTED·FAILED(환불 대기) 주문, REFUND_FAILED, NEEDS_REVIEW 주문
    - 주문 없는 결제의 환불 실패 이벤트
    - 참조값(clientReference)이 다른 계정의 주문을 가리켜 보류한 결제 이벤트(needsReviewEvents — 정기 재처리가 `refund_held` 로
      환불하면 빠진다. 환불을 선점한 채 멈춘 것(held_refunding)도 여기 보인다)
    - 처리 안 된(processed_at NULL) 오래된 이벤트 — g2-sync 재시도(약 7.5분)가 끝났는데 남은 것
    - deliveredElsewhere: 마지막 정기 재처리에서, V8 이 알림 전달에 성공(2xx)했다는데 이 IAP 엔 그 알림·주문·영수증이 없어
      자동 지급·환불을 건너뛴 판매. 정상 구성(verse 하나에 IAP 하나)에선 나올 수 없다 — 같은 verse 를 받는 다른 IAP 배포나
      DB 되돌림을 확인한다. 판매가 스캔 범위(orphan_hours)에 있는 동안 남는다
    - nonIapSales: IAP 상품(Product.google_sku)이 아닌 V8 판매 — 지급도 환불도 하지 않았다. 같은 verse 상점에 IAP 동기화 밖
      항목이 올라가 팔린 것이다(사람이 V8 상점에서 직접 만든 항목 등). 웹훅이나 알림 미도착 스캔이 남긴 이벤트 행 중 운영자가
      아직 확인하지 않은 것(시간 창 없음). 판매를 확인해 V8 상점에서 그 항목을 끄고 구매자 처리를 정한 뒤
      `POST /non-iap-sales/{eventId}/ack` 로 내린다
    - envs: 추가 V8 환경(develop)이 켜져 있을 때만 — 마지막 정기 재처리의 판매 조회 실패 여부와 소유자 토큰 만료 시각. 위 목록의
      그 환경 것은 verse·판매·이벤트 id 가 `develop:` 으로 시작한다
    """
    cutoff = _stale(stale_minutes)

    def orders(statuses, old_only=True):
        q = select(V8Order).where(V8Order.status.in_(statuses))
        if old_only:
            q = q.where(V8Order.updated_at < cutoff)
        rows = sess.scalars(q.order_by(V8Order.updated_at).limit(limit)).all()
        return [{"orderId": str(o.uuid), "status": o.status.name, "sku": o.sku, "saleId": o.sale_id, "msg": o.msg,
                 "updatedAt": o.updated_at.isoformat() if o.updated_at else None} for o in rows]

    stuck = orders((V8OrderStatus.PAID, V8OrderStatus.REFUND_REQUESTED, V8OrderStatus.FAILED))
    refund_failed = orders((V8OrderStatus.REFUND_FAILED,), old_only=False)
    needs_review = orders((V8OrderStatus.NEEDS_REVIEW,), old_only=False)
    ev_fail = [{"eventId": e.event_id, "saleId": e.sale_id, "result": e.result}
               for e in sess.scalars(_orderless_refund_failed(sess).limit(limit)).all()]
    # 참조값이 다른 계정의 주문을 가리켜 보류한 결제 — 지급은 안 했다. 정기 재처리가 판매를 환불(refund_held → held_refunded)하면
    #   빠진다. 환불을 선점한 채 멈춘 것(held_refunding)도 여기 남는다
    ev_review = [{"eventId": e.event_id, "saleId": e.sale_id, "clientReference": (e.payload or {}).get("clientReference"),
                  "account": (e.payload or {}).get("account"), "productId": (e.payload or {}).get("productId")}
                 for e in sess.scalars(select(V8Event).where(V8Event.order_id.is_(None),
                                                             V8Event.result.in_((HELD_RESULT, HELD_REFUNDING)))
                                       .order_by(V8Event.created_at).limit(limit)).all()]
    events = sess.scalars(
        select(V8Event).where(V8Event.processed_at.is_(None), V8Event.created_at < cutoff).order_by(V8Event.created_at).limit(limit)
    ).all()
    ev = [{"eventId": e.event_id, "saleId": e.sale_id, "createdAt": e.created_at.isoformat() if e.created_at else None} for e in events]
    hb = sess.scalar(select(V8Event).where(V8Event.event_id == HEARTBEAT_EVENT_ID))
    last = _aware(hb.processed_at) if hb is not None and hb.processed_at else None
    reprocess = {
        "lastSuccessAt": last.isoformat() if last else None,
        "lastSummary": (hb.payload or {}).get("summary") if hb is not None else None,
        "stale": _v8_configured() and (last is None or _now() - last > timedelta(minutes=reprocess_stale_minutes)),
    }
    # 마지막 정기 재처리가 본, 다른 곳으로 알림이 전달됐는데 이 IAP 엔 기록이 없는 판매(_delivered_elsewhere) — 자동 지급·환불 안 함
    elsewhere = list(((hb.payload or {}).get("deliveredElsewhere") or []) if hb is not None else [])[:limit]
    non_iap = [{"eventId": e.event_id, "verse": e.verse_id, "saleId": e.sale_id or (e.payload or {}).get("purchaseId"),
                "productId": (e.payload or {}).get("productId"), "account": (e.payload or {}).get("account"),
                "createdAt": e.created_at.isoformat() if e.created_at else None}
               for e in sess.scalars(select(V8Event).where(V8Event.result == NOT_IAP_SKU)
                                     .order_by(V8Event.created_at).limit(limit)).all()]
    failed_envs = ((hb.payload or {}).get("failedEnvs") or []) if hb is not None else []
    envs = {e.name: {"salesScanFailed": e.name in failed_envs, "ownerTokenExpiresAt": owner_token_expires_at(e)}
            for e in active_envs() if e.name != DEFAULT}
    return {
        "ok": not (stuck or refund_failed or needs_review or ev_fail or ev_review or ev or elsewhere or non_iap
                   or reprocess["stale"] or any(e["salesScanFailed"] for e in envs.values())),
        "stuckOrders": stuck, "refundFailed": refund_failed, "refundFailedEvents": ev_fail,
        "needsReview": needs_review, "needsReviewEvents": ev_review, "unprocessedEvents": ev,
        "deliveredElsewhere": elsewhere, "nonIapSales": non_iap, "reprocess": reprocess,
        **({"envs": envs} if envs else {}),
    }


#: 정기 재처리 마지막 성공 기록 — 스키마 변경 없이 v8_event 한 행에 둔다(processed_at = 마지막 성공 시각, payload.summary).
#:   sale_id·order_id 가 없고 result 가 다른 값이라 이벤트 재처리·환불 재시도·보류·판매 사용 판정 어디에도 안 걸린다.
HEARTBEAT_EVENT_ID = "v8:reprocess:heartbeat"
HEARTBEAT_RESULT = "reprocess_heartbeat"


def _v8_configured() -> bool:
    """V8 결제가 설정된 배포인가(웹훅 비밀 + verse). 결제 스위치(API_V8_PAYMENT_ENABLED)와 무관 — 스위치는 새 주문만 막는다."""
    return any(e.webhook_secret and e.verses for e in active_envs())


def _record_heartbeat(sess, summary: dict, delivered_elsewhere: Optional[list] = None,
                      failed_envs: Optional[list] = None) -> None:
    sess.rollback()
    hb = sess.scalar(select(V8Event).where(V8Event.event_id == HEARTBEAT_EVENT_ID))
    if hb is None:
        hb = V8Event(event_id=HEARTBEAT_EVENT_ID, verse_id="*", payload={}, result=HEARTBEAT_RESULT)
        sess.add(hb)
    hb.payload = {"summary": summary, "deliveredElsewhere": delivered_elsewhere or [],
                  **({"failedEnvs": failed_envs} if failed_envs else {})}
    hb.processed_at = _now()
    try:
        sess.commit()
    except Exception as e:  # noqa: BLE001 — 동시 첫 기록(유일 제약) 등. 다음 실행이 다시 쓴다
        sess.rollback()
        logger.warning(f"[V8_REPROCESS] heartbeat write failed :: {type(e).__name__}")


def _refund_orphan_event(sess, e: V8Event) -> str:
    result = _refund(sess, e.verse_id, e.sale_id, e.event_id, None, "orphan sale (no order/event)")
    _finish(sess, e.event_id, f"orphan_{result}")
    return result


#: 알림 미도착 지급을 시작하기까지 기다리는 시간 — g2-sync 재시도(30초×2ⁿ, maxRetry 5 ≈ 7.5분)가 끝난 뒤.
#   그 전엔 진짜 알림이 아직 올 수 있다(와도 같은 (계정, 상품) 잠금·판매 id 유일로 한 번만 처리되지만 굳이 겹치지 않게).
ORPHAN_DELIVER_GRACE_SECONDS = 600
ORPHAN_DELIVER_EVENT_PREFIX = "orphan-deliver"
HELD_RESULT = "needs_review"  # 참조값이 다른 계정의 주문을 가리켜 보류한 결제(이벤트 result, order_id 없음)
HELD_REFUNDING = "held_refunding"  # 보류 결제 환불을 선점함(재처리) — 오래 남으면 다시 선점


DELIVERED_ELSEWHERE = "delivered_elsewhere"


def _delivered_elsewhere(sess, verse: str, sale: dict) -> Optional[str]:
    """이 IAP 에 흔적이 없는 판매인데 V8 은 알림 전달에 성공(2xx)했다고 하는가 → 그 전달의 eventId(없으면 "") 또는 None.

    정상 구성(verse 하나에 IAP 하나)에선 나올 수 없는 조합이다: 우리 웹훅이 2xx 를 돌려줬다면 그 eventId 의 이벤트 행이 있다.
    그런데도 없다면 같은 verse 를 `API_V8_VERSES` 에 둔 다른 IAP 배포(인터널 등)가 알림을 받아 지급했거나, 이 IAP DB 를 되돌린
    것이다. 그런 판매를 '알림 미도착'으로 보고 자동 지급·환불하면 이중 지급이나 지급+환불이 된다 → 재처리는 건너뛰고 보고만 한다.
    - 전달 기록(externalDelivery)이 없거나 dict 가 아니거나 성공이 아니면(FAILED·EXHAUSTED 등) None — 예전 동작 그대로.
    - 성공했어도 그 전달의 eventId 로 이벤트 행이 이 DB 에 있으면 None — 우리가 받은 알림이다(예: 판매를 안 잡고 풀어 둔 보류
      `held_released` — 판매 처리는 재처리 몫)."""
    d = sale.get("externalDelivery")
    if not isinstance(d, dict):
        return None
    try:
        http_ok = 200 <= int(d.get("httpStatus")) < 300
    except (TypeError, ValueError):
        http_ok = False
    if str(d.get("status") or "").upper() != "SUCCESS" and not http_ok:
        return None
    payload = d.get("requestPayload")
    eid = payload.get("eventId") if isinstance(payload, dict) else None
    eid = scope_like(verse, eid) if isinstance(eid, str) and eid else ""
    if eid and sess.scalar(select(V8Event.id).where(V8Event.event_id == eid)) is not None:
        return None
    return eid


def _orphan_order(sess, verse: str, sale: dict) -> tuple[Optional[V8Order], Optional[str]]:
    """알림이 끝내 안 온 판매에 붙일 주문 → (주문, 못 붙이는 이유). 참조값 주문이 우선(다른 계정의 주문이면 붙이지 않음).
    참조값이 없으면 같은 verse·계정·상품의 대조 창 안 주문(PENDING·EXPIRED·CANCELED)이 **하나뿐일 때만** 붙인다 —
    재처리는 일부러 늦게 돌아서, 후보가 둘 이상이면(그사이 새 주문을 만들고 또 결제) 엉뚱한 아바타에 붙을 수 있다 → 환불."""
    created = _v8_dt(sale.get("createdAt"))
    if created is None:
        return None, "no_sale_time"
    account, sku = sale_wallet(sale), sale_product(sale)
    ref = sale_client_reference(sale)
    order, problem = _reference_order(sess, ref, verse, account, sku, created)
    if problem:
        return None, problem
    if order is not None:
        return order, None
    window = timedelta(seconds=config.v8_order_match_seconds)
    cands = sess.scalars(
        select(V8Order).where(
            V8Order.v8_account == account, V8Order.sku == sku, V8Order.status.in_(MATCHABLE),
            V8Order.created_at >= created - window, V8Order.created_at <= created + timedelta(seconds=60),
            func.lower(V8Order.verse_id) == verse.lower(),
        ).limit(2)
    ).all()
    if len(cands) > 1:
        return None, "ambiguous_orders"
    return (cands[0], None) if cands else (None, None)


def _orphan_delivery_body(verse: str, sale: dict) -> dict:
    """알림 미도착 판매를 웹훅 처리(process_event)에 태울 본문 — g2-sync 외부 전달 본문과 같은 모양(서명은 판매 재확인이 대신한다:
    process_event 가 V8 판매 목록에서 이 판매를 다시 읽어 금액·상품·구매자·스테이지를 확인한다)."""
    sid = str(sale.get("id"))
    created = _v8_dt(sale.get("createdAt"))
    ref = sale_client_reference(sale)
    return {
        "eventId": f"{ORPHAN_DELIVER_EVENT_PREFIX}:{verse}:{sid}", "eventType": EVENT_TYPE, "verseId": verse,
        "account": sale_wallet(sale), "productId": sale_product(sale), "quantity": int(sale.get("quantity") or 1),
        "stage": (sale.get("stage") or "").upper(), "timestamp": int(created.timestamp()),
        "purchaseId": split_scope(sid)[1], "clientReference": ref, "source": "reprocess_orphan",
    }


def _summarize(actions: list[dict]) -> dict:
    out: dict[str, int] = {}
    for a in actions:
        key = a["action"] + (f":{a['result']}" if "result" in a else "")
        out[key] = out.get(key, 0) + 1
    return out


@admin_router.post("/reprocess")
def v8_reprocess(dry_run: bool = True, stale_minutes: int = 15, orphan_hours: int = 24, scheduled: bool = False,
                 sess=Depends(session)):
    """남은 것을 다시 처리한다(기본 드라이런 — 할 일만 보여 준다). 어떤 단계도 지급됐을 수 있는 결제를 환불하지 않는다.
    1) 처리 안 된 오래된 이벤트 → 저장한 본문으로 process_event(멱등: PAID 이어 지급, 환불 요청 마무리). orphan 환불 이벤트는 환불 마무리
    2) REFUND_FAILED 주문·주문 없는 결제의 환불 실패 이벤트 → 판매가 이미 환불됐으면 REFUNDED, 아니면 환불 다시
    3) NEEDS_REVIEW 주문 → 영수증 tx_status 가 있으면 DELIVERED 로 닫고(VALID·마일리지 마무리), 없으면 유예 뒤 같은 uuid 재발행
       (시즌패스 상품은 사람 확인). 환불하지 않는다
    4) 보류한 결제(참조값이 다른 계정의 주문 — 지급 없음이 확실) → 선점한 판매 환불(`refund_held`), 판매를 안 잡은 것은 풀어
       둔다(`release_held` — 판매는 5단계가 처리). 이벤트 결과가 바뀌어 health 에서 빠진다
    5) 알림이 끝내 안 온 판매(어떤 주문·이벤트·영수증에도 안 쓰인 최근 판매, 허용 stage):
       - 붙일 주문이 있으면(참조값 주문 또는 같은 verse·계정·상품·대조 창 안 PENDING/EXPIRED/CANCELED, g2-sync 재시도가 끝난 뒤)
         `deliver_orphan` — 웹훅과 같은 process_event(판매 재확인·한도 재검사·_request_product, 거절이면 그때 환불)
       - 없거나(참조값 없는 판매에 후보 주문이 둘 이상이면 엉뚱한 아바타 지급을 피해 `ambiguous_orders` 로) 대조 시간 + 10분 유예 뒤 `refund_orphan` — (계정, 상품) 잠금 → 다시 확인 → 이벤트로 선점 기록 → 환불
       - 단, V8 이 그 판매의 알림 전달에 성공(2xx)했는데 이 IAP 엔 그 알림 기록이 없으면 지급도 환불도 하지 않고
         `delivered_elsewhere` 로 보고만 한다(_delivered_elsewhere — 다른 IAP 배포가 받았거나 DB 되돌림. health `deliveredElsewhere`)
    항목 하나가 예외로 끝나도 그 항목만 `result=error` 로 남기고 다음으로 간다(정기 실행이 한 건 때문에 통째로 멈추지 않게) —
    알림 미도착 스캔은 판매 하나 단위(`scan_sale`), 그 verse 판매들의 사용 여부 조회 실패는 `scan_sales`(정기 실행 성공으로 안 침).
    `scheduled=true`(워커 정기 작업): V8 이 설정돼 있으면(웹훅 비밀·verse) 결제 스위치(API_V8_PAYMENT_ENABLED — 새 주문만 막는다)와
    무관하게 돈다(차단 중에도 환불 재시도·알림 미도착 처리·보류 환불이 쌓이지 않게). 끝까지 돌면 마지막 성공 시각을 남긴다(health
    `reprocess`). 다른 재처리(정기·수동)가 아직 돌고
    있으면(전용 커넥션 advisory lock) 건너뛴다(`skipped=already_running`) — 수동 실행(`dry_run=false`)도 같은 잠금을 잡는다
    (정기 실행과 겹쳐 같은 항목을 두 번 처리하지 않게). 수동 드라이런은 쓰지 않으니 잠금 없이 돈다.
    워커는 짧게 기다리고 끊어도 여기서 끝까지 돈다. 결과 요약은 `[V8_REPROCESS]` 로그."""
    if scheduled and not _v8_configured():
        logger.info("[V8_REPROCESS] skipped: V8 not configured (webhook secret / verses)")
        return {"dryRun": dry_run, "skipped": "not_configured", "actions": [], "summary": {}}
    if dry_run and not scheduled:
        return _reprocess(sess, dry_run, stale_minutes, orphan_hours, scheduled)
    from sqlalchemy.engine import Engine

    bind = sess.get_bind()
    conn = bind.connect() if isinstance(bind, Engine) else bind  # 운영 = 전용 커넥션, 시험 = 세션 커넥션
    try:
        got = conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": REPROCESS_LOCK_KEY}).scalar()
        if conn is not bind:
            conn.commit()
        if not got:
            logger.info(f"[V8_REPROCESS] skipped: another reprocess run still running (scheduled={scheduled})")
            return {"dryRun": dry_run, "skipped": "already_running", "actions": [], "summary": {}}
        try:
            out = _reprocess(sess, dry_run, stale_minutes, orphan_hours, scheduled)
            if scheduled and not dry_run:
                if any(k.startswith(("list_sales_failed", "scan_sales")) for k in out["summary"]):
                    # V8 판매 조회(또는 그 판매들의 사용 여부 조회)가 실패한 실행은 성공으로 치지 않는다 — 알림 미도착 스캔을
                    # 못 했으므로(토큰 만료·V8 장애) heartbeat 를 갱신하지 않아 reprocess_stale_minutes 뒤 health 가 ok=false.
                    logger.error(f"[V8_REPROCESS] sales scan failed; heartbeat not updated :: {out['summary']}")
                else:
                    elsewhere = [{k: a.get(k) for k in ("verse", "saleId", "productId", "account", "deliveryEventId")}
                                 for a in out["actions"] if a["action"] == DELIVERED_ELSEWHERE]
                    # 추가 환경의 판매 조회 실패(develop 토큰 만료 등)는 기본 환경의 성공 기록을 막지 않고 따로 남긴다(health `envs`)
                    failed_envs = sorted({a["env"] for a in out["actions"] if a.get("env")})
                    _record_heartbeat(sess, out["summary"], elsewhere, failed_envs)
            return out
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": REPROCESS_LOCK_KEY})
            if conn is not bind:
                conn.commit()
    finally:
        if conn is not bind:
            conn.close()


REPROCESS_LOCK_KEY = "iap:v8_reprocess_api"


@admin_router.post("/events/{event_id}/close")
def v8_close_event(event_id: str, reason: str, dry_run: bool = True, sess=Depends(session)):
    """처리 안 된 이벤트를 사람이 닫는다(기본 드라이런). 재처리가 매번 503 으로 못 끝내는 이벤트 — 예: 판매가 이미 다른 경로
    (알림 미도착 지급·환불)로 처리된 뒤 늦게 온 예전 본문 — 를 판매 상태를 확인한 뒤 닫는다. 닫으면 재처리·health
    `unprocessedEvents` 에서 빠진다. 지급·환불이 진행 중(PAID·REFUND_REQUESTED 주문)인 이벤트는 닫지 않는다(409)."""
    sess.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"v8evt:{event_id}"})
    e = sess.scalar(select(V8Event).where(V8Event.event_id == event_id))
    if e is None:
        raise HTTPException(status_code=404, detail="event not found")
    if e.processed_at is not None:
        raise HTTPException(status_code=409, detail=f"already processed: {e.result}")
    order = sess.get(V8Order, e.order_id) if e.order_id else None
    if order is not None and order.status in (V8OrderStatus.PAID, V8OrderStatus.REFUND_REQUESTED):
        raise HTTPException(status_code=409, detail=f"order {order.uuid} is {order.status.name} — finish it first")
    view = {"dryRun": dry_run, "eventId": event_id, "saleId": e.sale_id,
            "orderId": str(order.uuid) if order is not None else None, "result": f"closed_by_admin: {reason[:200]}"}
    if dry_run:
        sess.rollback()
        return view
    e.result = view["result"]
    e.processed_at = _now()
    sess.commit()
    logger.warning(f"[V8_EVENT_CLOSED] event={event_id} sale={e.sale_id} :: {reason[:200]}")
    return view


@admin_router.post("/non-iap-sales/{event_id}/ack")
def v8_ack_non_iap_sale(event_id: str, reason: str, dry_run: bool = True, sess=Depends(session)):
    """health `nonIapSales` 의 판매를 운영자가 확인 처리한다(기본 드라이런). V8 상점에서 그 항목을 끄고 구매자 처리를 정한 뒤
    부른다. 이벤트 행과 sale_id 는 남는다(판매는 계속 '쓴 판매' — 지급·환불·알림 미도착 스캔 대상이 아니다). result 만
    `not_iap_sku_acked: <사유>` 로 바뀌어 health 에서 빠진다. 확인 안 된 IAP 밖 판매가 아니면 409."""
    e = sess.scalar(select(V8Event).where(V8Event.event_id == event_id).with_for_update())
    if e is None:
        raise HTTPException(status_code=404, detail="event not found")
    if e.result != NOT_IAP_SKU:
        raise HTTPException(status_code=409, detail=f"not an unacknowledged non-IAP sale: {e.result}")
    view = {"dryRun": dry_run, "eventId": event_id, "verse": e.verse_id, "saleId": e.sale_id,
            "productId": (e.payload or {}).get("productId"), "result": f"{NOT_IAP_SKU_ACKED}: {reason[:200]}"}
    if dry_run:
        sess.rollback()
        return view
    e.result = view["result"]
    sess.commit()
    logger.warning(f"[V8_NOT_IAP_SKU] acknowledged event={event_id} sale={e.sale_id} :: {reason[:200]}")
    return view


class _Guard:
    """항목 하나를 감싼다 — 예외면 롤백하고 그 항목만 error 로 남긴다."""

    def __init__(self, sess, action: dict):
        self.sess, self.action = sess, action

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is None:
            return False
        self.sess.rollback()
        self.action["result"] = "error"
        self.action["error"] = type(exc).__name__
        logger.error(f"[V8_REPROCESS] item failed :: {self.action} :: {exc!r}")
        return True


def _reprocess(sess, dry_run: bool, stale_minutes: int, orphan_hours: int, scheduled: bool) -> dict:
    from shared.utils.v8 import sale_stage

    actions: list[dict] = []
    cutoff = _stale(stale_minutes)
    for e in sess.scalars(select(V8Event).where(V8Event.processed_at.is_(None), V8Event.created_at < cutoff)).all():
        payload = dict(e.payload or {})
        orphan = payload.get("eventType") == ORPHAN_EVENT_TYPE
        actions.append({"action": "finish_orphan_refund" if orphan else "reprocess_event", "eventId": e.event_id})
        if not dry_run:
            with _Guard(sess, actions[-1]):
                if orphan:
                    actions[-1]["result"] = _refund_orphan_event(sess, e)
                else:
                    r = process_event(sess, payload)
                    actions[-1]["result"] = json.loads(r.body).get("result")
    for o in sess.scalars(select(V8Order).where(V8Order.status == V8OrderStatus.REFUND_FAILED)).all():
        actions.append({"action": "retry_refund", "orderId": str(o.uuid), "saleId": o.sale_id})
        if not dry_run:
            with _Guard(sess, actions[-1]):
                result = _refund(sess, o.verse_id, o.sale_id, o.event_id or "", o.id, o.msg or "retry refund")
                actions[-1]["result"] = result
                if o.event_id:
                    ev = sess.scalar(select(V8Event).where(V8Event.event_id == o.event_id))
                    if ev is not None and ev.result and ev.result.endswith("refund_failed"):
                        ev.result = ev.result[: -len("refund_failed")] + result
                        sess.commit()
    for e in sess.scalars(_orderless_refund_failed(sess)).all():
        actions.append({"action": "retry_orderless_refund", "eventId": e.event_id, "saleId": e.sale_id})
        if not dry_run:
            with _Guard(sess, actions[-1]):
                result = _refund(sess, e.verse_id, e.sale_id, e.event_id, None, "retry orderless refund")
                actions[-1]["result"] = result
                e.result = e.result[: -len("refund_failed")] + result
                sess.commit()
    held = or_(V8Event.result == HELD_RESULT, (V8Event.result == HELD_REFUNDING) & (V8Event.updated_at < cutoff))
    for e in sess.scalars(select(V8Event).where(V8Event.order_id.is_(None), held)).all():
        eid, verse, sid, ev_pk = e.event_id, e.verse_id, e.sale_id, e.id
        actions.append({"action": "refund_held" if sid else "release_held", "eventId": eid,
                        **({"saleId": sid} if sid else {})})
        if dry_run:
            continue
        with _Guard(sess, actions[-1]):
            # 선점: 결과를 'held_refunding' 으로 바꾸는 쪽만 환불한다(동시 재처리는 rowcount 0). 환불 중 죽으면 stale_minutes 뒤
            #   다시 선점된다(_refund 는 판매 refundedAt 이면 다시 부르지 않는다). 다른 환불 재시도 단계와 겹치지 않는 값이다
            claimed = sess.execute(
                V8Event.__table__.update()
                .where(V8Event.id == ev_pk, held)
                .values(result=HELD_REFUNDING if sid else "held_released", updated_at=_now())
            ).rowcount
            sess.commit()
            if not claimed:
                actions[-1]["result"] = "skipped_concurrent"
            elif not sid:
                actions[-1]["result"] = "released"
            else:
                result = _refund(sess, verse, sid, eid, None, "held: clientReference of another account")
                ev = sess.scalar(select(V8Event).where(V8Event.event_id == eid))
                ev.result = f"held_{result}"
                sess.commit()
                actions[-1]["result"] = result
    for o in sess.scalars(select(V8Order).where(V8Order.status == V8OrderStatus.NEEDS_REVIEW)).all():
        a = {"action": "settle_needs_review", "orderId": str(o.uuid)}
        with _Guard(sess, a):
            a = _settle_needs_review(sess, o, dry_run)
        if a.get("plan") or not str(a.get("result", "")).startswith(("manual", "waiting")):
            actions.append(a)
    since = _now() - timedelta(hours=orphan_hours)
    grace = timedelta(seconds=config.v8_order_match_seconds + 600)
    for env, verse in [(e, e.scope(v)) for e in active_envs() for v in e.verses]:
        allowed = {x.upper() for x in env.allowed_stages}
        # 추가 환경의 실패는 이름을 달리한다 — 위 정기 실행이 기본 환경의 성공 판정(`list_sales_failed`·`scan_sales`)과 섞지 않게
        prefix, tag = (f"{env.name}_", {"env": env.name}) if env.name != DEFAULT else ("", {})
        sess.commit()  # 판매 조회 동안 트랜잭션을 쥐지 않는다
        try:
            sales = get_v8_sales_client(verse).list_sales(verse, since)
        except Exception as ex:  # noqa: BLE001
            actions.append({"action": f"{prefix}list_sales_failed", "verse": verse, "error": str(ex), **tag})
            continue
        scan = {"action": f"{prefix}scan_sales", "verse": verse, **tag}
        used: set[str] = set()
        with _Guard(sess, scan):
            pool = [x for x in sales if sale_is_completed(x) and (sale_stage(x) or "") in allowed]
            used = _used_sale_ids(sess, verse, [str(x.get("id")) for x in pool])
            sess.commit()
        if scan.get("result") == "error":
            actions.append(scan)
            continue
        for x in pool:
            # 판매 하나의 처리 전체를 격리한다 — 한 판매의 예외(이상한 판매 모양·DB 오류)가 뒤 판매들까지 멈추지 않게
            item = {"action": "scan_sale", "verse": verse, "saleId": str(x.get("id"))}
            with _Guard(sess, item):
                _scan_orphan_sale(sess, verse, x, sales, used, since, grace, dry_run, actions)
            if item.get("result") == "error":
                actions.append(item)
    summary = _summarize(actions)
    if actions or scheduled:
        logger.info(f"[V8_REPROCESS] dry_run={dry_run} scheduled={scheduled} summary={json.dumps(summary, sort_keys=True)}")
    return {"dryRun": dry_run, "actions": actions, "summary": summary}


def _scan_orphan_sale(sess, verse: str, x: dict, sales: list, used: set, since: datetime, grace: timedelta,
                      dry_run: bool, actions: list) -> None:
    """재처리 5단계의 판매 하나 — 알림이 끝내 안 온 판매면 주문에 지급(deliver_orphan)하거나 환불(refund_orphan)한다."""
    from sqlalchemy.exc import IntegrityError, OperationalError

    sid = str(x.get("id"))
    created = _v8_dt(x.get("createdAt"))
    if sid in used or created is None or created < since:
        return
    age = _now() - created
    if age < timedelta(seconds=ORPHAN_DELIVER_GRACE_SECONDS):
        return
    account, sku = sale_wallet(x), sale_product(x)
    if not _is_iap_sku(sess, sku):
        # IAP 상품이 아닌 판매 — 지급할 주문도 없고, 이 IAP 가 환불할 판매도 아니다(같은 verse 상점의 다른 항목). 보고만.
        #   판매를 이벤트 행으로 한 번 남긴다 → 다음 스캔부터 '쓴 판매'라 다시 보지 않고(로그도 한 번), health nonIapSales 에
        #   운영자가 확인할 때까지 남는다. 웹훅이 같은 판매를 먼저 남겼으면 used 에 있어 여기까지 오지 않는다
        sess.commit()
        actions.append({"action": NOT_IAP_SKU, "verse": verse, "saleId": sid, "productId": sku, "account": account})
        if dry_run:
            return
        with _Guard(sess, actions[-1]):
            try:
                sess.add(V8Event(event_id=f"not-iap:{verse}:{sid}", verse_id=verse, sale_id=sid, result=NOT_IAP_SKU,
                                 processed_at=_now(), payload={"source": "reprocess_scan", "verseId": verse,
                                                               "purchaseId": sid, "productId": sku, "account": account}))
                sess.commit()
            except IntegrityError:  # 같은 판매를 다른 처리(웹훅·다른 재처리)가 방금 남겼다
                sess.rollback()
                actions[-1]["result"] = "already_recorded"
                return
            actions[-1]["result"] = "recorded"
            logger.error(f"[V8_NOT_IAP_SKU] orphan scan :: verse={verse} sale={sid} sku={sku} account={account} :: "
                         "not an IAP product, not delivering or refunding")
        return
    elsewhere = _delivered_elsewhere(sess, verse, x)
    if elsewhere is not None:
        # 알림은 성공적으로 전달됐는데(2xx) 이 IAP 엔 기록이 없다 — 정상 구성(verse 하나에 IAP 하나)에선 나올 수 없다.
        # 다른 IAP 가 지급했을 수 있으니 지급도 환불도 하지 않고 보고만(health deliveredElsewhere)
        sess.commit()
        logger.error(f"[V8_ORPHAN] sale delivered elsewhere, not touching :: verse={verse} sale={sid} event={elsewhere}")
        actions.append({"action": DELIVERED_ELSEWHERE, "verse": verse, "saleId": sid, "productId": sku,
                        "account": account, "deliveryEventId": elsewhere or None})
        return
    order, why = _orphan_order(sess, verse, x)
    sess.commit()
    if order is not None:
        # 알림 미도착 — 주문이 남아 있으니 환불하지 않고 지급한다(웹훅과 같은 경로, 거절이면 거기서 환불)
        actions.append({"action": "deliver_orphan", "verse": verse, "saleId": sid, "productId": sku,
                        "account": account, "orderId": str(order.uuid)})
        if not dry_run:
            with _Guard(sess, actions[-1]):
                try:
                    r = process_event(sess, _orphan_delivery_body(verse, x))
                    actions[-1]["result"] = json.loads(r.body).get("result")
                except OperationalError as ex:  # lock_timeout — 같은 (계정, 상품) 웹훅이 처리 중. 다음 재처리로
                    sess.rollback()
                    actions[-1]["result"] = "skipped_lock_timeout"
                    logger.warning(f"[V8_ORPHAN] lock timeout sale={sid} :: {ex.orig.__class__.__name__ if ex.orig else ex}")
        return
    if age < grace:
        return  # 붙일 주문이 아직 안 보인다 — 환불은 대조 시간 + 유예 뒤
    actions.append({"action": "refund_orphan", "verse": verse, "saleId": sid, "productId": sku, "account": account,
                    **({"reason": why} if why else {})})
    if dry_run:
        return
    ev_id = f"orphan:{verse}:{sid}"
    with _Guard(sess, actions[-1]):
        try:
            # 웹훅과 같은 (계정, 상품) 잠금 → 그 안에서 다시 확인 → 이벤트로 판매 선점(유일 제약) → 커밋(잠금 해제) → 환불
            sess.execute(text(f"SET LOCAL lock_timeout = '{ORPHAN_LOCK_TIMEOUT}'"))
            sess.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"v8acct:{account}:{sku}"})
            if _used_sale_ids(sess, verse, [sid]):
                sess.commit()
                actions[-1]["result"] = "skipped_used"
                return
            ev = V8Event(event_id=ev_id, verse_id=verse, sale_id=sid, payload={
                "eventId": ev_id, "eventType": ORPHAN_EVENT_TYPE, "verseId": verse, "saleId": sid,
                "account": account, "productId": sku, "reason": f"orphan sale ({why or 'no order/event'})"})
            sess.add(ev)
            sess.commit()
        except IntegrityError:
            sess.rollback()
            actions[-1]["result"] = "skipped_concurrent"
            return
        except OperationalError as ex:  # lock_timeout — 같은 (계정, 상품) 웹훅이 처리 중. 이 판매만 다음 재처리로
            sess.rollback()
            actions[-1]["result"] = "skipped_lock_timeout"
            logger.warning(f"[V8_ORPHAN] lock timeout sale={sid} :: {ex.orig.__class__.__name__ if ex.orig else ex}")
            return
        actions[-1]["result"] = _refund(sess, verse, sid, ev_id, None, f"orphan sale ({why or 'no order/event'})", sales)
        _finish(sess, ev_id, f"orphan_{actions[-1]['result']}")
