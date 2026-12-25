import uuid
import re
from datetime import datetime, timedelta
from typing import Iterable, List, Optional

from sqlalchemy import UUID, Column, DateTime, ForeignKey, Integer, LargeBinary, Text, and_, extract, func
from sqlalchemy.dialects.postgresql import ENUM, JSONB
from sqlalchemy.orm import backref, relationship, joinedload

from shared.enums import PlanetID, ReceiptStatus, Store, TxStatus
from shared.models.base import AutoIdMixin, Base, TimeStampMixin
from shared.models.product import Product


#: 월별 **보유** 판정(패스 재구매 차단)이 세는 상태 — get_purchase_count(구매 제한)와 동일.
#:   결제 진행 중(INIT/VALIDATION_REQUEST)도 샀음으로 봐야 중복 구매가 안 열린다.
#:   보상을 주는 지출 판정은 이걸 쓰면 안 된다 → `get_user_receipts_by_month(statuses=(VALID,))`.
MONTHLY_OWNERSHIP_STATUSES = (
    ReceiptStatus.INIT,
    ReceiptStatus.VALIDATION_REQUEST,
    ReceiptStatus.VALID,
)


#: 지출(보상) 판정이 "결제"로 세는 스토어. 쿠폰(REDEEM)은 유료 SKU 로 매핑돼 VALID 로 들어오지만
#:   돈을 낸 게 아니다 — 세면 쿠폰이 **환전 가능 포인트**가 된다. 테스트 스토어는 결제가 아니다.
_PAYMENT_STORES = (Store.APPLE, Store.GOOGLE, Store.WEB, Store.ONESTORE, Store.V8)
#: 비프로덕션은 테스트 스토어도 센다 — 인터널 QA 가 WEB_TEST/TEST 로 결제 미션을 시험한다.
_TEST_STORES = (Store.TEST, Store.APPLE_TEST, Store.GOOGLE_TEST, Store.WEB_TEST, Store.V8_TEST)


def spend_counted_stores(stage: Optional[str]) -> tuple:
    """이 환경에서 지출 판정이 세는 스토어. REDEEM 은 어떤 환경에서도 안 센다."""
    from shared.consts import PROD_STAGES

    if stage in PROD_STAGES:
        return _PAYMENT_STORES
    return _PAYMENT_STORES + _TEST_STORES

class Receipt(AutoIdMixin, TimeStampMixin, Base):
    __tablename__ = "receipt"
    store = Column(
        ENUM(Store, create_type=False, values_callable=lambda x: [e.name for e in Store]),
        nullable=False,
        index=True,
        doc="Purchased Store Type",
    )
    order_id = Column(Text, nullable=False, doc="Play store / Appstore IAP receipt id")
    uuid = Column(
        UUID(as_uuid=True),
        nullable=False,
        index=True,
        default=uuid.uuid4,
        doc="Internal uuid for management",
    )
    package_name = Column(
        Text, nullable=False, doc="Package name where the receipt came from"
    )
    data = Column(JSONB, nullable=False, doc="Full IAP receipt data")
    status = Column(
        ENUM(ReceiptStatus, create_type=False),
        nullable=False,
        default=ReceiptStatus.INIT,
        doc="IAP receipt validation status",
    )
    purchased_at = Column(DateTime(timezone=True), nullable=True)
    product_id = Column(Integer, ForeignKey("product.id"), nullable=True)
    product = relationship(
        Product, foreign_keys=[product_id], backref=backref("purchase_list")
    )
    agent_addr = Column(Text, doc="9c agent address where to get FAVs")
    avatar_addr = Column(Text, doc="9c avatar's address where to get items")
    tx = Column(Text, nullable=True, doc="Signed Tx data to be sent.")
    nonce = Column(Integer, nullable=True, doc="Dedicated nonce for this tx.")
    tx_id = Column(
        Text, nullable=True, index=True, doc="Product delivering 9c transaction ID"
    )
    tx_status = Column(
        ENUM(TxStatus, create_type=False), nullable=True, doc="Transaction status"
    )
    bridged_tx_id = Column(
        Text, nullable=True, index=True, doc="Bridged Tx on another planet"
    )
    bridged_tx_status = Column(
        ENUM(TxStatus, create_type=False),
        nullable=True,
        doc="Transaction status on another planet",
    )
    planet_id = Column(
        LargeBinary(length=12),
        nullable=False,
        default=PlanetID.ODIN.value,
        doc="An identifier of planets",
    )
    mileage_change = Column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        doc="Mileage change by this purchase",
    )
    mileage_result = Column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        doc="Result mileage after applying this purchase",
    )
    msg = Column(
        Text,
        nullable=True,
        doc="Any error message while doing action. Please append, Do not replace.",
    )

    @classmethod
    def get_user_receipts_by_month(
        cls,
        session,
        agent_addr: str,
        year: int,
        month: int,
        avatar_addr: Optional[str] = None,
        include_product: bool = True,
        only_paid_products: bool = True,
        sku_pattern: Optional[str] = None,
        exclude_sku_patterns: Optional[List[str]] = None,
        planet_id: Optional[bytes] = None,
        statuses: Optional[Iterable[ReceiptStatus]] = None,
        stores: Optional[Iterable[Store]] = None,
    ) -> List["Receipt"]:
        """
        특정 유저의 특정 월 구매 영수증 목록을 조회합니다.
        클라이언트는 UTC 기준으로 year, month를 전달하고,
        DB에 저장된 KST 시간을 UTC로 변환하여 조회합니다.

        Args:
            session: SQLAlchemy 세션
            agent_addr: 9c agent 주소
            avatar_addr: 9c avatar 주소 (옵셔널, 제공되지 않으면 agent의 모든 avatar 합산)
            year: 조회할 연도 (UTC 기준)
            month: 조회할 월 (1-12, UTC 기준)
            include_product: product 정보를 함께 불러올지 여부 (기본값: True)
            only_paid_products: 가격이 0보다 큰 상품만 필터링할지 여부 (기본값: True)
            sku_pattern: 포함할 google_sku 패턴 (정규표현식, 예: "adventurebosspass\\d+premium")
            exclude_sku_patterns: 제외할 google_sku 패턴 리스트 (정규표현식 리스트)
            planet_id: 행성 ID로 필터링 (옵셔널)
            statuses: 집계할 영수증 상태. 기본값(None)은 보유 판정용
                `MONTHLY_OWNERSHIP_STATUSES` — 결제 진행 중도 "샀음"으로 봐야 재구매가
                막힌다. **보상을 주는 지출 판정은 `(ReceiptStatus.VALID,)` 를 넘길 것** —
                검증 전 영수증을 세면 가짜 영수증을 넣고 검증이 끝나기 전에 수령하는
                경로가 열린다. 빈 집합은 호출 실수로 보고 ValueError.
            stores: 집계할 스토어(기본 None = 거르지 않음). 지출 판정은
                `spend_counted_stores(stage)` 를 넘길 것 — 쿠폰(REDEEM)·테스트 스토어 제외.

        Returns:
            List[Receipt]: 해당 월에 해당 유저가 구매한 영수증 목록 (product 정보 포함)
        """
        from shared.models.product import Price

        statuses = MONTHLY_OWNERSHIP_STATUSES if statuses is None else tuple(statuses)
        if not statuses:
            raise ValueError("statuses 가 비었다 — 아무것도 안 세려는 게 아니라면 호출 실수다")

        # UTC 기준 해당 월의 시작과 끝 시간
        utc_start = datetime(year, month, 1)
        if month == 12:
            utc_end = datetime(year + 1, 1, 1)
        else:
            utc_end = datetime(year, month + 1, 1)

        # DB에 저장된 KST 시간을 UTC로 변환하여 조회
        # KST = UTC + 9시간이므로, KST 시간에서 9시간을 빼면 UTC 시간
        # PostgreSQL의 timezone 함수를 사용하여 KST를 UTC로 변환
        filter_conditions = [
            cls.agent_addr == agent_addr,
            func.timezone('UTC', cls.created_at) >= utc_start,
            func.timezone('UTC', cls.created_at) < utc_end,
            # 검증에 실패했거나 아직 성립하지 않은 구매는 "이번 달에 샀음"으로 세면 안 된다.
            #   상태를 안 보면 INVALID(스토어 검증 실패 — 예: 이미 환불된 결제) 영수증까지
            #   보유로 잡혀 재구매가 막힌다.
            #
            #   기본 상태 집합(MONTHLY_OWNERSHIP_STATUSES)은 get_purchase_count(구매 제한)와 같고,
            #   보상을 주는 지출 판정(non-pass-amount/count)은 호출부에서 VALID 로 좁힌다.
            #   시간 기준은 여전히 다르다 —
            #   저쪽은 purchased_at(KST 일/주), 여기는 created_at(UTC 월). 그래서 결제와 영수증
            #   생성이 다른 달로 갈리면 이 필터로도 못 거른다(후속 과제).
            #
            #   ⚠️ 지급까지 끝난 뒤 환불된 건은 여기서 안 걸러진다. REFUNDED_BY_ADMIN/BUYER를
            #     기록하는 경로가 아직 없어 그런 영수증은 VALID로 남는다.
            cls.status.in_(statuses),
        ]

        if stores is not None:
            stores = tuple(stores)
            if not stores:
                raise ValueError("stores 가 비었다 — 아무것도 안 세려는 게 아니라면 호출 실수다")
            filter_conditions.append(cls.store.in_(stores))

        # avatar_addr이 제공되면 필터링 조건에 추가
        if avatar_addr is not None:
            filter_conditions.append(cls.avatar_addr == avatar_addr)

        # planet_id가 제공되면 필터링 조건에 추가
        if planet_id is not None:
            filter_conditions.append(cls.planet_id == planet_id)

        query = session.query(cls).filter(and_(*filter_conditions))

        # 가격이 0보다 큰 상품만 필터링
        if only_paid_products:
            # V8 VX 가격 행은 빼고 본다(행 수가 늘어 결과가 중복되지 않게, 기존 판정과 같게)
            query = query.join(cls.product).join(Price).filter(Price.price > 0, Price.currency != "VX")

        query = query.order_by(cls.created_at.desc())

        if include_product:
            query = query.options(joinedload(cls.product))

        # 결과를 가져온 후 Python에서 SKU 패턴 필터링
        receipts = query.all()

        # SKU 패턴 필터링
        if sku_pattern or exclude_sku_patterns:
            filtered_receipts = []

            for receipt in receipts:
                if not receipt.product:
                    continue

                product_sku = receipt.product.google_sku
                if not product_sku:
                    continue

                # 제외 패턴 확인
                if exclude_sku_patterns:
                    should_exclude = False
                    for pattern in exclude_sku_patterns:
                        if re.search(pattern, product_sku, re.IGNORECASE):
                            should_exclude = True
                            break
                    if should_exclude:
                        continue

                # 포함 패턴 확인
                if sku_pattern:
                    if not re.search(sku_pattern, product_sku, re.IGNORECASE):
                        continue

                filtered_receipts.append(receipt)

            return filtered_receipts

        return receipts
