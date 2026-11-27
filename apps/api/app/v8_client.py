"""V8 판매 조회·환불 클라이언트 주입점 — 운영은 설정(v8_api_base·v8_owner_token)의 HTTP 클라이언트,
시험은 `set_v8_sales_client(가짜)` 로 바꾼다(tests/api/test_v8_payment.py, scripts/v8_fake_server.py)."""
from typing import Optional

from shared.utils.v8 import HttpV8SalesClient, V8SalesClient

from app.config import config

_override: Optional[V8SalesClient] = None


def get_v8_sales_client() -> V8SalesClient:
    if _override is not None:
        return _override
    return HttpV8SalesClient(config.v8_api_base, config.v8_owner_token)


def set_v8_sales_client(client: Optional[V8SalesClient]) -> None:
    global _override
    _override = client
