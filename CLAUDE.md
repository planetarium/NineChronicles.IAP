# NineChronicles.IAP

Nine Chronicles 인앱결제(IAP) 백엔드. 스토어 영수증을 검증하고, 결제된 상품을 온체인 `grant_items` 트랜잭션으로 유저에게 지급한다. 마일리지/리딤코드/Web 결제(Stripe)도 함께 처리.

- **배포 도메인:**
  - 운영(mainnet, 9c-main): `iap-api.9c.gg` · 백오피스 `iap-backoffice.9c.gg`
  - 사내(internal, 9c-internal): `iap-internal-api.9c.gg` · 백오피스 `iap-internal-backoffice.9c.gg`
  - 배포 도메인의 진실 소스는 `9c-infra` 레포의 `9c-main/external-services/values.yaml` · `9c-internal/external-services/values.yaml`.

> ⚠️ README.md 는 과거 AWS Lambda/CDK 시절 구조(`common/`, `iap/`, `worker/`) 기준이라 현재와 다르다. **이 문서가 현재 구조 기준의 진입점.**

## 스택

- Python 3.11 · FastAPI · SQLAlchemy 2.0 · Alembic
- Celery (큐: `product_queue`) · 브로커: RabbitMQ · 결과 백엔드: Redis
- PostgreSQL
- Frontend: SvelteKit + Vite + Tailwind (백오피스/영수증 조회)
- AWS KMS (TX 서명), S3 / Cloudflare R2 (상품 이미지)
- 헤드리스 GraphQL (TX staging, 잔액/논스 조회)

## 구조 (`apps/` 모노레포)

| 컴포넌트 | 진입점 | 역할 |
|---|---|---|
| [apps/api](apps/api) | FastAPI | 영수증 검증, 상품/가격 조회, 구매 요청, 관리자 API. `Dockerfile.Api` |
| [apps/worker](apps/worker) | Celery worker | `grant_items` TX 작성/서명/스테이징, nonce 관리, Tx 상태 모니터링, 환불 추적. `Dockerfile.Worker` |
| [apps/shared](apps/shared) | 라이브러리 | DB 모델, enum(PlanetID/Store/PackageName), 스토어 검증기, lib9c 헬퍼, GraphQL/KMS 유틸 |
| [apps/frontend](apps/frontend) | SvelteKit | 영수증 조회 백오피스 UI |

로컬은 `docker-compose.yml` 로 postgres + rabbitmq + redis + api + worker 한 번에 띄움.

## 핵심 DB 모델 ([apps/shared/shared/models/](apps/shared/shared/models/))

- `Product` ([product.py](apps/shared/shared/models/product.py)) — 상품 마스터. `apple_sku` / `apple_sku_k` / `google_sku`, 일/주/계정 구매 제한, 오픈/마감 시각, 마일리지 보상, 카테고리·가격 관계. `fav_list` (FungibleAssetProduct), `fungible_item_list` (FungibleItemProduct) 로 지급 내용 정의
- `Receipt` ([receipt.py](apps/shared/shared/models/receipt.py)) — 영수증/주문. `store` (Apple/Google/Web/Redeem ±Test), `status` (INIT → VALIDATION_REQUEST → VALID), `tx_status` (CREATED → STAGED → SUCCESS), `planet_id`, `agent_addr`/`avatar_addr`, `mileage_change`. `get_user_receipts_by_month` 헬퍼
- `Mileage` ([mileage.py](apps/shared/shared/models/mileage.py)) — 유저 누적 마일리지
- `Voucher` ([voucher.py](apps/shared/shared/models/voucher.py)) — 리딤 코드
- `Category`, `Price` — 상품 분류/가격 (스토어·통화별)
- `FungibleAssetProduct` — 상품에 묶인 FAV (NCG, CRYSTAL, SOULSTONE 등). `ticker` 컬럼에 온체인 포맷(`FAV__CRYSTAL` 등)을 그대로 저장 (런타임 변환 아님)
- `FungibleItemProduct` — 상품에 묶인 아이템. `fungible_item_id` 컬럼에 `Item_NT_{...}` 형태를 그대로 저장. `sheet_item_id`는 별도 메타데이터

## 주요 API ([apps/api/app/api/](apps/api/app/api/))

### Product ([product.py](apps/api/app/api/product.py))
- `GET /api/product` — 카테고리별 상품. `planet_id`, `agent_addr` 기준 구매 제한 적용. **`catalog=cash|point`(기본 `cash`)** — 기본은 현금 상품만이고 포인트샵 전용 상품(`product.point_shop_grantable=true`)은 `catalog=point` 로만 나온다 (PLD-1575)
- `GET /api/product/all` — 전체 상품 (캐시 1h)

### Purchase ([purchase.py](apps/api/app/api/purchase.py))
- `POST /api/purchase/request` — 결제 영수증 받아 `Receipt` 생성 + 큐 발행
- `POST /api/purchase/free` — 무료 상품 지급
- `POST /api/purchase/retry` — 실패 구매 재시도
- `GET /api/purchase/log` — 유저 구매 이력
- `GET /api/purchase/invalid-receipt-count` — 검증 실패 영수증 수

### Validate ([validate.py](apps/api/app/api/validate.py))
- `POST /api/validate` — 영수증 검증 (Apple/Google/Stripe 라우팅)

### Redeem ([redeem.py](apps/api/app/api/redeem.py))
- `POST /api/redeem-codes/redeem` — 리딤 코드 사용

### Mileage / L10n
- 마일리지 잔액·사용, 다국어 문자열 조회

### Admin ([admin.py](apps/api/app/api/admin.py))
> 상품/가격/재화 등록은 운영자가 `9C_IAP_list` 시트를 작성 → **NineChronicles.Backoffice** "IAP 상품 임포트" UI가 아래 import 엔드포인트들을 호출하는 흐름.
- `GET /api/admin/products` · `POST /api/admin/products/import` — 상품 일괄 CSV 임포트 (목록 응답은 `AdminProductSchema` = 유저용 + `point_shop_grantable`)
- `POST /api/admin/products/categories/import` · `/api/admin/products/fungible-assets/import` · `/api/admin/products/fungible-items/import`
- `POST /api/admin/prices/import`
- `GET /api/admin/receipts` — 영수증 검색
- `GET /api/admin/user-receipts/courage-pass` — 용기 패스 구매 여부 확인 (SeasonPass 연계)
- `GET /api/admin/user-receipts/non-pass-amount`
- `GET /api/admin/stats/product-sales?year=YYYY&month=MM` — **월간 토큰 판매량 집계** (UTC 기준, mainnet 행성만). 응답: `{ planets: { odin: [TokenSales], heimdall: [...] } }`. 최근에 추가됨 (PR #466)
- `POST /api/admin/r2/product` · `POST /api/admin/s3/product` — 상품 이미지 업로드
- `POST /api/admin/r2/images` · `POST /api/admin/s3/images` — 상품 이미지 일괄 업로드. 투명한 부분이 없는 PNG 는 올릴 때 JPG 로 압축한다(이름은 `.png` 그대로, [image.py](apps/api/app/utils/image.py))

### V8 VX 결제 ([v8.py](apps/api/app/api/v8.py)) — Verse8 플랫폼 안 9c 웹 게임
- `POST /api/v8/intent` — 결제 전 주문(`v8_order`). 인증 `X-V8-Auth`(g2-sync 게임 토큰, 서명자 `API_V8_GAME_TOKEN_SIGNER` — V8 계정만 증명) + `Authorization`(요청자 증명 — 9c agent 의 ES256K 유저 토큰, [requester_auth.py](apps/api/app/requester_auth.py). **무료·마일리지 상품은 설정과 무관하게 늘 강제**(없으면 401 `REQUESTER_UNAUTHORIZED`, 남의 키 403 `REQUESTER_FORBIDDEN`), 유료는 `require_requester_auth_for_purchase` 설정을 따름). 결제 전에 아바타가 agent 의 유도 주소인지(400 `AVATAR_NOT_DERIVED`)·노드상 그 agent 소유인지(403 `AVATAR_NOT_OWNED`/400 `AVATAR_NOT_FOUND`/조회 실패 503 `AVATAR_LOOKUP_FAILED`) 강제(유료 포함), 상품·기간·게임 상점 카탈로그(켜진 카테고리 + 현금 카탈로그 — [catalog.py](apps/api/app/catalog.py), `GET /api/product` 와 같은 기준, 밖이면 `NOT_IN_CATALOG`)·요구 레벨·한도(지급과 같은 기준 — 시즌패스는 account_limit 만 아바타 기준, 그 밖은 하루·주간·누적 에이전트 기준)·고정 SKU 시즌패스 아바타당 시즌당 1회(`count_granted_for_avatar`, 시즌 못 정하면 503 `SEASON_UNAVAILABLE`/400 `NOT_BUYABLE`)·같은 (V8 계정, 상품) 대기 주문 1개(5분). 무료·마일리지 상품은 여기서 바로 지급(store=V8)
- `POST /api/v8/webhook` — g2-sync 외부 전달(EXTERNAL_ONLY). HMAC `hex(HMAC-SHA256(secret, "<ts>.<rawBody>"))` ±300초, `eventId` 멱등(`v8_event`), V8 판매 조회는 잠금 밖 1회, (계정, 상품) 잠금, 주문 대조(`clientReference` 주문 우선 — **다른 계정**의 주문이면 지급·환불 없이 보류(needs_review, 재처리 `refund_held` 가 환불), 같은 계정의 다른 상품·verse 주문이면 예전 대조로. 없으면 (verse, 계정, 상품, 시간). `purchaseId` 판매가 이미 다른 경로에서 처리됐으면 `sale_already_handled` 로 닫음. 재시도는 event_id 로 PAID 주문 이어 감) → 내부 `_request_product(store=V8/V8_TEST, V8Delivery)` → 거절이면 커밋 뒤 V8 환불 API. 처리 끝·영구 실패 200, 일시 오류 503(V8 재시도)
- ⚠️ 공개 `/api/purchase/request`·`/retry` 는 store=V8·V8_TEST 를 거부한다(웹훅 전용). 영수증 `order_id`(v8:<verse>:<saleId>)는 두 라벨 합쳐 유일, 판매 id 는 주문·이벤트(환불 포함)에 유일하게 남는다
- `GET /api/v8/orders/{id}` · `POST /api/v8/orders/{id}/cancel` — 같은 토큰 계정만
- 가격: `Price(store=V8, currency='VX')` = round(USD×100) — `POST /api/admin/prices/v8/sync?dry_run=` 로 맞춘다(가격 CSV 임포트에 store=V8 행도 가능). WEB(스트라이프) 금액 대조·지출 금액 합산은 VX 행을 뺀다
- V8 상점 상품: `POST /api/admin/v8/products/sync?dry_run=true&verse_id=<API_V8_VERSES 의 verse>[&product_ids=3,8][&skus=g_single_ap01,g_pkg_starter01][&verbose=true]`([v8_shop_sync.py](apps/api/app/api/v8_shop_sync.py), 규칙 [v8_shop.py](apps/shared/shared/utils/v8_shop.py)) — IAP 상품을 V8 `vx-shop-items` 로 맞춘다(소유자 토큰, IAP DB 는 읽기만). **드라이런(기본) → 결과 확인 → `dry_run=false`**. 상품별 `action`(create/update/deactivate/skip/unchanged)·`changes`(필드별 from→to)·`reason`, 적용 시 `result`·`failed`, 필터 없을 때 `v8_only`(V8 에만 있는 항목, 보고만). 바뀔 것이 없으면 V8 쓰기 호출 없음(멱등). **언제**: 상품 활성·기간·한도를 바꾼 뒤, `prices/v8/sync` 로 VX 가격을 바꾼 뒤
  - 규칙: productId=google_sku, price=`Price(V8,VX)`(없거나 0 이면 `no_v8_price` — 만들지 않고, V8 에 켜져 있으면 끈다 → 가격 동기화 먼저), stock 9,999,999(100만 아래로 줄면 다시 채움), metadata `{"iapProductId":N}`, 기간=open/close 시각, 계정 한도→maxPurchasePerUser, 캐릭터 한도(시즌패스 상품의 account_limit — IAP 가 아바타로 셈)→×3, 둘 다면 작은 값, 하루 한도→maxPurchasePerPeriod·purchasePeriodDays=1, **주간 한도는 V8 에 안 넣음**. 비활성·기간 종료·무료/마일리지는 V8 에 있으면 isActive=false(삭제 안 함), 없으면 만들지 않음. V8 에서 보관(archived)된 항목은 skip(사람이 처리). 같은 SKU 상품이 여럿이면 판매 중인 하나를 따르고(둘 이상 판매 중이면 모두 skip `duplicate_sku`), 범위를 줘도 범위 밖 같은 SKU 상품까지 보고 판단한다
  - 게임 상점 카탈로그 밖(꺼진 카테고리뿐·포인트샵 전용) 상품은 `not_in_catalog` — 올리지 않고 V8 에 켜져 있으면 끈다
  - ⚠️ **V8 상점(소유자 화면·API)에서 상품·가격·구매 제한을 손으로 고치지 말 것** — 다음 동기화가 IAP 값으로 덮어쓴다. 바꿀 건 IAP 상품·가격에서 바꾸고 동기화한다
  - ⚠️ V8 `PUT` 은 `purchaseConstraints` 를 빼면 기존 제한을 지운다 → 수정·비활성 때 늘 같이 보낸다. V8 공개 목록은 100개까지라 필터 없이 돌리기 전에 드라이런으로 개수 확인. V8 에서 손으로 끈 항목도 IAP 가 판매 중이면 다시 켠다(드라이런에 `isActive False→True`). V8 호출은 상품마다 순서대로라 큰 첫 적용은 응답이 끊길 수 있다 — 서버 쪽은 계속 돌고 다시 돌려도 안전(드라이런으로 확인)
  - 인터널 시험(두 상품만): `curl -X POST "$IAP/api/admin/v8/products/sync?dry_run=true&verse_id=$VERSE&skus=g_single_ap01,g_pkg_starter01" -H "Authorization: Bearer $(백오피스 JWT)"` → 확인 뒤 `dry_run=false`
- 설정: `API_V8_PAYMENT_ENABLED`(긴급 차단 — **새 주문(intent)만** 막는다. 웹훅 지급·정기 재처리는 계속, 기본 false)·`API_V8_VERSES`·`API_V8_WEBHOOK_SECRET`·`API_V8_API_BASE`·`API_V8_OWNER_TOKEN`·`API_V8_ALLOWED_STAGES`(메인넷 PROD, 인터널 PROD·PREVIEW — 메인넷 stage 는 PREVIEW 를 넣어도 코드가 무시: `config.v8_sale_stages`·`validate_v8_sale(mainnet=)`)·`API_V8_CORS_ORIGINS`
- 같은 이벤트 동시 처리: 웹훅·재처리는 `_request_product` 에 들어가기 전에 이벤트를 조건부 UPDATE 로 선점(`v8_event.result = "delivering:<표>"`, 새 이벤트는 주문 PAID 전환과 같은 커밋). 신선한 선점이 있으면 503 `delivery_in_progress`, 120초(`V8_CLAIM_GRACE_SECONDS`) 넘으면 넘겨받는다. 선점한 처리기는 발행 직전에 이벤트 행을 잠그고 선점이 아직 자기 것인지 다시 본다(넘겨받힌 뒤엔 발행하지 않음). 거절 쪽 쓰기도 같다 — `raise_error` 의 거절 커밋(`_check_v8_claim`, 세션 `info["v8_delivery"]`)과 웹훅의 주문 FAILED·환불(`_renew_claim` — 확인하면서 유예를 새로 잡아 환불 왕복 중 넘겨받지 못하게) 전에 확인하고, 넘겨받혔으면 아무것도 쓰지 않고 503. 일시 오류로 끝나면 자기 선점만 지운다
- 이중 발행 방지: V8 영수증은 지급 부작용 직전 `data.v8PublishAttemptAt` 커밋 → 재시도에서 표시가 있으면 재발행·환불 없음(120초 안 503 `delivery_in_progress`, 뒤엔 주문 `NEEDS_REVIEW`). 발행 호출이 예외면 `v8PublishRaised` 를 더해 재시도가 다시 발행(환불은 계속 금지). **발행을 한 번이라도 시도한 영수증은 환불하지 않는다** — 재검증이 거절하면 NEEDS_REVIEW. 워커는 nonce 잠금 뒤 영수증 행 `FOR UPDATE` 재확인으로 같은 uuid tx 하나만
- 패스 상품: 확실한 미지급(시즌 없음·구성품 없음·시즌패스 지급 전 거절)은 INVALID → VX 환불, 시즌 조회 실패는 지급 전 상태로 남겨 503 재시도, 지급 불확실(5xx 등)은 영수증 VALID+msg·주문 NEEDS_REVIEW(환불 없음, health 노출)
- 환불: 호출 전 `REFUND_REQUESTED` 커밋, 재시도는 판매 `refundedAt` 으로 정산. 판매 조회는 100개씩 `not_before`(서명 시각 − 대조 창 − 60초)까지
- IAP 상품이 아닌 판매(V8 productId 가 어떤 `Product.google_sku` 도 아님 — 같은 verse 상점에 IAP 동기화 밖 항목): 웹훅(`not_iap_sku`, 200)·알림 미도착 스캔 모두 지급도 환불도 하지 않고 보고만. 판매 하나에 이벤트 행 하나(웹훅이면 그 이벤트, 스캔이면 `not-iap:<verse>:<sale>`, result `not_iap_sku`)로 남겨 '쓴 판매'로 만든다 → 스캔이 다시 안 보고 로그 `[V8_NOT_IAP_SKU]` 도 한 번. health `nonIapSales`(ok=false)는 시간 창 없이 확인 안 된 행을 보이고, V8 상점에서 그 항목을 끄고 구매자 처리를 정한 뒤 `POST /api/admin/v8/non-iap-sales/{eventId}/ack?reason=…&dry_run=false`(기본 드라이런)로 내린다(result `not_iap_sku_acked: <사유>`, 행·판매는 남음). 꺼졌거나 기간이 끝난 IAP 상품은 여전히 IAP 상품이다
- 운영(관리자 인증): `GET /api/admin/v8/health`(경보 — 멈춘 PAID·환불 실패·NEEDS_REVIEW·처리 안 된 이벤트·보류 결제·IAP 밖 판매, `reprocess`: 정기 재처리 마지막 성공 시각·요약, 30분(`reprocess_stale_minutes`) 넘게 성공 없으면 `stale`=경보), `POST /api/admin/v8/reprocess?dry_run=true`(기본 드라이런 — 이벤트 재처리, 주문·주문 없는 결제의 환불 실패 재환불, NEEDS_REVIEW 는 tx_status 가 있으면 행 잠금 재확인 뒤 DELIVERED 로 닫고, 없으면 영수증이 지급 전 상태(INIT·VALIDATION_REQUEST)일 때만 유예 뒤 같은 uuid 재발행(최대 5회, 환불 없음). 거절 상태·시즌패스·횟수 초과는 사람 확인, 보류 결제(다른 계정 참조) `refund_held`, 알림이 끝내 안 온 판매는 붙일 주문이 있으면 `deliver_orphan`·없으면 `refund_orphan` — 아래 흐름). 응답·로그 `[V8_REPROCESS]` 에 `summary`(action:result 별 건수)
- **정기 실행**: 워커 beat `iap.v8_reprocess`(10분, [v8_reprocess.py](apps/worker/app/tasks/v8_reprocess.py)) 가 `reprocess?dry_run=false&scheduled=true` 를 부른다. V8 이 설정된 배포(웹훅 비밀·verse)면 결제 스위치와 무관하게 돈다(미설정이면 `skipped=not_configured`). 끝까지 돌면 마지막 성공 시각을 `v8_event` 기록 행(`v8:reprocess:heartbeat`, 스키마 변경 없음)에 남긴다. 중복 실행은 워커·API 양쪽 전용 커넥션 `pg_try_advisory_lock` 이 막음(API 는 다른 재처리가 돌면 `skipped=already_running` — 수동 `dry_run=false` 도 같은 잠금, 수동 드라이런만 잠금 없이). 워커는 공용 큐(동시 1)를 오래 붙잡지 않게 60초만 기다리고(`WORKER_V8_REPROCESS_TIMEOUT_SECONDS`) API 는 끝까지 돈다. 항목 하나가 예외면 그 항목만 `result=error`. 워커 설정 `WORKER_BACKOFFICE_JWT_SECRET`(= `API_BACKOFFICE_JWT_SECRET`, 없으면 건너뜀)·`WORKER_IAP_API_BASE_URL`
- **결제 알림 지연·미도착 시 흐름**:
  1. g2-sync 가 30초×2ⁿ 재시도(maxRetry 5 ≈ 7.5분) — 우리 쪽 일시 오류(503)는 여기서 대부분 끝난다
  2. 알림은 왔는데 끝까지 처리 못 한 것(이벤트 processed_at NULL) → 정기 재처리가 저장 본문으로 다시 처리
  3. 알림이 아예 안 온 판매(우리 DB 에 이벤트 없음): 판매 후 10분(재시도 소진) 뒤 정기 재처리가 V8 판매 목록에서 찾는다 → 같은 verse·계정·상품으로 판매 전 대조 창(30분) 안에 만든 주문(PENDING·EXPIRED·CANCELED, 판매에 참조값이 있으면 그 주문 우선, 참조값 없으면 후보가 **하나뿐일 때만** — 둘 이상이면 `ambiguous_orders` 로 환불)이 있으면 **지급**(`deliver_orphan` — 웹훅과 같은 process_event: 판매 재확인·한도 재검사·`_request_product`, 거절이면 그때 환불). 주문이 없으면 대조 창 + 10분 뒤 **환불**(`refund_orphan`)
  4. 그 뒤에 진짜 알림이 늦게 오면 같은 판매 id 라 `sale_already_handled`(아무것도 안 함). 참조값 없는 예전 본문이면 대조할 판매가 없어 503 → health `unprocessedEvents` 로 보인다 → 판매가 처리됐는지 확인한 뒤 `POST /api/admin/v8/events/{eventId}/close?reason=…&dry_run=false`(기본 드라이런, 지급·환불 진행 중 주문이면 409)로 닫는다
  5. 긴급 차단(`API_V8_PAYMENT_ENABLED=false`) 중에도 정기 재처리는 돈다 — 이미 결제된 건의 지급·환불 재시도·보류 환불이 쌓이지 않는다. 알림 미도착 스캔은 최근 24시간(`orphan_hours`) 판매만 보므로, health `reprocess.stale`(30분 넘게 성공 없음)이 뜨면 워커·API 를 먼저 살린다
  6. 우리 DB 에 본문도 판매 흔적도 없는데 사용자가 결제했다고 하면 V8 판매 목록·g2-sync `manualRetryClaim → redeliverForPurchase`(V8 팀)
  7. 판매 조회가 24시간 넘게 실패했으면(소유자 토큰 만료·V8 장애 — health `reprocess.stale`, 요약 `list_sales_failed`) 그 사이 판매는 정기 스캔 범위(24시간) 밖으로 밀려난다. 조회를 살린 뒤 `POST /api/admin/v8/reprocess?dry_run=true&orphan_hours=<장애 시간 + 2>` 로 넓혀 할 일을 보고 `dry_run=false` 로 한 번 돌린다(정기 실행은 계속 24시간)
  8. `_request_product` 가 `ValueError`(거절) 밖의 예외를 계속 내면 주문은 PAID 로 남고(msg `delivery error, will retry`, 로그 `[V8_WEBHOOK] delivery error`) 재처리가 10분마다 같은 실패를 되풀이한다 → health `stuckOrders` 에 PAID 로 남는다. 환불하지 말고(지급 시도 여부는 영수증 `data.v8PublishAttemptAt`·`tx_status` 로 판단) msg·로그로 원인(코드·설정·워커 큐)을 고쳐 배포하면 다음 재처리가 이어서 지급한다. PAID 주문을 닫는 관리 API 는 없다(`events/{id}/close` 는 409) — 원인을 못 고치면 사람이 판단
- **verse 하나에 IAP 하나**: 한 verse 는 한 IAP 배포의 `API_V8_VERSES` 에만 넣고 g2-sync 외부 전달도 그 배포로만 보낸다. 둘이 같은 verse 를 보면 서로의 판매가 '알림 미도착'으로 보인다. health `deliveredElsewhere` 가 뜨면(V8 은 전달 성공이라는데 이 IAP 엔 기록 없음 — 자동 지급·환불을 건너뜀) 같은 verse 를 가진 다른 배포(인터널·develop 등)의 설정·외부 전달 주소와 DB 되돌림을 확인하고, 그 판매가 다른 IAP 영수증(`order_id` v8:<verse>:<saleId>)으로 지급됐는지 본 뒤 사람이 처리한다
- 로컬 끝까지 시험(가짜 V8 서버·외부 전달 흉내·지급 큐 대역, 실제 결제·tx 없음): `bash scripts/v8/e2e_local.sh`

### 기타
- `GET /api/balance/{planet}` — IAP Garage(지급용 지갑) 재고 (GraphQL 조회)

## 스토어 영수증 검증 ([apps/shared/shared/validator/](apps/shared/shared/validator/))

- [apple.py](apps/shared/shared/validator/apple.py) — App Store Server API (StoreKit 2), JWT 인증
- [google.py](apps/shared/shared/validator/google.py) — Play Developer API
- [web.py](apps/shared/shared/validator/web.py) — Stripe `payment_intent` 검증 + 가격 일치 확인

`Store` enum에 `*_TEST` 변종이 있어서 sandbox/실제 분기.

## Worker 처리 흐름 ([apps/worker/app/tasks/](apps/worker/app/tasks/))

대표: `send_product` (`send_product_task.py`)

1. `Receipt.product_id` → `Product` 로드 (`selectinload(fav_list, fungible_item_list)`)
2. lib9c 모델로 `FungibleAssetValue` / `FungibleItemValue` 변환
3. `grant_items` 액션 + unsigned TX 작성
4. **Nonce 결정**: DB `max(nonce)` vs 헤드리스 `next_nonce` 비교해서 동시성 처리. 행성 자문 잠금 뒤 영수증 행을 `FOR UPDATE` 로 다시 읽어 같은 uuid 의 동시 처리기가 이미 tx 를 만들었으면 재사용(스테이징만)/종료
5. KMS 키로 서명
6. 헤드리스 GraphQL로 TX staging
7. `Receipt.tx_id` · `tx_status=STAGED` 저장

부가 태스크:
- `status_monitor` / `tracker` — 스테이징된 TX 상태 추적 (`STAGED → SUCCESS / FAILURE`)
- `track_google_refund` — Google Play 환불 폴링 후 상태 변경
- `retryer` — 실패 TX 재시도

## 멀티플래닛 ([apps/shared/shared/enums.py](apps/shared/shared/enums.py))

`PlanetID`: `ODIN`/`HEIMDALL`(mainnet) + `IDUN`/`THOR`(internal/test) + 각 `_INTERNAL`. planet hex → 헤드리스 GraphQL URL 매핑은 [apps/api/app/config.py](apps/api/app/config.py)의 `gql_url_map`.

`PackageName`: `NINE_CHRONICLES_M`(Android), `NINE_CHRONICLES_K`(KR 변형 — `apple_sku_k` 사용), `NINE_CHRONICLES_WEB`.

## 자주 쓰는 작업

| 목표 | 어디 보면 됨 |
|---|---|
| "이번 달 IAP 매출/토큰 지급량" | `GET /api/admin/stats/product-sales?year=&month=` |
| 특정 유저 구매 내역 | `GET /api/admin/receipts?...` 또는 `Receipt.get_user_receipts_by_month` |
| 신규 상품 추가 | 관리자 CSV 임포트 + 가격 임포트, 또는 직접 DB |
| TX 안 나가는 결제 디버깅 | `Receipt.tx_status` · 헤드리스 staging 결과 · `apps/worker/app/tasks/send_product_task.py` 로그 |
| 환불 처리 | Google: `track_google_refund` 워커가 자동. 수동은 `Receipt.status=REFUNDED_BY_ADMIN` |
| 새 스토어 추가 | `Store` enum + `apps/shared/shared/validator/`에 검증기 추가 + `validate.py` 라우팅 |

## 외부 의존성

- **헤드리스 GraphQL** — TX staging, nonce/잔액 조회 ([apps/shared/shared/utils/](apps/shared/shared/utils/))
- **lib9c** — `grant_items` 액션·`FungibleAssetValue` 등 도메인 모델 ([apps/shared/shared/lib9c/](apps/shared/shared/lib9c/))
- **Apple App Store Server API** · **Google Play Developer API** · **Stripe**
- **AWS KMS** — IAP 지갑 TX 서명
- **AWS S3** · **Cloudflare R2** — 상품 이미지 호스팅
- **RabbitMQ** · **Redis** · **PostgreSQL**

## 마이그레이션

`apps/shared/tool/migrations/versions/` — Alembic. `alembic upgrade head`는 `apps/shared`에서 실행. 마이그레이션 추가 시 `Receipt`·`Product` 같은 핵심 모델은 무중단 호환을 항상 고려 (라이브 결제 흐름이 바로 영향받음).
