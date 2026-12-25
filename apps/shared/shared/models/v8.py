"""V8(Verse8) VX 결제 — 주문과 결제 알림 기록.

흐름(설계: nc-web-spike plans/v8-mobile-shop-design.md 개정 3):
  게임 → POST /api/v8/intent  : `V8Order(PENDING)` — 누구(에이전트·아바타·플래닛)에게 줄지 결제 **전에** 묶는다.
  V8  → POST /api/v8/webhook : `V8Event` 로 eventId 멱등 → 주문 대조 → V8 판매 재조회 → `Receipt(store=V8)` → 지급.

V8 외부 전달 본문에는 9c 아바타가 없다(g2-sync `externalTrigger.service.ts`) — 그래서 결제 전에 주문으로 묶는다.
알림은 `clientReference`(= `V8Order.uuid`, 게임이 결제 창에 넘긴 값)가 있으면 그 주문에, 없으면 (V8 계정, 상품, 시간)으로
대조하고, 판매는 V8 판매 조회로 재확인한다(`purchaseId` 가 있으면 그 판매만). 같은 판매가 두 번 쓰이지 않게
`sale_id` 는 유일이고(주문·이벤트 둘 다), 영수증 쪽 `order_id`(= v8:<verse>:<saleId>)도 V8·V8_TEST 를 **합쳐** 유일하다
(store 라벨만 바꿔 같은 판매로 두 번 받는 것을 DB 가 막는다).

추가 V8 환경(develop, app/v8_env.py)의 행은 verse_id·sale_id·event_id 가 `develop:` 으로 시작한다 — 두 환경은 verse id 가 같고 판매
번호가 겹칠 수 있어, 이 접두어로 유일 제약과 재처리·환불의 대상 환경이 갈린다. 기본 환경의 행은 V8 이 준 값 그대로다.
"""
import uuid

from sqlalchemy import UUID, Column, DateTime, ForeignKey, Integer, Text
from sqlalchemy.dialects.postgresql import JSONB

from shared.enums import V8OrderStatus
from shared.models.base import AutoIdMixin, Base, EnumType, TimeStampMixin


class V8Order(AutoIdMixin, TimeStampMixin, Base):
    __tablename__ = "v8_order"

    uuid = Column(UUID(as_uuid=True), nullable=False, unique=True, default=uuid.uuid4,
                  doc="게임에 돌려주는 주문 id — 게임이 결제 창(OPEN_VX_SHOP_DIALOG)에 clientReference 로 넘긴다")
    verse_id = Column(Text, nullable=False, doc="게임 토큰의 verse")
    v8_account = Column(Text, nullable=False, index=True,
                        doc="게임 토큰의 account(소문자). V8 알림의 account 와 대조 — 9c 에이전트와 다를 수 있다(AGW)")
    product_id = Column(Integer, ForeignKey("product.id"), nullable=False)
    sku = Column(Text, nullable=False, doc="V8 productId = IAP google_sku")
    agent_addr = Column(Text, nullable=False)
    avatar_addr = Column(Text, nullable=False)
    planet_id = Column(Text, nullable=False)
    price_vx = Column(Integer, nullable=True, doc="주문 시점 Price(V8, VX). 무료·마일리지 상품은 NULL")
    status = Column(EnumType(V8OrderStatus), nullable=False, index=True, default=V8OrderStatus.PENDING)
    expires_at = Column(DateTime(timezone=True), nullable=False, doc="결제 알림 대조 마감(생성 + 30분)")
    sale_id = Column(Text, nullable=True, unique=True, doc="V8 판매 id(알림 대조 뒤)")
    event_id = Column(Text, nullable=True, doc="붙은 결제 알림의 eventId")
    receipt_id = Column(Integer, ForeignKey("receipt.id"), nullable=True)
    msg = Column(Text, nullable=True, doc="실패·환불 사유")


class V8Event(AutoIdMixin, TimeStampMixin, Base):
    """V8 외부 전달 이벤트. 같은 이벤트가 여러 번 온다(30초×2ⁿ 재시도) — event_id 유일로 한 번만 처리한다."""

    __tablename__ = "v8_event"

    event_id = Column(Text, nullable=False, unique=True)
    verse_id = Column(Text, nullable=False)
    payload = Column(JSONB, nullable=False)
    order_id = Column(Integer, ForeignKey("v8_order.id"), nullable=True)
    sale_id = Column(Text, nullable=True, unique=True,
                     doc="이 이벤트로 처리(지급·환불)한 V8 판매 id — 주문 없는 결제의 환불도 남겨 같은 판매를 다시 쓰지 않는다")
    result = Column(Text, nullable=True, doc="처리 결과(delivered / refunded / no_order … / needs_review — 참조 주문이 다른 "
                                             "계정·상품이면 order_id 없이). NULL = 처리 전·일시 실패")
    processed_at = Column(DateTime(timezone=True), nullable=True)
