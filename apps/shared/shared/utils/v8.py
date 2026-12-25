"""V8(Verse8) VX 결제 연동 유틸 — 게임 토큰 검증, 외부 전달 서명, 판매 조회·환불 클라이언트, 판매 대조.

V8 사양 근거(읽기만, g2-sync a5fcaa5b):
  - 게임 토큰: `auth.service.ts` `createSignedToken` — `{msg, signature}`, msg = base64url(JSON {verse, account, sub, follow, exp}),
    signature = 서명 키의 EIP-191 `signMessage(msg)`. 게임 URL `?auth=` 에는 base64(JSON {msg, signature}).
  - 외부 전달: `externalTrigger.service.ts` — 2xx 아니면 30초×2ⁿ 재시도, `maxRetry` 기본 5(약 7.5분 안에 끝남 — 그 뒤는 EXHAUSTED,
    운영 복구는 IAP `POST /api/admin/v8/reprocess` 또는 g2-sync 운영자 재전송). 본문 {eventId, eventType, verseId, account(체크섬), productId, quantity, stage, timestamp,
    purchaseId(V8 판매 id), clientReference(게임이 구매 요청에 넘긴 값, 없으면 null)} — 뒤 두 개는 g2-sync 참조값 PR 부터(그 전 알림엔 없다),
    머리글 X-V8-Event-Id·X-V8-Timestamp·X-V8-Signature = hex(HMAC-SHA256(secret, f"{ts}.{rawBody}")).
  - 판매 조회 `GET /v1/vx-shop-items/sales?verseId&page&limit`(verse 소유자 토큰), 환불 `POST /v1/vx-shop-items/sales/{saleId}/refund`
    (rb `apps/admin/src/client/vxshop.client.ts` 와 같은 호출).
"""
import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional, Protocol

import requests
from eth_account import Account
from eth_account.messages import encode_defunct

#: `@verse8/platform` 이 신뢰하는 운영 V8 게임 토큰 서명자(공개 주소). 인터널·시험은 설정으로 바꾼다.
V8_PROD_GAME_TOKEN_SIGNER = "0x5D8Fd7bbA0733d5fa35E701198F5E62Ba490B4e5"


class V8AuthError(Exception):
    pass


def _b64decode(s: str) -> bytes:
    s = s.strip()
    pad = "=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s.replace("+", "-").replace("/", "_") + pad)
    except Exception as e:  # noqa: BLE001
        raise V8AuthError(f"invalid base64: {e}") from e


@dataclass
class V8Credential:
    verse: str
    account: str
    exp: int


def verify_game_token(token: str, signer: str, verses: Iterable[str], now: Optional[float] = None) -> V8Credential:
    """`?auth=` 원문(base64 JSON {msg, signature})을 검증한다.

    - msg 는 base64url JSON 만(원문 JSON 인 V8 API 웹훅 토큰은 거부), 페이로드에 `typ`·`purchaseId` 가 있으면 거부(다른 용도 토큰).
    - `aud` 는 없거나 "9c-iap" 만(포탈 후원 전용 `9c-portal-pledge` 등 다른 목적 토큰 거부).
    - 서명자 == signer, exp > now, verse ∈ verses.
    """
    if not token:
        raise V8AuthError("missing token")
    try:
        outer = json.loads(_b64decode(token))
        msg, signature = outer["msg"], outer["signature"]
    except V8AuthError:
        raise
    except Exception as e:  # noqa: BLE001
        raise V8AuthError(f"malformed token: {e}") from e
    if not isinstance(msg, str) or not isinstance(signature, str) or not msg or not signature:
        raise V8AuthError("malformed token")
    if msg.lstrip().startswith("{"):
        raise V8AuthError("raw-json msg is not a player game token")
    try:
        payload = json.loads(_b64decode(msg))
    except V8AuthError:
        raise
    except Exception as e:  # noqa: BLE001
        raise V8AuthError(f"malformed msg: {e}") from e
    if not isinstance(payload, dict):
        raise V8AuthError("malformed msg")
    if "typ" in payload or "purchaseId" in payload:
        raise V8AuthError("token of another purpose")
    if payload.get("aud") not in (None, "9c-iap"):
        raise V8AuthError("token audience not allowed")
    try:
        recovered = Account.recover_message(encode_defunct(text=msg), signature=signature)
    except Exception as e:  # noqa: BLE001
        raise V8AuthError(f"bad signature: {e}") from e
    if recovered.lower() != (signer or "").lower():
        raise V8AuthError("untrusted signer")
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp <= (now if now is not None else time.time()):
        raise V8AuthError("expired")
    verse, account = payload.get("verse"), payload.get("account")
    if not isinstance(verse, str) or not isinstance(account, str) or not account.startswith("0x") or len(account) != 42:
        raise V8AuthError("missing verse/account")
    allowed = {v.lower() for v in verses}
    if verse.lower() not in allowed:
        raise V8AuthError("verse not allowed")
    return V8Credential(verse=verse, account=account.lower(), exp=int(exp))


def sign_webhook(secret: str, ts: int | str, raw_body: bytes) -> str:
    """g2-sync 와 같은 서명: hex(HMAC-SHA256(secret, f"{ts}.{rawBody}"))"""
    return hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()


def verify_webhook_signature(secret: str, ts: str, signature: str, raw_body: bytes) -> bool:
    if not secret or not ts or not signature:
        return False
    try:
        # 비ASCII 머리글은 compare_digest 가 TypeError — 서명 불일치(401)로 본다
        return hmac.compare_digest(sign_webhook(secret, ts, raw_body).encode("ascii"), signature.strip().lower().encode("ascii"))
    except (UnicodeEncodeError, TypeError):
        return False


# ---------------------------------------------------------------- 판매 조회·환불


class V8SalesClient(Protocol):
    def list_sales(self, verse_id: str, not_before: Optional[datetime] = None) -> list[dict]: ...

    def get_sale(self, verse_id: str, sale_id: str) -> Optional[dict]: ...

    def refund_sale(self, verse_id: str, sale_id: str) -> tuple[bool, str]: ...


class HttpV8SalesClient:
    """V8 meme-api(verse 소유자 토큰). 시험·로컬은 `api_base` 를 가짜 서버로 바꾼다(scripts/v8/fake_v8_server.py).

    판매 목록은 최신 순. 이 호출은 DB 잠금·트랜잭션 밖에서 웹훅당 한 번 한다(app/api/v8.py) — 느린 V8 응답이 커넥션을 붙잡지 않게.
    """

    PAGE_LIMIT = 100
    #: 안전 상한(최근 5,000건). 보통은 not_before 보다 오래된 판매가 나오는 첫 페이지에서 멈춘다.
    MAX_PAGES = 50

    def __init__(self, api_base: str, token: Optional[str], timeout: float = 5.0):
        self.api_base = api_base.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict:
        h = {"Accept": "*/*", "Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _pages(self, verse_id: str):
        for page in range(1, self.MAX_PAGES + 1):
            resp = requests.get(
                f"{self.api_base}/v1/vx-shop-items/sales",
                params={"verseId": verse_id, "page": page, "limit": self.PAGE_LIMIT},
                headers=self._headers(),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            sales = body.get("sales", []) if isinstance(body, dict) else body
            yield sales
            if len(sales) < self.PAGE_LIMIT:
                return

    def list_sales(self, verse_id: str, not_before: Optional[datetime] = None) -> list[dict]:
        """not_before 보다 오래된 판매가 나오는 페이지까지(그 페이지는 포함). not_before 가 없으면 첫 페이지만."""
        out: list[dict] = []
        for sales in self._pages(verse_id):
            out.extend(sales)
            if not_before is None:
                break
            oldest = min((d for d in (_parse_dt(x.get("createdAt")) for x in sales) if d), default=None)
            if oldest is None or oldest < not_before:
                break
        return out

    def get_sale(self, verse_id: str, sale_id: str) -> Optional[dict]:
        """단건 확인(목록 앞쪽에 없을 때) — 상한까지 페이지를 넘겨 찾는다."""
        for sales in self._pages(verse_id):
            for x in sales:
                if str(x.get("id")) == str(sale_id):
                    return x
        return None

    def refund_sale(self, verse_id: str, sale_id: str) -> tuple[bool, str]:
        try:
            resp = requests.post(
                f"{self.api_base}/v1/vx-shop-items/sales/{sale_id}/refund",
                params={"verseId": verse_id},
                headers=self._headers(),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            return False, f"request failed: {e}"
        if 200 <= resp.status_code < 300:
            return True, ""
        return False, f"{resp.status_code} {resp.text[:200]}"


def _parse_dt(v) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def sale_wallet(sale: dict) -> str:
    return str((sale.get("buyer") or {}).get("walletAddress") or "").lower()


def sale_product(sale: dict) -> str:
    return str((sale.get("item") or {}).get("productId") or "")


def sale_client_reference(sale: dict) -> Optional[str]:
    """판매의 clientReference(게임이 결제 창에 넘긴 우리 주문 id). V8 판매 조회 API 는 이 값을 최상위가 아니라
    외부 전달 기록 `externalDelivery.requestPayload.clientReference`(알림 본문 그대로)에 담아 준다 — 전달 기록이 없으면 None.
    최상위 칸이 생기면 그것을 먼저 쓴다. 문자열이 아니면 None."""
    ref = sale.get("clientReference")
    if not isinstance(ref, str):
        delivery = sale.get("externalDelivery")
        payload = delivery.get("requestPayload") if isinstance(delivery, dict) else None
        ref = payload.get("clientReference") if isinstance(payload, dict) else None
    return ref if isinstance(ref, str) and ref else None


def sale_is_completed(sale: dict) -> bool:
    return str(sale.get("status") or "").lower() == "completed" and not sale.get("refundedAt")


def sale_stage(sale: dict) -> Optional[str]:
    st = sale.get("stage")
    return str(st).upper() if st else None


def find_candidate_sales(
    sales: list[dict],
    *,
    account: str,
    sku: str,
    stage: str,
    not_before: datetime,
    used_sale_ids: set[str],
    skew_seconds: int = 60,
) -> list[dict]:
    """주문(또는 알림)에 붙일 수 있는 판매 — 구매자 지갑·상품·스테이지(알림과 같은 것, 판매에 스테이지가 없으면 제외)가 같고,
    완료·미환불, 주문 시각(−오차) 이후, 아직 안 쓴(지급·환불에 쓰지 않은) 판매. 오래된 것부터."""
    acc = account.lower()
    want_stage = (stage or "").upper()
    out = []
    for s in sales:
        if str(s.get("id")) in used_sale_ids:
            continue
        if sale_wallet(s) != acc or sale_product(s) != sku:
            continue
        if not want_stage or sale_stage(s) != want_stage:
            continue
        if not sale_is_completed(s):
            continue
        created = _parse_dt(s.get("createdAt"))
        if created is None or (created - not_before).total_seconds() < -skew_seconds:
            continue
        out.append(s)
    out.sort(key=lambda s: (_parse_dt(s.get("createdAt")), str(s.get("id"))))
    return out


def validate_v8_sale(
    sale: Optional[dict],
    *,
    account: str,
    sku: str,
    expected_amount_vx: int,
    allowed_stages: Iterable[str],
    mainnet: bool,
) -> tuple[bool, str]:
    """`validate_web` 의 자리: 결제 상대(V8)가 확인해 준 판매가 이 주문의 결제가 맞는가(완료·상품·금액·구매자·스테이지·수량).

    `mainnet`(config.stage in PROD_STAGES)이면 `allowed_stages` 와 무관하게 PROD 판매만 — PREVIEW 는 VX 가 차감되지 않는
    시험 판매라 설정 실수로 지급되면 안 된다(Stripe `livemode` 고정과 같은 자리). 기본값 없이 호출자가 정하게 한다."""
    if not sale:
        return False, "V8 sale not found"
    if not sale_is_completed(sale):
        return False, f"V8 sale not completed: status={sale.get('status')} refundedAt={sale.get('refundedAt')}"
    if sale_product(sale) != sku:
        return False, f"Product mismatch: expected {sku}, got {sale_product(sale)}"
    if sale_wallet(sale) != account.lower():
        return False, "Buyer mismatch"
    qty = int(sale.get("quantity") or 1)
    if qty != 1:
        return False, f"Quantity must be 1, got {qty}"
    unit = sale.get("unitPrice")
    unit_i = _integral_vx(unit)
    if unit_i is None:
        # 반올림하지 않는다 — 298.6 이 299 로 통과하면 덜 낸 결제가 지급된다
        return False, f"Invalid unitPrice: {unit}"
    if unit_i != int(expected_amount_vx):
        return False, f"Amount mismatch: expected {expected_amount_vx} VX, got {unit_i} VX"
    stage = sale_stage(sale)
    if stage is None:
        return False, "Sale has no stage"
    if mainnet and stage != "PROD":
        return False, f"Stage {stage} not allowed on mainnet"
    if stage not in {s.upper() for s in allowed_stages}:
        return False, f"Stage {stage} not allowed"
    return True, ""


def _integral_vx(value) -> Optional[int]:
    """VX 단가가 정수 값이면 int, 아니면 None. 299·299.0·"299" 는 받고 298.6·"299.5"·True·NaN 은 거절(반올림 없음)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d != d.to_integral_value():
        return None
    return int(d)


def vx_price_from_usd(usd: float) -> int:
    """가격표 규칙(설계 H2 확정): VX = round(USD × 100). 100 VX ≈ $1(V8 VX Shop 안내)."""
    return int(round(float(usd) * 100))
