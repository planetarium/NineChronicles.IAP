from enum import Enum, IntEnum

# WARNING: Please match all maps with iap/frontend/src/const.js
#  Mismatch can lead frontend error


class PackageName(Enum):
    """
    # PackageName
    ---
    """
    NINE_CHRONICLES_M = "com.planetariumlabs.ninechroniclesmobile"
    NINE_CHRONICLES_K = "com.planetariumlabs.ninechroniclesmobilek"
    NINE_CHRONICLES_WEB = "com.planetariumlabs.ninechroniclesweb"
    #: V8(Verse8) 플랫폼 안 9c 웹 게임 — VX 결제(`Store.V8`). 결제 수단 구분은 store 가 하고,
    #:   이 값은 영수증 `package_name`·CDN 호스트 선택(`cdn_host_map`)에만 쓴다.
    NINE_CHRONICLES_V8 = "com.planetariumlabs.ninechroniclesv8"


class Currency(Enum):
    """
    # Currency
    ---
    Currencies that are used inside Nine Chronicles.

    - **`NCG`**

        NCG is 9c's main in-game token.

    - **`CRYSTAL`**

        CRYSTAL is token that is used to combine items.

    - **`GARAGE`**

        `GARAGE` is token that is used to load fungible assets/fungible items into garage from balance/inventory.
    """
    NCG = "NCG"
    CRYSTAL = "CRYSTAL"
    GARAGE = "GARAGE"


class Store(IntEnum):
    """
    # Store type
    ---

    - **0: `TEST`**

        This is store type to test. This store only works on debug mode.
        When you request receipt validation with this type of store, validation process will be skipped.

    - **1: `APPLE` (Appstore)**

        This is `production` apple appstore.
        This type of store cannot verify receipt created from sandbox appstore.

    - **2: `GOOGLE` (Play store)**

        This is `production` google play store.
        This type of store cannot verify receipt created from sandbox play store.

    - **3: `WEB` (Web payment)**

        This is `production` web payment store.
        This type of store validates receipts through external payment service API.

    - **4: `ONESTORE` (ONE Store)**

        This is ONE Store (Korean android store).

        NOTE: this member has no `*_TEST` twin, unlike every store above. Nothing
        could set one -- the client sends no store on `/purchase/request` and the
        receipt envelope reads `"OneStore"` in both environments, so the server
        cannot tell them apart.

        It does not need one either. ONE Store issues a single client_id /
        client_secret per app; the environments are separate *hosts*
        (`sbpp.onestore.net` sandbox, `iap-apis.onestore.net` production) holding
        separate purchase records, and an AccessToken from one is not valid
        against the other. So the split is a per-deployment host setting: internal
        points at the sandbox, mainnet at production. That fails closed -- a
        sandbox purchase does not exist on the production host, so mainnet cannot
        validate it and rejects it instead of paying out. (`GOOGLE_TEST` exists
        because Google validates license-tester purchases with the very same
        production credential, which is not the situation here.)

        If a production deployment ever has to validate sandbox purchases, add
        `ONESTORE_TEST = 95` back (94 is taken by `REDEEM`, so the `N` / `N + 90`
        pairing does not hold here) together with a client that sends it.

    - **91: `APPLE_TEST` (Sandbox appstore)**

        This is `sandbox` apple appstore.
        This type of store cannot verify receipt created from production appstore.

    - **92: `GOOGLE_TEST` (Sandbox play store)**

        This is `sandbox` google play store.
        This type of store cannot verify receipt created from production play store.

    - **93: `WEB_TEST` (Test web payment)**

        This is `test` web payment store.
        This type of store only works on debug mode for testing web payment integration.

    - **94: `REDEEM` (Redeem code)**

        This is redeem code store type.
        This type of store is used for redeem code purchases.

    - **5: `V8` (Verse8 VX payment)**

        VX(Verse8 platform currency) payment made inside the Verse8 platform. The Verse8
        platform opens the payment dialog and deducts VX; IAP learns about it from the
        Verse8 external-delivery webhook (`/api/v8/webhook`, HMAC signed) and re-checks the
        sale against the Verse8 sales API before delivering. Price rows: `Price(store=V8,
        currency='VX')`. `order_id` = `v8:<verseId>:<saleId>`.

    - **95: `V8_TEST` (Verse8 VX payment, non-mainnet)**

        Same flow on internal/test deployments (the `WEB_TEST` counterpart). Chosen by the
        deployment stage, not by the client. (95 was only mentioned as a possible future
        `ONESTORE_TEST` in the note above; that member was never added — if it is ever
        needed it takes 96.)
    """
    TEST = 0
    APPLE = 1
    GOOGLE = 2
    WEB = 3
    ONESTORE = 4
    APPLE_TEST = 91
    GOOGLE_TEST = 92
    WEB_TEST = 93
    REDEEM = 94
    V8 = 5
    V8_TEST = 95


class ProductType(Enum):
    """
    # ProductType
    ---
    Flag to represent the type of product.
    User can buy product via eligible type according to product type.

    - **`IAP`** : Can buy this through IAP store
    - **`FREE`** : Can buy this freely
    - **`MILEAGE`** : Can buy this product with mileage
    """
    IAP = "IAP"
    FREE = "FREE"
    MILEAGE = "MILEAGE"


class ReceiptStatus(IntEnum):
    """
    Receipt Status
    ---
    This enum represents current validation status of receipt.

    - **0: `INIT`**

        First state of receipt. When the validation request comes, data is saved with this status.

    - **1: `VALIDATION_REQUEST`**

        The IAP service requests receipt validation to google/apple and waiting for response.
        If receipt status stuck on this status, that means no response received from google/apple.

    - **10: `VALID`**

        Receipt validation succeed.
        The IAP service send message to create transaction. Please check transaction status to check.

    - **20: `REFUNDED_BY_ADMIN`**

        Receipt has been refunded by administrator.
        This occurs due to lack of garage stock or server-side failure.
        This status does not make any penalty to buyer.

    - **91: `INVALID`**

        Receipt validation failed.
        The IAP service will return exception and no transaction will be created.

    - **92: `REFUNDED_BY_BUYER`**

        Receipt has been refunded by buyer.
        If a receipt is refunded by buyer, it can cause halting Mead.

    - **93: `PURCHASE_LIMIT_EXCEED`**

        Purchase limit reached for the daily/weekly limit existing product.

    - **94: `TIME_LIMIT`**

        Purchase timestamp is not between target product's open/close timestamp.
        This purchase is executed in appstore, so admin should refund this purchase in manual.

    - **95: `REQUIRED_LEVEL`**

        Does not met required level to get this product.

    - **96: `NOT_ENOUGH_MILEAGE`**

        Not enough mileage to purchase this product

    - **99: `UNKNOWN`**

        An unhandled error case. This is reserve to catch all other errors.
        If you see this status, please contact with administrator.

    """
    INIT = 0
    VALIDATION_REQUEST = 1
    VALID = 10
    REFUNDED_BY_ADMIN = 20
    INVALID = 91
    REFUNDED_BY_BUYER = 92
    PURCHASE_LIMIT_EXCEED = 93
    TIME_LIMIT = 94
    REQUIRED_LEVEL = 95
    NOT_ENOUGH_MILEAGE = 96
    UNKNOWN = 99


class TxStatus(IntEnum):
    """
    # Transaction Status
    ---
    Transaction status from IAP service to buyer to send purchased items.

    - **1: `CREATED`**

        The transaction is created, successfully signed and ready to stage.

    - **2: `STAGED`**

        The transaction is successfully stated into the chain.

    - **10: `SUCCESS`**

        The transaction is successfully added to block.

    - **91: `FAILURE`**

        The transaction is failed.

    - **92: `INVALID`**

        The transaction is invalid.
        If you see this status, please contact to administrator.

    - **93: `NOT_FOUND`**

        The transaction is not found in chain.

    - **94: `FAIL_TO_CREATE`**

        Transaction creation is failed.
        If you see this status, please contact to administrator.

    - **99: `UNKNOWN`**

        An unhandled error case. This is reserve to catch all other errors.
        If you see this status, please contact with administrator.

    """
    CREATED = 1
    STAGED = 2
    SUCCESS = 10
    FAILURE = 91
    INVALID = 92
    NOT_FOUND = 93
    FAIL_TO_CREATE = 94
    UNKNOWN = 99


class GarageActionType(IntEnum):
    """
    # Garage action type
    ---

    - **1: `LOAD`**

        Represents `LoadIntoMyGarages` action.

    - **2: `DELIVER`**

        Represents `DeliverToOthersGarages` action.

    - **3: `UNLOAD`**

        Represents `UnloadFromMyGarages` action.

    """
    LOAD = 1
    DELIVER = 2
    UNLOAD = 3


# GOOGLE
class GooglePurchaseState(IntEnum):
    PURCHASED = 0
    CANCELED = 1
    PENDING = 2


class GoogleConsumptionState(IntEnum):
    YET_BE_CONSUMED = 0
    CONSUMED = 1


# ONE STORE
class OneStorePurchaseState(IntEnum):
    """https://onestore-dev.gitbook.io/dev/tools/billing/v21/serverapi

    Google 과 달리 PENDING 이 없다 — 0(구매완료) / 1(취소완료) 둘뿐이다.
    """

    PURCHASED = 0
    CANCELED = 1


class OneStoreConsumptionState(IntEnum):
    YET_BE_CONSUMED = 0
    CONSUMED = 1


class OneStoreAckState(IntEnum):
    YET_TO_BE_ACKNOWLEDGED = 0
    ACKNOWLEDGED = 1


class GooglePurchaseType(IntEnum):
    TEST = 0  # Purchase from license testing account
    PROMO = 1  # Purchase using promo code
    REWARDED = 2  # Watching video instead of paying


class GoogleAckState(IntEnum):
    YET_BE_ACKNOWLEDGED = 0
    ACKNOWLEDGED = 1


class ProductAssetUISize(Enum):
    """
    # ProductAssetUISize

    Size of product in client UI.
    Format of {width}x{height}.

    - **1x1**: Width 1 * Height 1
    - **1x2**: Width 1 * Height 2
    - **1x3**: Width 1 * Height 3
    - **1x4**: Width 1 * Height 4
    - **2x1**: Width 2 * Height 1
    - **2x2**: Width 2 * Height 2
    - **2x3**: Width 2 * Height 3
    - **2x4**: Width 2 * Height 4
    - **3x1**: Width 3 * Height 1
    - **3x2**: Width 3 * Height 2
    - **3x3**: Width 3 * Height 3
    - **3x4**: Width 3 * Height 4
    - **4x1**: Width 4 * Height 1
    - **4x2**: Width 4 * Height 2
    - **4x3**: Width 4 * Height 3
    - **4x4**: Width 4 * Height 4
    """
    ONE_BY_ONE = "1x1"
    ONE_BY_TWO = "1x2"
    ONE_BY_THREE = "1x3"
    ONE_BY_FOUR = "1x4"
    TWO_BY_ONE = "2x1"
    TWO_BY_TWO = "2x2"
    TWO_BY_THREE = "2x3"
    TWO_BY_FOUR = "2x4"
    THREE_BY_ONE = "3x1"
    THREE_BY_TWO = "3x2"
    THREE_BY_THREE = "3x3"
    THREE_BY_FOUR = "3x4"
    FOUR_BY_ONE = "4x1"
    FOUR_BY_TWO = "4x2"
    FOUR_BY_THREE = "4x3"
    FOUR_BY_FOUR = "4x4"


class ProductRarity(Enum):
    """
    # ProductRarity

    Rarity of this product.
    Rarity is used to show bg color in client.
    You can find this in Lib9c ([Lib9c/Model/EnumType/Grade.cs](https://github.com/planetarium/lib9c/blob/main/Lib9c/Model/EnumType/Grade.cs))

    - **Normal**: Normal. BG color: gray
    - **Rare**: Rare. BG color: green
    - **Epic**: Epic. BG color: blue
    - **Unique**: Unique. BG color: yellow
    - **Legendary**: Legendary. BG color: purple
    """
    NORMAL = "Normal"
    RARE = "Rare"
    EPIC = "Epic"
    UNIQUE = "Unique"
    LEGENDARY = "Legendary"


class PurchaseSignalStatus(IntEnum):
    """
    # Purchase signal status
    ---

    클라이언트가 결제 성공 직후 `/api/purchase/log`로 알려온 신호의 처리 상태.
    신호는 "스토어 결제는 성립했다"는 주장일 뿐이며, 대응하는 `Receipt`가
    생겼는지를 배치가 사후 확인한다.

    - **0: `RECEIVED`** 신호 수신, 아직 확인 전
    - **10: `MATCHED`** 대응 영수증 확인됨 (정상 경로)
    - **20: `COMPLETED`** 영수증이 없어 서버가 대신 완결시킴
    - **91: `UNRESOLVED`** 영수증이 없는데 서버도 완결 불가 (지급 대상 불명 등)
    - **92: `VOIDED`** 스토어에서 이미 취소/환불된 결제
    - **93: `FAILED`** 처리 중 오류
    """

    RECEIVED = 0
    MATCHED = 10
    COMPLETED = 20
    UNRESOLVED = 91
    VOIDED = 92
    FAILED = 93


class PlanetID(bytes, Enum):
    ODIN = b"0x000000000000"
    HEIMDALL = b"0x000000000001"
    IDUN = b"0x000000000002"
    THOR = b"0x000000000003"

    ODIN_INTERNAL = b"0x100000000000"
    HEIMDALL_INTERNAL = b"0x100000000001"
    IDUN_INTERNAL = b"0x100000000002"
    THOR_INTERNAL = b"0x100000000003"


class VoucherGrantStatus(IntEnum):
    """(PLD-1468) NCG Voucher 아웃박스 상태 — 포탈 발급/회수 멱등·재시도 추적."""

    PENDING = 0  # grant 대기/진행
    GRANTED = 1  # 포탈 grant 성공
    REVOKE_PENDING = 2  # 환불 감지, revoke 대기
    REVOKED = 3  # 포탈 revoke 성공
    FAILED = 4  # 재시도 소진(수동 개입)


class GrantStatus(IntEnum):
    """
    (PLD-1564) 영수증 없는 범용 지급 아웃박스 상태 — 포탈 포인트샵 등 무상 지급의 멱등·재시도 추적.

    `VoucherGrantStatus` 의 형제지만 방향이 반대다(그쪽은 IAP→포탈, 이쪽은 포탈→체인).
    권위 있는 "왜 줬나"(포인트 차감·추첨 결과)는 포탈에 있고, 이 상태는 "온체인에 넣었나"만 말한다.

    - **0: `PENDING`** 아웃박스 행 생성됨. tx 미전송 또는 전송 후 확정 대기
    - **1: `GRANTED`** tx_status == SUCCESS. `granted_at` 세팅(종단)
    - **2: `FAILED`** 재시도 소진(attempts >= MAX) 또는 tx FAILURE/INVALID 확정(종단)

    포탈은 PENDING 을 계속 폴링하고 GRANTED 에서만 주문을 확정한다. FAILED 는 포탈이 자동 환급한다
    (IAP 는 환급하지 않는다 — 포인트 원장은 포탈 소유).
    """

    PENDING = 0
    GRANTED = 1
    FAILED = 2


class V8OrderStatus(IntEnum):
    """
    V8(VX) 결제 주문(`v8_order`) 상태. 주문은 게임이 결제 창을 열기 **전에** `/api/v8/intent` 로
    만든다(V8 알림에는 9c 아바타가 없어서 누구에게 줄지를 미리 묶어 둔다).

    - **0: `PENDING`** 주문 생성, 결제 알림 대기
    - **5: `PAID`** 결제 알림과 V8 판매가 이 주문에 붙음(지급 진행 중)
    - **10: `DELIVERED`** 영수증 VALID — 지급 메시지 발행(무료·마일리지 상품은 생성 즉시)
    - **20: `CANCELED`** 같은 (V8 계정, 상품)의 새 주문으로 대체됨
    - **30: `EXPIRED`** 결제 대조 시간(30분)이 지남
    - **40: `NEEDS_REVIEW`** 지급 메시지 발행을 시도한 뒤 결과가 확정되지 않은 채 멈췄다(발행됐는지 모름) —
      다시 발행하지도 환불하지도 않고 운영 확인(`GET /api/admin/v8/health`)으로 넘긴다
    - **90: `REFUND_REQUESTED`** 지급 거절 → V8 환불을 부르기 직전 커밋한 상태. 재처리는 V8 판매의 `refundedAt` 으로 판정한다
    - **91: `FAILED`** 지급 거절(한도·기간·레벨·금액 불일치 등) — 환불 결과는 아래 둘
    - **92: `REFUNDED`** 지급 거절 뒤 V8 환불 API 성공(또는 판매가 이미 환불됨)
    - **93: `REFUND_FAILED`** 지급 거절 뒤 V8 환불 실패(운영 확인 필요)
    """

    PENDING = 0
    PAID = 5
    DELIVERED = 10
    CANCELED = 20
    EXPIRED = 30
    NEEDS_REVIEW = 40
    REFUND_REQUESTED = 90
    FAILED = 91
    REFUNDED = 92
    REFUND_FAILED = 93
