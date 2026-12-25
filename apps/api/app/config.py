import base64
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict
from shared.enums import PackageName, PlanetID


class Settings(BaseSettings):
    pg_dsn: str = "postgresql://local_test:password@127.0.0.1:5432/season_pass"
    broker_url: str = "pyamqp://local_test:password@127.0.0.1:5672/"
    result_backend: str = "redis://127.0.0.1:6379/0"

    gql_url_map: dict[str, str] = {
        "0x100000000000": "https://odin-internal-rpc.nine-chronicles.com/graphql",
        "0x100000000001": "https://heimdall-internal-rpc.nine-chronicles.com/graphql",
    }
    cdn_host_map: dict[str, str] = {
        "com.planetariumlabs.ninechroniclesmobile": "http://localhost",
        "com.planetariumlabs.ninechroniclesmobilek": "http://localhost",
        "com.planetariumlabs.ninechroniclesweb": "http://localhost",
        "com.planetariumlabs.ninechroniclesv8": "http://localhost",
    }

    backoffice_jwt_secret: str

    headless_jwt_secret: Optional[str] = None

    season_pass_host: str
    season_pass_jwt_secret: str

    region_name: str = "us-east-2"

    google_credential: str
    apple_credential: str
    apple_bundle_id: str
    apple_key_id: str
    apple_issuer_id: str
    apple_validation_url: str

    # ONE Store (원스토어). 셋 다 없으면 검증기가 거절로 끝낸다(fail-closed) — 필수로 두면
    #   시크릿을 아직 안 넣은 배포가 기동조차 못 한다. client_id/secret 은 개발자센터
    #   공통정보 > 라이선스 관리에서 확인하고 환경별로 같은 값이며, 갈리는 건 호스트다:
    #     검증(개발) https://sbpp.onestore.net / 상용 https://iap-apis.onestore.net
    onestore_client_id: Optional[str] = None
    onestore_client_secret: Optional[str] = None
    onestore_host: Optional[str] = None
    # 샌드박스 전용 호스트. **설정하면 fail-closed 장치가 열린다** — purchaseToken 이
    #   `SANDBOX` 로 시작하는 구매를 이 호스트에 물어본다(validator.onestore.resolve_host).
    #   검증 환경만 설정한다. 메인넷은 비워 두어야 공짜인 샌드박스 구매가 지급으로 새지 않는다.
    #   검증 환경이 둘 다 필요한 이유는 PLD-1616 참고.
    onestore_sandbox_host: Optional[str] = None
    # 마켓 구분 코드. 배포국가가 글로벌이면 MKT_GLB, 한국이면 MKT_ONE.
    #   **헤더를 안 보내면 원스토어가 한국 마켓에서 조회해 모든 구매가 NoSuchData 로
    #   보인다**(2026-09-02 실측). 우리 앱은 배포국가가 미국이라 MKT_GLB 가 기본이다.
    #   비밀이 아니므로 코드 기본값을 두고, 필요하면 env 로 덮는다.
    onestore_market_code: str = "MKT_GLB"

    # Stripe configuration (기존 web_payment_* 설정 대체)
    stripe_secret_key: str
    stripe_test_secret_key: str
    stripe_api_version: str = "2025-09-30.clover"

    stage: str = "development"
    debug: bool = False
    db_echo: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = 1
    timeout_keep_alive: int = 5

    cloudflare_api_key: str
    cloudflare_assets_k_zone_id: str
    cloudflare_assets_zone_id: str
    cloudflare_email: str
    r2_access_key_id: str
    r2_account_id: str
    r2_bucket: str
    r2_secret_access_key: str
    s3_bucket: str
    cloudfront_distribution_1: str
    cloudfront_distribution_2: str
    l10n_file_path: str = "product.csv"

    # Redeem API configuration
    redeem_api_base_url: str

    # Redeem API JWT secret for 9C service only
    jwt_secret_9c: str = "jwt-secret-9c"

    # (PLD) 바우처 상품매핑 admin — C1(ticket_type ∈ 정책) 크로스read용 포탈 공개 prize-tables URL.
    portal_prize_tables_url: Optional[str] = None  # 예: https://.../api/voucher/prize-tables
    # C3-lite 상한: 1 grant 최악 지급(count×최대상금 NCG) 상한. None=미강제(런칭게이트서 숫자 주입).
    voucher_grant_max_ncg_per_grant: Optional[int] = None

    # 운영 알림(화이트리스트 변경·뽑기 풀 변경). 워커의 WORKER_IAP_ALERT_WEBHOOK_URL 과
    #   **같은 값**(같은 Slack 채널)을 넣는다.
    iap_alert_webhook_url: Optional[str] = None

    # ── V8(Verse8) VX 결제 (app/api/v8.py) ─────────────────────────────────────────────
    #: 긴급 차단(fail-closed). False 면 /api/v8/intent 가 503 — 이미 결제된 알림(/webhook)은 계속 받아 지급한다.
    v8_payment_enabled: bool = False
    #: 허용 verse → 허용 플래닛 hex 목록. 예: {"<verseId>": ["0x100000000000"]}
    v8_verses: dict[str, list[str]] = {}
    #: 게임 토큰 서명자 공개 주소(기본 = V8 운영 서명자). 인터널·로컬 시험은 시험 키 주소로.
    v8_game_token_signer: str = "0x5D8Fd7bbA0733d5fa35E701198F5E62Ba490B4e5"
    #: 외부 전달 HMAC 비밀(verse_external_trigger.secret 과 같은 값). 없으면 /webhook 503.
    v8_webhook_secret: Optional[str] = None
    v8_webhook_tolerance_seconds: int = 300
    #: V8 meme-api — 판매 조회·환불(verse 소유자 토큰). 로컬 시험은 가짜 서버 주소.
    v8_api_base: str = "https://v8-meme-api.verse8.io"
    v8_owner_token: Optional[str] = None
    #: 받아들이는 판매 스테이지. 메인넷 = PROD 만, 인터널 = PROD·PREVIEW(VX 차감 없는 시험).
    v8_allowed_stages: list[str] = ["PROD"]
    #: 주문 대기(같은 V8 계정·상품 1개) / 결제 알림 대조 마감
    v8_order_pending_seconds: int = 300
    v8_order_match_seconds: int = 1800
    #: 게임(iframe) 출처 — /api/v8/* 와 게임이 읽는 경로의 CORS. 정확한 출처만(예 https://<verseId>.verse8.games)
    v8_cors_origins: list[str] = []

    # 추가 V8 환경 develop(app/v8_env.py) — 선택. 서명자를 뺀 다섯이 모두 있어야 켜지고, 메인넷 단계에서는 설정이 있어도 꺼진다.
    #   비우면 위 설정만 쓰는 예전 동작 그대로. PREVIEW 판매만 받는다(설정으로 못 바꾼다).
    #   verses·game_origins 는 JSON 을 **문자열로** 받고 v8_env 가 해석한다 — 모양이 틀려도 기동은 되고 develop 만 꺼진다
    #   (여기서 dict/list 로 받으면 값 하나 틀린 것으로 인터널 iap-api 전체가 SettingsError 로 못 뜬다).
    #: JSON 객체 문자열. 예: '{"<verseId>": ["0x100000000000"]}'
    v8_develop_verses: str = ""
    v8_develop_webhook_secret: Optional[str] = None
    v8_develop_api_base: Optional[str] = None
    v8_develop_owner_token: Optional[str] = None
    #: develop 게임(iframe) 출처 — 주문이 어느 환경 것인지 이것으로 정한다. CORS 에도 더해진다.
    #:   JSON 배열 문자열. 예: '["https://<verseId>.dev.verse8.games"]'
    v8_develop_game_origins: str = ""
    #: 비우면 v8_game_token_signer 와 같다(2026-12-24 실측: develop 토큰도 운영 서명자).
    v8_develop_game_token_signer: Optional[str] = None

    @property
    def v8_store(self):
        """V8 영수증 store — 메인넷 V8, 그 밖 V8_TEST(WEB/WEB_TEST 와 같은 배포 단위 구분)."""
        from shared.enums import Store

        from shared.consts import PROD_STAGES

        return Store.V8 if self.stage in PROD_STAGES else Store.V8_TEST

    # 요청자 증명 강제 여부(app/requester_auth.py). **기본은 꺼짐** — 꺼져 있으면 토큰을 검증해
    #   로그만 남기고 거절하지 않는다(클라이언트가 토큰을 붙이기 전까지 기존 동작 그대로).
    #   켜면 증명이 없으면 401, agent 가 아닌 키로 서명했으면 403.
    #   - purchase: POST /purchase/free·/purchase/mileage·/redeem-codes/redeem
    #   - purchase_signal: GET /purchase/log 의 결제 신호 기록(응답은 늘 200, 증명 없으면 기록만 안 한다).
    #     이 신호는 /request 가 안 온 결제를 배치가 메우는 근거라, 구버전 클라이언트가 남아 있는 동안
    #     켜면 그 결제는 스토어 자동환불로만 끝난다 — 그래서 따로 켠다.
    #   - lookup: GET /mileage·/purchase/history
    require_requester_auth_for_purchase: bool = False
    require_requester_auth_for_purchase_signal: bool = False
    require_requester_auth_for_lookup: bool = False

    # 운영 차단 목록 — 무료·마일리지 구매(/free·/mileage)에서 agent 또는 avatar 가 여기 있으면
    #   지급·마일리지 처리 전에 영수증 없이 거절한다(로그 `[BANNED_ADDRESS] fake_request …`).
    #   유료 결제(/request)는 막지 않는다. 쉼표·공백 구분, 대소문자·0x 무관.
    #   env `API_BANNED_ADDRESSES`. 비우면 아무도 막지 않는다.
    banned_addresses: str = ""

    # 아바타 주소 유도 관계 강제 — 무료·마일리지 구매(/free·/mileage)에서 avatar 가 agent 의 슬롯 0~2
    #   유도 주소(lib9c `avatar-state-{slot}`)가 아니면 노드·상품 조회 전에 영수증 없이 거절한다
    #   (로그 `[AVATAR_NOT_DERIVED] fake_request …`). 유도 안 맞는 정상 아바타는 사실상 없다고 본다
    #   (운영 결정 2026-12-10). 끄면(env `API_AVATAR_DERIVATION_ENFORCE=false`) 노드 소유 확인으로
    #   넘기고, 본인 소유면 옛 아바타로 보고 `[LEGACY_AVATAR]` 를 남기며 지급한다.
    avatar_derivation_enforce: bool = True

    @property
    def banned_address_set(self) -> frozenset:
        out = set()
        for raw in self.banned_addresses.replace(";", ",").replace("\n", ",").replace(" ", ",").split(","):
            a = raw.strip().lower()
            if not a:
                continue
            if not a.startswith("0x"):
                a = "0x" + a
            out.add(a)
        return frozenset(out)

    # /docs·/redoc·/openapi.json 노출. None 이면 운영(PROD_STAGES)은 끄고 그 밖은 켠다.
    expose_api_docs: Optional[bool] = None

    @property
    def converted_gql_url_map(self) -> dict[PlanetID, str]:
        return {PlanetID(k.encode()): v for k, v in self.gql_url_map.items()}

    @property
    def is_production(self) -> bool:
        """운영 배포인가. ⚠️ 지금은 **쓰는 곳이 없다** — 머니 가드의 prod fail-closed 게이트가
        유일한 사용처였고 그게 제거됐다(app/grant_guard.py). voucher 쪽 게이트가 같은 집합을
        쓰므로 정의는 남겨 둔다."""
        return self.stage in ("production", "mainnet")

    model_config = SettingsConfigDict(env_file=(".env"), env_prefix="API_")


config = Settings()
