"""V8 클라이언트 주입점 — 운영은 설정(v8_api_base·v8_owner_token)의 HTTP 클라이언트,
시험은 `set_v8_sales_client(가짜)`·`set_v8_shop_client(가짜)` 로 바꾼다(tests/api/test_v8_payment.py·test_v8_shop_sync.py,
scripts/v8/fake_v8_server.py)."""
from datetime import datetime
from typing import Optional

from shared.utils.v8 import HttpV8SalesClient, V8SalesClient
from shared.utils.v8_shop import HttpV8ShopItemClient, V8ShopItemClient

from app.config import config
from app.v8_env import DEFAULT, V8Env, V8EnvUnavailable, env_of, split_scope

_overrides: dict[str, V8SalesClient] = {}
_shop_override: Optional[V8ShopItemClient] = None


class _ScopedSalesClient:
    """추가 환경의 판매 API — 받는 verse·판매 id 와 돌려주는 판매 id 는 저장 값(`develop:…`), V8 에는 원래 id 로 부른다.
    이렇게 여기서만 바꾸면 판매를 고르고 대조하는 쪽(app/api/v8.py·purchase.py)은 환경을 몰라도 번호가 겹치지 않는다."""

    def __init__(self, inner: V8SalesClient, env: V8Env):
        self.inner, self.env = inner, env

    def _scoped(self, sale: dict) -> dict:
        return {**sale, "id": self.env.scope(str(sale.get("id")))}

    def _raw(self, value: str) -> str:
        name, raw = split_scope(str(value))
        if name != self.env.name:  # 다른 환경의 번호로 부르지 않는다
            raise V8EnvUnavailable(f"{value} is not a {self.env.name} id")
        return raw

    def list_sales(self, verse_id: str, not_before: Optional[datetime] = None) -> list[dict]:
        return [self._scoped(s) for s in self.inner.list_sales(self._raw(verse_id), not_before)]

    def get_sale(self, verse_id: str, sale_id: str) -> Optional[dict]:
        sale = self.inner.get_sale(self._raw(verse_id), self._raw(sale_id))
        return self._scoped(sale) if sale else None

    def refund_sale(self, verse_id: str, sale_id: str) -> tuple[bool, str]:
        return self.inner.refund_sale(self._raw(verse_id), self._raw(sale_id))


def get_v8_sales_client(verse_id: str) -> V8SalesClient:
    """verse_id(저장 값)의 환경에 맞는 클라이언트. 그 환경이 꺼져 있으면 V8EnvUnavailable."""
    env = env_of(verse_id)
    if env is None:
        raise V8EnvUnavailable(split_scope(verse_id)[0])
    inner = _overrides.get(env.name) or HttpV8SalesClient(env.api_base, env.owner_token)
    return inner if env.name == DEFAULT else _ScopedSalesClient(inner, env)


def set_v8_sales_client(client: Optional[V8SalesClient], env_name: str = DEFAULT) -> None:
    if client is None:
        _overrides.pop(env_name, None)
    else:
        _overrides[env_name] = client


def get_v8_shop_client() -> V8ShopItemClient:
    """V8 VX 상점 상품 CRUD(IAP 상품 동기화, app/api/v8_shop_sync.py). 기본 환경만."""
    if _shop_override is not None:
        return _shop_override
    return HttpV8ShopItemClient(config.v8_api_base, config.v8_owner_token)


def set_v8_shop_client(client: Optional[V8ShopItemClient]) -> None:
    global _shop_override
    _shop_override = client
