import base64
from datetime import datetime
from typing import Optional

from pydantic import AmqpDsn, PostgresDsn, RedisDsn
from pydantic_settings import BaseSettings, SettingsConfigDict
from shared.enums import PackageName, PlanetID


class Settings(BaseSettings):
    pg_dsn: str = "postgresql://local_test:password@127.0.0.1:5432/iap"
    broker_url: str = "pyamqp://local_test:password@127.0.0.1:5672/"
    result_backend: str = "redis://127.0.0.1:6379/0"

    gql_url_map: dict[str, str] = {
        "0x100000000000": "https://odin-internal-rpc.nine-chronicles.com/graphql",
        "0x100000000001": "https://heimdall-internal-rpc.nine-chronicles.com/graphql",
    }
    headless_jwt_secret: Optional[str] = None

    region_name: str = "us-east-2"
    kms_key_id: str

    stage: str = "development"

    iap_alert_webhook_url: Optional[str] = None
    iap_sales_webhook_url: Optional[str] = None

    # NCG Voucher 지급 트리거(PLD-1469). 포탈 grant 엔드포인트 + 서버간 JWT(gameBackendApiHandler).
    portal_grant_url: Optional[str] = None  # 예: https://.../api/voucher/grant
    portal_revoke_url: Optional[str] = None  # 환불 회수용(PLD-1470)
    portal_iap_jwt_secret: Optional[str] = None  # 포탈 JWT_IAP_SECRET_KEY와 동일(HS256)
    voucher_grant_enabled: bool = False  # IAP측 마스터 스위치(포탈 policy.enabled와 별개)
    # 이 시각(created_at) 이후 영수증만 바우처 대상(과거 소급 방지). ISO8601 env, 미설정(None)=컷오프 없음.
    voucher_grant_cutoff: Optional[datetime] = None

    google_credential: Optional[str] = None
    google_package_dict: dict[PackageName, str] = {
        PackageName.NINE_CHRONICLES_M: "com.planetariumlabs.ninechroniclesmobile",
        PackageName.NINE_CHRONICLES_K: "com.planetariumlabs.ninechroniclesmobilek",
        PackageName.NINE_CHRONICLES_WEB: "com.planetariumlabs.ninechroniclesweb",
    }

    # 결제 신호 리컨실(iap.reconcile_purchase_signal)
    # 기본값은 클러스터 내부 주소 + 드라이런이라 인프라 변경 없이 배포된다.
    iap_api_base_url: str = "http://iap-api"
    # 신호가 온 뒤 이만큼 지나도 영수증이 없으면 유실로 본다.
    purchase_signal_grace_minutes: int = 10
    purchase_signal_batch_size: int = 50
    # True면 확인·기록·알림만 하고 결제를 완결시키지 않는다.
    purchase_signal_dry_run: bool = True

    # V8 VX 결제 재처리 정기 실행(iap.v8_reprocess) — IAP API 관리자 인증(백오피스 JWT, API_BACKOFFICE_JWT_SECRET 과 같은 값).
    #   없으면 작업이 건너뛴다. 도는지 여부는 API 가 V8 설정(웹훅 비밀·verse)으로 정한다(결제 스위치와 무관).
    backoffice_jwt_secret: Optional[str] = None
    #: API 응답을 기다리는 시간 — 넘으면 API 가 계속 돌고 워커는 끝낸다(공용 큐를 오래 붙잡지 않게)
    v8_reprocess_timeout_seconds: int = 60

    @property
    def converted_gql_url_map(self) -> dict[PlanetID, str]:
        return {PlanetID(k.encode()): v for k, v in self.gql_url_map.items()}

    model_config = SettingsConfigDict(env_file=(".env"), env_prefix="WORKER_")


config = Settings()
