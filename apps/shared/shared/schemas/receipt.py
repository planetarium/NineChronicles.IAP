import json
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional, Union
from uuid import UUID

from pydantic import BaseModel as BaseSchema
from pydantic import Field

from shared.enums import (
    GoogleAckState,
    GoogleConsumptionState,
    GooglePurchaseState,
    GooglePurchaseType,
    OneStoreAckState,
    OneStoreConsumptionState,
    OneStorePurchaseState,
    PlanetID,
    ReceiptStatus,
    Store,
    TxStatus,
)
from shared.utils.address import format_addr

from ..schemas.product import PriceSchema, SimpleProductSchema


class GooglePurchaseSchema(BaseSchema):
    # https://developers.google.com/android-publisher/api-ref/rest/v3/purchases.products
    kind: str
    purchaseTimeMillis: str
    purchaseState: GooglePurchaseState
    consumptionState: GoogleConsumptionState
    developerPayload: str = ""
    orderId: str
    regionCode: str
    quantity: int = 1
    acknowledgementState: GoogleAckState
    purchaseToken: Optional[str] = None
    purchaseType: Optional[GooglePurchaseType] = None
    productId: Optional[str] = None
    obfuscatedExternalAccountId: Optional[str] = None
    obfuscatedExternalProfileId: Optional[str] = None


class OneStorePurchaseSchema(BaseSchema):
    """원스토어 구매 단건 조회 응답.

    https://onestore-dev.gitbook.io/dev/tools/billing/v21/serverapi

    Google 응답과 달리 **`productId` 도 `orderId` 도 들어 있지 않다.** 둘 다 요청 경로와
    영수증에만 있다. 그래서 서버 응답으로 대조할 수 있는 식별자는 `purchaseId` 뿐이고,
    영수증의 `order_id` 로도 그것을 쓴다(`validator/common.py`).
    """

    # 상태값은 enum 이 아니라 int 로 받는다. 문서에 없는 값이 오면 enum 검증이 먼저 터져서
    #   "Malformed ONE Store purchase data" 로 묻히는데, 그러면 CS 때 원인을 오해한다.
    #   비교는 `OneStorePurchaseState` 등으로 하고(IntEnum 이라 int 와 그대로 비교된다),
    #   모르는 값은 검증기가 UNKNOWN(n) 으로 풀어서 알려 준다.
    purchaseState: int
    purchaseTime: int  # 밀리초
    purchaseId: str
    consumptionState: int = OneStoreConsumptionState.YET_BE_CONSUMED
    acknowledgeState: int = OneStoreAckState.YET_TO_BE_ACKNOWLEDGED
    # **상용은 null 을 준다** — 검증환경(sbpp)은 `""` 를 준다. 기본값은 키가 없을 때만
    #   먹고 명시적 null 에는 안 먹어서, str 로 두면 상용 구매가 전부
    #   "Malformed ONE Store purchase data" 로 떨어져 INVALID 로 굳는다(= 영영 지급 불가).
    #   샌드박스로는 못 잡는 차이다. 2026-09-21 상용 호스트 실측으로 확인.
    developerPayload: Optional[str] = ""
    quantity: int = 1

    @property
    def json_data(self) -> dict:
        """`receipt.data` 에 합쳐 넣을 형태. JSONB 라 enum 은 정수로 편다."""
        return self.model_dump(mode="json")


class ApplePurchaseSchema(BaseSchema):
    transactionId: str
    originalTransactionId: str
    bundleId: str
    productId: str
    purchaseDate: datetime
    originalPurchaseDate: datetime
    quantity: int
    type: str
    inAppOwnershipType: str
    signedDate: datetime
    environment: str
    transactionReason: str
    storefront: str
    storefrontId: str

    @property
    def json_data(self) -> dict:
        data = self.model_dump()
        data["purchaseDate"] = data["purchaseDate"].timestamp()
        data["originalPurchaseDate"] = data["originalPurchaseDate"].timestamp()
        data["signedDate"] = data["signedDate"].timestamp()
        return data


class WebPurchaseSchema(BaseSchema):
    orderId: str  # payment_intent id (pi_xxx)
    productId: int  # metadata에서 추출
    purchaseDate: datetime  # created timestamp
    amount: int  # 센트 단위
    currency: str
    status: str  # succeeded, requires_payment_method, etc
    paymentMethod: Optional[str] = None
    metadata: Dict[str, str] = {}  # Stripe metadata
    livemode: bool = False

    @property
    def json_data(self) -> dict:
        data = self.model_dump()
        data["purchaseDate"] = data["purchaseDate"].timestamp()
        return data


class V8PurchaseSchema(BaseSchema):
    """V8(VX) 판매 재조회 결과 — `WebPurchaseSchema` 의 자리. 영수증 data 에 합쳐 남긴다(결제 수단 구분: currency='VX')."""

    orderId: str  # v8:<verseId>:<saleId>
    saleId: str
    productId: int  # IAP Product.id
    sku: str  # V8 productId = google_sku
    purchaseDate: datetime
    amount: int  # VX 정수(단가 × 수량, 수량은 1 만 허용)
    currency: str = "VX"
    status: str
    stage: Optional[str] = None
    verseId: str
    v8Account: str

    @property
    def json_data(self) -> dict:
        data = self.model_dump()
        data["purchaseDate"] = data["purchaseDate"].timestamp()
        return data


@dataclass
class FreeReceiptSchema:
    sku: str
    agentAddress: str
    avatarAddress: str
    store: Store
    planetId: Union[str, PlanetID]

    def __post_init__(self):
        # Reformat address to starts with `0x`
        if self.agentAddress:
            self.agentAddress = format_addr(self.agentAddress)
        if self.avatarAddress:
            self.avatarAddress = format_addr(self.avatarAddress)

        # Parse planet
        if isinstance(self.planetId, str):
            self.planetId = PlanetID(bytes(self.planetId, "utf-8"))


@dataclass
class SimpleReceiptSchema:
    data: Union[str, Dict, object]
    store: Optional[Store] = None

    # Google / ONE Store (봉투 모양이 같다)
    payload: Optional[Dict] = None
    order: Optional[Dict] = None

    # Apple

    def __post_init__(self):
        # Parse purchase data to JSON
        if isinstance(self.data, str):
            self.data = json.loads(self.data)

        if not self.store:
            if "AppleAppStore" in self.data.get("Store", ""):
                self.store = Store.APPLE
            elif "GooglePlay" in self.data.get("Store", ""):
                self.store = Store.GOOGLE
            elif "WebPayment" in self.data.get("Store", ""):
                self.store = Store.WEB
            elif "V8Payment" in self.data.get("Store", ""):
                # V8 VX 결제 — 웹훅 처리(app/api/v8.py)가 만드는 봉투. store 는 보통 명시로 들어온다(V8/V8_TEST).
                self.store = Store.V8
            elif "OneStore" in self.data.get("Store", ""):
                # 봉투 문자열이 상용/검증 환경 동일이라 여기서 둘을 구분할 수 없다. 그래서
                # ONESTORE 하나뿐이고, 환경 분리는 배포별 credential 로 한다(enums.py 참조).
                self.store = Store.ONESTORE
            else:
                self.store = Store.TEST

        # 원스토어 봉투는 Google 과 같은 모양이다: Payload 안이 {json, signature} 이고
        # json 이 구매 데이터다(클라이언트 `BuildOneStoreReceipt`). 그래서 분기를 공유한다.
        if self.store in (Store.GOOGLE, Store.GOOGLE_TEST, Store.ONESTORE):
            self.payload = json.loads(self.data["Payload"])
            self.order = json.loads(self.payload["json"])
        elif self.store in (Store.APPLE, Store.APPLE_TEST):
            pass
        elif self.store in (Store.WEB, Store.WEB_TEST, Store.V8, Store.V8_TEST):
            # Web/V8 payment data is already in the correct format
            pass
        elif self.store == Store.TEST:
            # No further action
            pass


@dataclass
class ReceiptSchema(SimpleReceiptSchema):
    agentAddress: Optional[str] = None
    avatarAddress: Optional[str] = None
    planetId: Union[str, PlanetID] = None

    def __post_init__(self):
        super().__post_init__()

        # Reformat address to starts with `0x`
        if self.agentAddress:
            self.agentAddress = format_addr(self.agentAddress)
        if self.avatarAddress:
            self.avatarAddress = format_addr(self.avatarAddress)

        if isinstance(self.planetId, str):
            self.planetId = PlanetID(bytes(self.planetId, "utf-8"))


class FullReceiptSchema(BaseSchema):
    store: Store
    uuid: UUID
    order_id: str
    # ⚠️ `product.voucher_ticket_list` 는 여기선 **언제나 빈 리스트**다(상품 조회 API 만 채운다).
    #    "이 결제는 복권이 안 나갔다"로 읽지 말 것 — 매핑의 진실은 `GET /api/admin/product-voucher-grants`,
    #    발급의 진실은 voucher_grant_outbox 다. 자세한 사정은 schemas/product.py 의 해당 필드 주석.
    product: Optional[SimpleProductSchema] = None
    agent_addr: str
    avatar_addr: str
    status: ReceiptStatus
    tx_id: Optional[str] = None
    tx_status: Optional[TxStatus] = None
    purchased_at: datetime
    updated_at: datetime
    planet_id: PlanetID

    class Config:
        from_attributes = True


class ReceiptDetailSchema(BaseSchema):
    store: Store
    uuid: UUID
    order_id: str
    status: ReceiptStatus
    tx_id: Optional[str] = None
    tx_status: Optional[TxStatus] = None
    planet_id: PlanetID
    mileage_change: int
    mileage_result: int

    class Config:
        from_attributes = True


class RefundedReceiptSchema(BaseSchema):
    store: Store
    uuid: UUID
    order_id: str
    status: ReceiptStatus
    tx_id: Optional[str] = None
    tx_status: Optional[TxStatus] = None
    agent_addr: Optional[str] = None
    purchased_at: datetime
    updated_at: datetime
    planet_id: PlanetID

    class Config:
        from_attributes = True


class PurchaseHistoryProductSchema(BaseSchema):
    id: int
    name: str
    google_sku: str = ""
    apple_sku: str = ""
    apple_sku_k: str = ""
    price_list: list[PriceSchema] = Field(default_factory=list)

    class Config:
        from_attributes = True


class PurchaseHistorySchema(BaseSchema):
    uuid: UUID
    agent_addr: str
    purchased_at: datetime
    status: ReceiptStatus
    product: PurchaseHistoryProductSchema

    class Config:
        from_attributes = True
