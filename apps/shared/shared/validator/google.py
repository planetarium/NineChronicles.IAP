from typing import Tuple, Optional

from shared.enums import GooglePurchaseState, PackageName
from shared.utils.google import get_google_client
from shared.schemas.receipt import GooglePurchaseSchema


def ack_google(credential: str, package_name: PackageName, sku: str, token: str):
    client = get_google_client(credential)
    try:
        (
            client.purchases()
            .products()
            .acknowledge(packageName=package_name.value, productId=sku, token=token)
            .execute()
        )
    except Exception as e:
        print(e)


def validate_google(
    credential: str, package_name: str, order_id: str, sku: str, token: str
) -> Tuple[bool, str, Optional[GooglePurchaseSchema]]:
    client = get_google_client(credential)
    try:
        resp = GooglePurchaseSchema(
            **(
                client.purchases()
                .products()
                .get(packageName=package_name, productId=sku, token=token)
                .execute()
            )
        )
        if resp.purchaseState != GooglePurchaseState.PURCHASED:
            return (
                False,
                f"Purchase state of this receipt is not valid: {resp.purchaseState.name}",
                resp,
            )
        if resp.orderId != order_id:
            return (
                False,
                f"Order ID mismatch from request and token: {order_id} :: {resp.orderId}",
                resp,
            )
        # 응답 productId 가 요청 SKU 와 다르면 거절한다 — 싼 SKU 구매 토큰을 비싼 SKU 로 내밀어도
        #   API 가 거부하는지 문서가 보장하지 않는다(2026-12-07 점검). productId 는 "May not be
        #   present" 라 없으면 대조하지 않는다(요청 SKU 로 조회한 결과다).
        if resp.productId is not None and resp.productId != sku:
            return (
                False,
                f"Product ID mismatch from request and token: {sku} :: {resp.productId}",
                resp,
            )
        return True, "", resp

    except Exception as e:
        return False, f"Error occurred validating google receipt: {e}", None
