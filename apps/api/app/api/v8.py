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

V8 알림 본문에는 9c 아바타·purchaseId·참조값이 없다 → 결제 전에 주문으로 묶고, 알림을 (V8 계정, 상품, 시간)으로
주문에 붙인 뒤, 판매 id 는 V8 판매 조회에서 찾는다. 같은 (계정, 상품)의 대기 주문은 1개(스트라이프와 같은 규칙)라
보통 후보가 하나다. 본문에 `ref`(주문 id)가 오면(g2-sync·vibe PR 제안) 그것을 우선한다.
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional
from uuid import UUID

import requests
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from shared._graphql import GQL
from shared.enums import PackageName, PlanetID, ProductType, ReceiptStatus, Store, V8OrderStatus
from shared.models.product import Price, Product
from shared.models.receipt import Receipt
from shared.models.user import AvatarLevel
from shared.models.v8 import V8Event, V8Order
from shared.schemas.receipt import FreeReceiptSchema, ReceiptSchema
from shared.utils.address import format_addr
from shared.utils.v8 import V8AuthError, find_candidate_sales, verify_game_token, verify_webhook_signature
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import joinedload
from starlette.responses import JSONResponse

from app.config import config
from app.dependencies import session
from app.utils import get_purchase_count
from app.v8_client import get_v8_sales_client

router = APIRouter(prefix="/v8", tags=["V8"])
logger = structlog.get_logger(__name__)

EVENT_TYPE = "vx_shop.purchase"
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
ACTIVE_ORDER = (V8OrderStatus.PENDING, V8OrderStatus.PAID)


# ─────────────────────────────────────────────────────────── 공통


def _error(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _credential(token: Optional[str]):
    try:
        return verify_game_token(token or "", config.v8_game_token_signer, config.v8_verses.keys())
    except V8AuthError as e:
        raise _error(401, "UNAUTHORIZED", str(e))


def _allowed_planets(verse: str) -> list[str]:
    for k, v in config.v8_verses.items():
        if k.lower() == verse.lower():
            return [p.lower() for p in v]
    return []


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
    try:
        gql_url = config.converted_gql_url_map[PlanetID(planet_id.encode())]
        gql = GQL(gql_url, jwt_secret=config.headless_jwt_secret)
        resp = requests.post(
            gql_url,
            json={"query": f'{{ stateQuery {{ avatar (avatarAddress: "{avatar}") {{ level }} }} }}'},
            headers={"Authorization": f"Bearer {gql.create_token()}"},
            timeout=1,
        )
        level = max(level, int(resp.json()["data"]["stateQuery"]["avatar"]["level"]))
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


@router.post("/intent", response_model=V8OrderSchema)
def create_intent(
    body: V8IntentRequest,
    x_v8_auth: Annotated[Optional[str], Header()] = None,
    sess=Depends(session),
):
    """결제 창을 열기 전에 주문을 만든다(누구·어느 아바타·어느 플래닛). 무료·마일리지 상품은 여기서 바로 지급한다."""
    cred = _credential(x_v8_auth)
    if not config.v8_payment_enabled:
        raise _error(503, "DISABLED", "V8 payment is disabled")
    planet = body.planetId.lower()
    if planet not in _allowed_planets(cred.verse):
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

    # 무료·마일리지: 결제가 없다 — 기존 /purchase/free·/mileage 본체를 store=V8 로(포탈·무인증 경로를 거치지 않는다)
    if product.product_type in (ProductType.FREE, ProductType.MILEAGE):
        from app.api.purchase import free_product, mileage_product  # 순환 임포트 회피

        fn = free_product if product.product_type == ProductType.FREE else mileage_product
        try:
            receipt = fn(
                FreeReceiptSchema(sku=product.google_sku, agentAddress=agent, avatarAddress=avatar,
                                  store=config.v8_store, planetId=planet),
                x_iap_packagename=PackageName.NINE_CHRONICLES_V8,
                sess=sess,
            )
        except ValueError as e:
            raise _error(400, "REJECTED", str(e))
        order = V8Order(verse_id=cred.verse, v8_account=cred.account, product_id=product.id, sku=product.google_sku,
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

    # 같은 (V8 계정, 상품) 대기 주문 1개 — 동시 요청은 같은 키로 직렬화한다
    sess.execute(text("SET LOCAL lock_timeout = '10s'"))
    sess.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"v8order:{cred.account}:{product.google_sku}"})
    pending = sess.scalars(
        select(V8Order).where(
            V8Order.v8_account == cred.account,
            V8Order.sku == product.google_sku,
            V8Order.status == V8OrderStatus.PENDING,
        ).order_by(V8Order.created_at)
    ).all()
    for o in pending:
        age = (now - _aware(o.created_at)).total_seconds()
        if age < config.v8_order_pending_seconds:
            raise _error(409, "PENDING_EXISTS", "a pending order exists for this product",
                         orderId=str(o.uuid), retryAfterSeconds=int(config.v8_order_pending_seconds - age))
        o.status = V8OrderStatus.CANCELED
        o.msg = "superseded by a new order"

    # 구매 한도: 영수증(구매 이력) + 결제 중인 주문(PAID)
    in_flight = sess.scalar(
        select(func.count(V8Order.id)).where(
            V8Order.agent_addr == agent, V8Order.product_id == product.id, V8Order.planet_id == planet,
            V8Order.status == V8OrderStatus.PAID,
        )
    ) or 0
    for kind, limit in (("daily", product.daily_limit), ("weekly", product.weekly_limit), ("account", product.account_limit)):
        if not limit:
            continue
        used = get_purchase_count(sess, product.id, planet_id=PlanetID(planet.encode()), agent_addr=agent,
                                  daily_limit=kind == "daily", weekly_limit=kind == "weekly")
        if used + in_flight >= limit:
            sess.commit()  # 대체 취소한 주문은 남긴다
            raise _error(400, "LIMIT", f"{kind} purchase limit reached ({used + in_flight}/{limit})")

    order = V8Order(verse_id=cred.verse, v8_account=cred.account, product_id=product.id, sku=product.google_sku,
                    agent_addr=agent, avatar_addr=avatar, planet_id=planet, price_vx=price_vx,
                    status=V8OrderStatus.PENDING, expires_at=now + timedelta(seconds=config.v8_order_match_seconds))
    sess.add(order)
    sess.commit()
    sess.refresh(order)
    logger.info(f"[V8_ORDER] {order.uuid} account={cred.account} sku={order.sku} price={price_vx}VX")
    return _order_view(sess, order)


def _owned_order(sess, order_id: UUID, account: str) -> V8Order:
    order = sess.scalar(select(V8Order).where(V8Order.uuid == order_id))
    if not order or order.v8_account != account:
        raise _error(404, "NOT_FOUND", "order not found")
    return order


@router.get("/orders/{order_id}", response_model=V8OrderSchema)
def get_order(order_id: UUID, x_v8_auth: Annotated[Optional[str], Header()] = None, sess=Depends(session)):
    cred = _credential(x_v8_auth)
    order = _owned_order(sess, order_id, cred.account)
    if order.status == V8OrderStatus.PENDING and _aware(order.expires_at) < _now():
        order.status = V8OrderStatus.EXPIRED
        sess.commit()
    return _order_view(sess, order)


@router.post("/orders/{order_id}/cancel", response_model=V8OrderSchema)
def cancel_order(order_id: UUID, x_v8_auth: Annotated[Optional[str], Header()] = None, sess=Depends(session)):
    """결제 창을 그냥 닫았을 때(원작 사용자 취소). PENDING 만 취소된다 — 이미 결제 알림이 붙었으면 그대로."""
    cred = _credential(x_v8_auth)
    order = _owned_order(sess, order_id, cred.account)
    if order.status == V8OrderStatus.PENDING:
        order.status = V8OrderStatus.CANCELED
        order.msg = "canceled by player"
        sess.commit()
    return _order_view(sess, order)


# ─────────────────────────────────────────────────────────── 결제 알림(외부 전달)


@router.post("/webhook")
async def v8_webhook(request: Request, sess=Depends(session)):
    """g2-sync 외부 전달(EXTERNAL_ONLY). 2xx 가 아니면 V8 이 30초×2ⁿ(최대 1시간) 재시도한다.
    처리 완료·영구 실패 = 200, 일시 오류(판매 조회 실패·판매 아직 안 보임) = 503."""
    raw = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    return await run_in_threadpool(handle_webhook, raw, headers, sess)


def _used_sale_ids(sess, verse_id: str) -> set[str]:
    """지급에 쓴(주문·영수증) 판매 + 주문 없는 결제로 환불한(이벤트) 판매 — 다시 붙이지 않는다."""
    used = {s for (s,) in sess.execute(select(V8Order.sale_id).where(V8Order.sale_id.isnot(None))).all()}
    used |= {s for (s,) in sess.execute(select(V8Event.sale_id).where(V8Event.sale_id.isnot(None))).all()}
    prefix = f"v8:{verse_id}:"
    for (oid,) in sess.execute(
        select(Receipt.order_id).where(Receipt.store.in_((Store.V8, Store.V8_TEST)), Receipt.order_id.like(f"{prefix}%"))
    ).all():
        used.add(oid[len(prefix):])
    return used


def _refund_outside_tx(sess, verse_id: str, sale_id: str, event_id: str, order_pk: Optional[int], reason: str) -> str:
    """V8 환불 — 먼저 '환불 대기' 상태를 커밋해 잠금을 풀고, 외부 호출은 트랜잭션 밖에서 한 다음 결과를 다시 기록한다.
    같은 주문이 이미 환불 상태면 다시 부르지 않는다(중복 환불 방지)."""
    order = sess.get(V8Order, order_pk) if order_pk else None
    if order is not None and order.status in (V8OrderStatus.REFUNDED, V8OrderStatus.REFUND_FAILED):
        return "refunded" if order.status == V8OrderStatus.REFUNDED else "refund_failed"
    if order is not None:
        order.status = V8OrderStatus.FAILED
        order.msg = f"{reason} / refund pending"
    sess.commit()
    ok, msg = get_v8_sales_client().refund_sale(verse_id, sale_id)
    order = sess.get(V8Order, order_pk) if order_pk else None
    if order is not None:
        order.status = V8OrderStatus.REFUNDED if ok else V8OrderStatus.REFUND_FAILED
        order.msg = f"{reason} / refund {'ok' if ok else 'failed: ' + msg}"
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


def _match_order(sess, body: dict, account: str, sku: str, event_ts: datetime) -> Optional[V8Order]:
    """알림을 주문에 붙인다. 플레이어가 창을 닫아 취소했거나 조회로 만료가 찍혔어도, 서명 시각 창 안에 온 결제는 같은 주문에
    붙인다(돈은 이미 나갔다). PENDING 먼저, 그다음 오래된 것."""
    ref = body.get("ref") or body.get("clientRef")
    if ref:  # 참조값 PR(g2-sync·vibe) 이후 — 주문 id 로 정확히
        try:
            o = sess.scalar(select(V8Order).where(V8Order.uuid == UUID(str(ref))))
        except ValueError:
            o = None
        if o and o.v8_account == account and o.sku == sku and o.status in MATCHABLE:
            return o
    window = timedelta(seconds=config.v8_order_match_seconds)
    return sess.scalar(
        select(V8Order)
        .where(
            V8Order.v8_account == account,
            V8Order.sku == sku,
            V8Order.status.in_(MATCHABLE),
            V8Order.created_at >= event_ts - window,
            V8Order.created_at <= event_ts + timedelta(seconds=60),
        )
        .order_by((V8Order.status != V8OrderStatus.PENDING).asc(), V8Order.created_at.asc())
        .limit(1)
    )


def handle_webhook(raw: bytes, headers: dict, sess) -> JSONResponse:
    secret = config.v8_webhook_secret
    if not secret:
        return JSONResponse(status_code=503, content={"result": "not_configured"})
    ts, sig, hdr_event = headers.get("x-v8-timestamp"), headers.get("x-v8-signature"), headers.get("x-v8-event-id")
    if not verify_webhook_signature(secret, ts or "", sig or "", raw):
        logger.error("[V8_WEBHOOK] bad signature")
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
    event_id = str(body.get("eventId") or "")
    if not event_id or event_id != hdr_event:
        return JSONResponse(status_code=400, content={"result": "event_id_mismatch"})
    if body.get("eventType") != EVENT_TYPE:
        return JSONResponse(status_code=200, content={"result": "ignored_event_type"})
    verse_id = str(body.get("verseId") or "")
    if not _allowed_planets(verse_id):
        logger.error(f"[V8_WEBHOOK] verse not allowed: {verse_id}")
        return JSONResponse(status_code=400, content={"result": "verse_not_allowed"})
    account = str(body.get("account") or "").lower()
    sku = str(body.get("productId") or "")
    stage = str(body.get("stage") or "").upper()
    if not ADDR_RE.match(account) or not sku or not stage:
        return JSONResponse(status_code=400, content={"result": "bad_body"})
    try:
        event_ts = datetime.fromtimestamp(int(body.get("timestamp")), tz=timezone.utc)
    except (TypeError, ValueError):
        event_ts = _now()
    stage_ok = stage in {x.upper() for x in config.v8_allowed_stages}

    # ① 판매 조회 — 잠금·트랜잭션을 쥐기 전에 한 번만(느린 V8 응답이 DB 커넥션·잠금을 붙잡지 않게). 이 결과를 끝까지 재사용한다.
    sales: list = []
    if stage_ok:
        try:
            sales = get_v8_sales_client().list_sales(verse_id)
        except Exception as e:  # noqa: BLE001 — 일시 오류: V8 이 재시도
            logger.error(f"[V8_WEBHOOK] sales lookup failed :: {e}")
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

    # ③ 재시도면 이 이벤트로 이미 붙인 주문(PAID)을 그대로 이어 간다(앞 시도가 지급 중 일시 오류로 멈춘 경우)
    order = sess.scalar(select(V8Order).where(V8Order.event_id == event_id))
    if order is not None and order.status == V8OrderStatus.DELIVERED:
        return _finish(sess, event_id, "delivered", order.id, order.sale_id, orderId=str(order.uuid))
    if order is not None and order.status in (V8OrderStatus.REFUNDED, V8OrderStatus.REFUND_FAILED):
        return _finish(sess, event_id, f"rejected_{'refunded' if order.status == V8OrderStatus.REFUNDED else 'refund_failed'}", order.id, order.sale_id)
    if order is not None:
        sale_id = order.sale_id
        if not any(str(x.get("id")) == sale_id for x in sales):
            sess.commit()
            return JSONResponse(status_code=503, content={"result": "sale_not_visible", "orderId": str(order.uuid)})
    else:
        used = _used_sale_ids(sess, verse_id)
        order = _match_order(sess, body, account, sku, event_ts)
        if order is None:
            # 주문 없는 결제(V8 판매 창 직접 구매·대조 시간 초과) — 지급 대상 불명 → 환불. 환불한 판매는 이벤트에 남겨 다시 쓰지 않는다
            cands = find_candidate_sales(sales, account=account, sku=sku, stage=stage,
                                         not_before=event_ts - timedelta(seconds=config.v8_order_match_seconds), used_sale_ids=used)
            if not cands:
                sess.commit()
                return JSONResponse(status_code=503, content={"result": "sale_not_visible"})
            sid = str(cands[0]["id"])
            event.sale_id = sid
            result = _refund_outside_tx(sess, verse_id, sid, event_id, None, "no matching order")
            return _finish(sess, event_id, f"no_order_{result}", sale_id=sid, saleId=sid)
        cands = find_candidate_sales(sales, account=account, sku=sku, stage=stage,
                                     not_before=_aware(order.created_at), used_sale_ids=used)
        if not cands:
            sess.commit()
            return JSONResponse(status_code=503, content={"result": "sale_not_visible", "orderId": str(order.uuid)})
        sale_id = str(cands[0]["id"])
        order.status = V8OrderStatus.PAID
        order.sale_id = sale_id
        order.event_id = event_id
        event.order_id = order.id
        event.sale_id = sale_id
        sess.commit()  # 잠금을 푼다 — 아래 지급은 영수증 단위 잠금을 따로 쥔다

    order_pk = order.id
    order_uuid = str(order.uuid)
    receipt_schema = ReceiptSchema(
        data={
            "Store": "V8Payment",
            "orderId": f"v8:{verse_id}:{sale_id}",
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
    from app.api.purchase import V8Delivery, _request_product  # 순환 임포트 회피

    order_key = receipt_schema.data["orderId"]
    delivery = V8Delivery(verse_id=verse_id, sale_id=sale_id, v8_account=account,
                          expected_amount_vx=int(order.price_vx or 0), sales=sales)
    try:
        receipt = _request_product(receipt_schema, x_iap_packagename=PackageName.NINE_CHRONICLES_V8, sess=sess, v8=delivery)
    except ValueError as e:
        # 지급 거절(한도·기간·레벨·금액/상품 불일치 등) — 영수증은 그 상태로 커밋돼 있다. 결제는 됐으니 VX 를 돌려준다.
        sess.rollback()
        receipt = sess.scalar(select(Receipt).where(Receipt.store.in_((Store.V8, Store.V8_TEST)), Receipt.order_id == order_key))
        order = sess.get(V8Order, order_pk)
        if receipt is not None:
            order.receipt_id = receipt.id
        result = _refund_outside_tx(sess, verse_id, sale_id, event_id, order_pk, f"rejected: {e}")
        return _finish(sess, event_id, f"rejected_{result}", order_pk, sale_id, orderId=order_uuid, saleId=sale_id)
    except Exception as e:  # noqa: BLE001 — 일시 오류(브로커 등): 주문은 PAID·event_id 로 남아 재시도 때 이어 간다
        sess.rollback()
        order = sess.get(V8Order, order_pk)
        order.msg = f"delivery error, will retry: {e}"
        sess.commit()
        logger.error(f"[V8_WEBHOOK] delivery error :: {e}")
        return JSONResponse(status_code=503, content={"result": "delivery_error", "orderId": order_uuid})

    order = sess.get(V8Order, order_pk)
    order.receipt_id = receipt.id
    if receipt.status == ReceiptStatus.VALID or receipt.tx_status is not None:
        order.status = V8OrderStatus.DELIVERED
        order.msg = None
        logger.info(f"[V8_DELIVERED] order={order_uuid} sale={sale_id} receipt={receipt.uuid}")
        return _finish(sess, event_id, "delivered", order_pk, sale_id, orderId=order_uuid, receiptUuid=str(receipt.uuid))
    # 같은 판매의 이전 영수증이 거절 상태(한도 초과 등 — 전부 지급 앞에서 정해짐)로 돌아온 경우 — 지급 없음 → 환불
    result = _refund_outside_tx(sess, verse_id, sale_id, event_id, order_pk, f"receipt status {receipt.status.name}")
    return _finish(sess, event_id, f"rejected_{result}", order_pk, sale_id, orderId=order_uuid, saleId=sale_id)
