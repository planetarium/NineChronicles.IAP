"""V8 클라이언트 주입점 — 운영은 설정(v8_api_base·v8_owner_token)의 HTTP 클라이언트,
시험은 `set_v8_sales_client(가짜)`·`set_v8_shop_client(가짜)` 로 바꾼다(tests/api/test_v8_payment.py·test_v8_shop_sync.py,
scripts/v8/fake_v8_server.py)."""
from typing import Optional

from shared.utils.v8 import HttpV8SalesClient, V8SalesClient
from shared.utils.v8_shop import HttpV8ShopItemClient, V8ShopItemClient

from app.config import config

_override: Optional[V8SalesClient] = None
_shop_override: Optional[V8ShopItemClient] = None


def get_v8_sales_client() -> V8SalesClient:
    if _override is not None:
        return _override
    return HttpV8SalesClient(config.v8_api_base, config.v8_owner_token)


def set_v8_sales_client(client: Optional[V8SalesClient]) -> None:
    global _override
    _override = client


def get_v8_shop_client() -> V8ShopItemClient:
    """V8 VX 상점 상품 CRUD(IAP 상품 동기화, app/api/v8_shop_sync.py)."""
    if _shop_override is not None:
        return _shop_override
    return HttpV8ShopItemClient(config.v8_api_base, config.v8_owner_token)


def set_v8_shop_client(client: Optional[V8ShopItemClient]) -> None:
    global _shop_override
    _shop_override = client
