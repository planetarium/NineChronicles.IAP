"""V8 환경 — 기본(기존 `v8_*` 설정, 운영 V8)과 추가 환경 develop(`v8_develop_*`, 선택).

두 환경은 **verse id 가 같고**(시험 verse 를 develop DB 로 복사했다) 게임 토큰 서명자도 같지만 DB 는 따로다. 그래서 판매 번호가
겹칠 수 있고, 본문·토큰만으로는 환경을 알 수 없다. 환경은 이렇게만 정한다:

- 결제 알림: 어느 환경의 비밀로 서명이 맞는가(app/api/v8.py `handle_webhook`). 본문 값은 보지 않는다.
- 주문: 게임 iframe 의 출처(Origin, `env_for_origin`). 추가 환경이 켜져 있을 때 모르는 출처는 거절한다. Origin 을 꾸며도 얻는
  것이 없다 — 주문은 같은 환경의 서명된 알림·판매로만 지급된다.

저장: 추가 환경의 것은 verse·판매·이벤트 id 앞에 `develop:` 을 붙여 넣는다(`scope_like`). 기본 환경은 예전 값 그대로다.
- v8_order.sale_id·v8_event.sale_id·event_id·영수증 order_id 의 유일 제약이 스키마 변경 없이 환경별로 갈린다.
- 주문·이벤트의 verse_id 만 보면 환경을 안다 → 재처리·환불은 늘 그 환경의 주소·토큰으로 간다(app/v8_client.py).
- 이 코드 전 이미지로 되돌려도 옛 코드는 `develop:…` verse 를 허용하지 않고, `develop:<번호>` 는 운영 V8 판매 번호가 아니라
  운영 V8 의 같은 번호 판매를 환불할 수 없다(환경 칸을 따로 두면 옛 코드가 그 칸을 모르고 환불한다).

추가 환경은 PREVIEW 판매만 받고, 메인넷 단계(PROD_STAGES)에서는 설정이 있어도 켜지지 않는다.
"""
import base64
import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Optional

from shared.consts import PROD_STAGES

from app.config import config

DEFAULT = ""
DEVELOP = "develop"
_DEVELOP_PREFIX = f"{DEVELOP}:"
DEVELOP_STAGES = ("PREVIEW",)


class V8EnvUnavailable(Exception):
    """저장된 자료의 환경이 지금 설정에 없다 — 다른 환경의 주소·토큰으로 대신 부르지 않는다."""


# ─────────────────────────────── 저장 값 ↔ 환경


def split_scope(value: str) -> tuple[str, str]:
    """저장된 id → (환경 이름, V8 의 원래 id)."""
    if value.startswith(_DEVELOP_PREFIX):
        return DEVELOP, value[len(_DEVELOP_PREFIX):]
    return DEFAULT, value


def scope_like(verse_id: str, raw_id: str) -> str:
    """verse_id(저장 값)와 같은 환경의 저장 값으로. 기본 환경이면 그대로."""
    return f"{_DEVELOP_PREFIX}{raw_id}" if split_scope(verse_id)[0] == DEVELOP else raw_id


def receipt_order_id(verse_id: str, sale_id: str) -> str:
    """영수증 order_id — 기본 `v8:<verse>:<판매>`, develop `v8:develop:<verse>:<판매>`."""
    return f"v8:{verse_id}:{split_scope(sale_id)[1]}"


def same_env_clause(column, env_name: str):
    """verse_id 칸이 이 환경의 것인 행만."""
    develop = column.startswith(_DEVELOP_PREFIX, autoescape=True)
    return develop if env_name == DEVELOP else ~develop


# ─────────────────────────────── 환경


@dataclass(frozen=True)
class V8Env:
    name: str
    verses: dict
    game_token_signer: str
    webhook_secret: Optional[str] = field(repr=False)
    api_base: str
    owner_token: Optional[str] = field(repr=False)
    allowed_stages: tuple

    def scope(self, raw_id: str) -> str:
        return f"{_DEVELOP_PREFIX}{raw_id}" if self.name == DEVELOP else raw_id

    def allowed_planets(self, raw_verse: str) -> list[str]:
        for k, v in self.verses.items():
            if k.lower() == raw_verse.lower():
                return [p.lower() for p in v]
        return []


def default_env() -> V8Env:
    return V8Env(name=DEFAULT, verses=config.v8_verses, game_token_signer=config.v8_game_token_signer,
                 webhook_secret=config.v8_webhook_secret, api_base=config.v8_api_base, owner_token=config.v8_owner_token,
                 allowed_stages=tuple(config.v8_allowed_stages))


_DEVELOP_REQUIRED = ("v8_develop_webhook_secret", "v8_develop_api_base", "v8_develop_owner_token", "v8_develop_verses",
                     "v8_develop_game_origins")


def _is_verses(value) -> bool:
    return isinstance(value, dict) and bool(value) and all(
        isinstance(k, str) and k.strip() and isinstance(v, list) and all(isinstance(p, str) for p in v)
        for k, v in value.items())


def _is_origins(value) -> bool:
    return isinstance(value, list) and all(isinstance(o, str) for o in value) and bool(_origins(value))


_JSON_SETTINGS = {
    "v8_develop_verses": (_is_verses, 'a JSON object like {"<verseId>": ["0x<planet>"]}'),
    "v8_develop_game_origins": (_is_origins, 'a JSON array of origins like ["https://<verseId>.dev.verse8.games"]'),
}


def _parse_json_setting(name: str):
    """JSON 문자열 설정 → (값, None) 또는 (None, 이유). 이유에는 설정 이름만 담고 값은 담지 않는다."""
    env_name = f"API_{name.upper()}"
    raw = getattr(config, name)
    if not isinstance(raw, str) or not raw.strip():
        return None, f"missing {env_name}"
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None, f"{env_name} is not valid JSON"
    check, shape = _JSON_SETTINGS[name]
    if not check(value):
        return None, f"{env_name} must be {shape}"
    return value, None


def _develop_verses() -> dict:
    return _parse_json_setting("v8_develop_verses")[0] or {}


def _develop_game_origins() -> list[str]:
    """해석에 실패하면 빈 목록 — develop 출처가 없는 것과 같다(예전 동작)."""
    return _parse_json_setting("v8_develop_game_origins")[0] or []


def develop_problem() -> Optional[str]:
    """develop 이 켜지지 않는 이유(값은 담지 않는다). 켜져 있으면 None."""
    if config.stage in PROD_STAGES:
        return f"not allowed on stage {config.stage}"
    missing = [n for n in _DEVELOP_REQUIRED if not getattr(config, n)]
    if missing:
        return "missing " + ", ".join(f"API_{n.upper()}" for n in missing)
    bad = [p for p in (_parse_json_setting(n)[1] for n in _JSON_SETTINGS) if p]
    if bad:
        return "; ".join(bad)
    if hmac.compare_digest(config.v8_develop_webhook_secret.encode(), (config.v8_webhook_secret or "").encode()):
        return "webhook secret is the same as the default environment"  # 서명으로 환경을 가를 수 없다
    if config.v8_develop_api_base.rstrip("/").lower() == config.v8_api_base.rstrip("/").lower():
        return "api base is the same as the default environment"
    return None


def develop_env() -> Optional[V8Env]:
    if develop_problem():
        return None
    return V8Env(name=DEVELOP, verses=_develop_verses(),
                 game_token_signer=config.v8_develop_game_token_signer or config.v8_game_token_signer,
                 webhook_secret=config.v8_develop_webhook_secret, api_base=config.v8_develop_api_base,
                 owner_token=config.v8_develop_owner_token, allowed_stages=DEVELOP_STAGES)


def active_envs() -> list[V8Env]:
    """기본 환경이 늘 먼저."""
    develop = develop_env()
    return [default_env()] + ([develop] if develop else [])


def env_of(verse_id: str) -> Optional[V8Env]:
    """저장된 verse_id 의 환경. 그 환경이 지금 꺼져 있으면 None(기본으로 넘기지 않는다)."""
    return develop_env() if split_scope(verse_id)[0] == DEVELOP else default_env()


def _origins(values: Iterable[str]) -> set[str]:
    return {v.strip().rstrip("/").lower() for v in values if v and v.strip()}


class UnknownOrigin(Exception):
    pass


def env_for_origin(origin: Optional[str]) -> V8Env:
    """주문 요청의 출처로 환경을 정한다. 추가 환경 설정이 없으면(메인넷 포함) 출처를 보지 않고 기본 — 예전과 같다."""
    develop_origins = _origins(_develop_game_origins())
    if config.stage in PROD_STAGES or not develop_origins:
        return default_env()
    o = (origin or "").strip().rstrip("/").lower()
    if o in develop_origins:
        develop = develop_env()
        if develop is None:  # 설정이 덜 됨 — 기본 환경 주문으로 만들면 운영 V8 판매에 붙을 수 있다
            raise V8EnvUnavailable(DEVELOP)
        return develop
    if develop_env() is None or o in _origins(config.v8_cors_origins):
        return default_env()
    raise UnknownOrigin(origin or "(none)")


def cors_origins() -> list[str]:
    """게임 출처 CORS — 기존 목록 + 켜져 있는 develop 출처."""
    out = list(config.v8_cors_origins)
    if develop_env() is not None:
        out += [o for o in _develop_game_origins() if o not in out]
    return out


def owner_token_expires_at(env: V8Env) -> Optional[str]:
    """소유자 토큰(JWT)의 만료 시각 — health 표시용. 서명은 확인하지 않는다. JWT 가 아니면 None."""
    try:
        part = (env.owner_token or "").split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"]
        return datetime.fromtimestamp(int(exp), tz=timezone.utc).isoformat()
    except Exception:  # noqa: BLE001
        return None


def log_develop_status(logger) -> None:
    """기동 때 한 번 — 설정이 하나라도 있는데 켜지지 않으면 이유를 남긴다."""
    if not any(getattr(config, n) for n in _DEVELOP_REQUIRED):
        return
    problem = develop_problem()
    if problem:
        logger.error(f"[V8_ENV] develop is configured but OFF :: {problem}")
    else:
        logger.info("[V8_ENV] develop is ON (PREVIEW sales only)")
