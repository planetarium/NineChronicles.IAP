import logging
import re
from datetime import datetime, timezone
from typing import Annotated, Optional
from uuid import uuid4

import requests
from fastapi import APIRouter, Depends, Header, HTTPException
from shared.enums import PackageName, PlanetID, ReceiptStatus, Store
from shared.models.product import Product
from shared.models.receipt import Receipt
from shared.schemas.message import SendProductMessage
from shared.schemas.redeem import (
    RedeemErrorResponseSchema,
    RedeemRequestSchema,
    RedeemResponseSchema,
)
from shared.utils.address import format_addr, is_valid_address, short_addr
from sqlalchemy import or_, select
from sqlalchemy.orm import joinedload

from app.api.purchase import verify_avatar_owner_of
from app.celery import send_to_worker
from app.config import config
from app.dependencies import session
from app.requester_auth import check_requester
from app.utils import generate_redeem_jwt

router = APIRouter(
    prefix="/redeem-codes",
    tags=["Redeem"],
)

logger = logging.getLogger(__name__)

# 리딤 코드(`9C-PLT-A3F7-9B2C-E8D1-4F6A` 같은 꼴). 앞뒤 공백은 검사에서만 뺀다 — 포탈이 trim 으로
#   검사하고 원문을 보내므로, 외부 API 에는 지금처럼 받은 값을 그대로 넘긴다.
#   형식의 원본은 외부 리딤 서비스라 문자 집합은 넉넉히(영숫자·`-`·`_`) 둔다.
REDEEM_CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{4,64}\Z")
# 리딤 백엔드의 사용자 식별자(포탈은 user uuid 를 보낸다).
TARGET_USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:@-]{1,128}\Z")
PACKAGE_NAMES = {x.value for x in PackageName}


def reject_bad_redeem_input(request: RedeemRequestSchema) -> PlanetID:
    """외부 API(= 코드 소진)를 부르기 전에 입력 형식을 본다. 틀리면 400. 플래닛을 돌려준다.

    예전엔 planet_id 를 코드 소진 **뒤에** 파싱해서, 틀린 값이면 코드만 쓰이고 영수증은 안 생겼다.
    """
    bad = []
    if not REDEEM_CODE_PATTERN.match((request.code or "").strip()):
        bad.append("code")
    if not TARGET_USER_ID_PATTERN.match(request.target_user_id or ""):
        bad.append("target_user_id")
    if request.package_name and request.package_name not in PACKAGE_NAMES:
        bad.append("package_name")
    planet_id = None
    try:
        planet_id = PlanetID(bytes(request.planet_id or "", "utf-8"))
    except ValueError:
        pass
    if planet_id is None or planet_id not in config.converted_gql_url_map:
        bad.append("planet_id")
    if bad:
        raise HTTPException(status_code=400, detail=f"Invalid input: {', '.join(bad)}")
    return planet_id


@router.post("/redeem", response_model=RedeemResponseSchema)
def redeem_code(
    request: RedeemRequestSchema,
    authorization: Annotated[Optional[str], Header()] = None,
    sess=Depends(session),
):
    """
    Redeem Code 사용 처리

    외부 API를 호출하여 Redeem Code를 사용 처리하고, 성공 시 Receipt를 생성하여 grant_items transaction을 생성합니다.
    """
    try:
        # 서비스 ID 검증: 9C만 허용
        if request.service_id.upper() != "9C":
            logger.error(f"Service ID not allowed: {request.service_id}. Only '9C' is allowed.")
            raise HTTPException(
                status_code=403,
                detail=f"Service ID '{request.service_id}' is not allowed. Only '9C' service is allowed for redeem."
            )

        # 주소 형식 검증 — 외부 API 를 부르면 코드가 소진되므로 그 전에 끊는다.
        #   형식이 틀린 주소로는 지급 tx 가 성공할 수 없다(2026-12-07 가짜 주소 시도).
        bad = [
            name
            for name, value in (
                ("agent_address", request.agent_address),
                ("avatar_address", request.avatar_address),
            )
            if not (value and is_valid_address(format_addr(value)))
        ]
        if bad:
            logger.warning(
                f"[INVALID_ADDRESS] redeem :: agent={short_addr(request.agent_address)} "
                f"avatar={short_addr(request.avatar_address)}"
            )
            raise HTTPException(
                status_code=400,
                detail=f"Invalid address format: {', '.join(bad)}",
            )

        planet_id = reject_bad_redeem_input(request)
        agent_address = format_addr(request.agent_address)
        avatar_address = format_addr(request.avatar_address)

        # 요청자가 이 agent 의 주인인지(app/requester_auth.py). 기본은 로그만, 설정을 켜면 거절.
        check_requester(
            authorization,
            agent_address,
            enforce=config.require_requester_auth_for_purchase,
            endpoint="POST /redeem-codes/redeem",
        )

        # 코드를 쓰기 전에 지급 대상 아바타가 체인에 있고 이 agent 소유인지 본다 — 없는 아바타로
        #   쓰면 코드만 소진되고 지급 tx 는 실패한다(#507 의 /mileage·/free 와 같은 확인).
        owner_error = verify_avatar_owner_of(planet_id, agent_address, avatar_address)
        if owner_error:
            logger.warning(
                f"[REDEEM_AVATAR_REJECTED] {owner_error} :: "
                f"agent={agent_address} avatar={avatar_address}"
            )
            raise HTTPException(
                status_code=503 if owner_error.startswith("Avatar lookup failed") else 400,
                detail=owner_error,
            )

        # serviceId 기반으로 JWT 토큰 생성
        try:
            redeem_token = generate_redeem_jwt(request.service_id)
        except ValueError as e:
            logger.error(f"Invalid service_id: {request.service_id}")
            raise HTTPException(
                status_code=400,
                detail=f"Invalid service_id: {request.service_id}"
            )

        # 외부 API URL 구성
        api_url = f"{config.redeem_api_base_url}/redeem-codes/redeem"

        # 요청 헤더에 생성한 JWT 토큰 포함
        headers = {
            "Authorization": f"Bearer {redeem_token}",
            "Content-Type": "application/json",
        }

        # 요청 본문 구성
        payload = {
            "code": request.code,
            "target_user_id": request.target_user_id,
        }

        # 외부 API 호출
        response = requests.post(api_url, json=payload, headers=headers, timeout=30)

        # 응답 처리
        if response.status_code == 201:
            # 성공 응답
            response_data = response.json()
            redeem_response = RedeemResponseSchema(**response_data)

            # product_code로 Product 조회 (google_sku, apple_sku, apple_sku_k 중 하나와 매칭)
            product = sess.scalar(
                select(Product)
                .options(joinedload(Product.fav_list))
                .options(joinedload(Product.fungible_item_list))
                .where(
                    Product.active.is_(True),
                    or_(
                        Product.google_sku == redeem_response.product_code,
                        Product.apple_sku == redeem_response.product_code,
                        Product.apple_sku_k == redeem_response.product_code,
                    ),
                )
            )

            if not product:
                logger.error(f"Product not found for product_code: {redeem_response.product_code}")
                raise HTTPException(
                    status_code=404,
                    detail=f"Product not found for product_code: {redeem_response.product_code}"
                )

            # Package name 처리
            package_name = request.package_name
            if not package_name:
                # 기본값 설정
                package_name = (
                    PackageName.NINE_CHRONICLES_M.value
                    if config.stage == "mainnet"
                    else PackageName.NINE_CHRONICLES_M.value
                )

            # Receipt 생성
            order_id = f"REDEEM-{request.code}-{uuid4()}"
            receipt = Receipt(
                store=Store.REDEEM,
                package_name=package_name,
                data={
                    "code": request.code,
                    "product_code": redeem_response.product_code,
                    "target_user_id": request.target_user_id,
                },
                # 위 형식 검증과 같은 값(`format_addr`: `0x` + 소문자)으로 저장한다.
                agent_addr=agent_address,
                avatar_addr=avatar_address,
                order_id=order_id,
                purchased_at=datetime.now(timezone.utc),
                product_id=product.id,
                planet_id=planet_id.value,
                status=ReceiptStatus.VALID,
            )

            sess.add(receipt)
            sess.commit()
            sess.refresh(receipt)

            # Celery worker로 전송하여 grant_items transaction 생성
            send_product_message = SendProductMessage(uuid=str(receipt.uuid))
            task_id = send_to_worker("iap.send_product", send_product_message.model_dump())
            logger.debug(
                f"Task for redeem code {receipt.uuid} sent to Celery worker with task_id: {task_id}"
            )

            return redeem_response
        elif response.status_code == 401:
            # JWT 인증 실패
            raise HTTPException(
                status_code=401,
                detail="JWT authentication failed"
            )
        elif response.status_code == 403:
            # 잘못된 프로젝트
            error_data = response.json()
            error_schema = RedeemErrorResponseSchema(**error_data)
            raise HTTPException(
                status_code=403,
                detail=error_schema.message
            )
        elif response.status_code == 404:
            # 존재하지 않는 코드
            error_data = response.json()
            error_schema = RedeemErrorResponseSchema(**error_data)
            raise HTTPException(
                status_code=404,
                detail=error_schema.message
            )
        elif response.status_code == 409:
            # 이미 사용된 코드
            error_data = response.json()
            error_schema = RedeemErrorResponseSchema(**error_data)
            raise HTTPException(
                status_code=409,
                detail=error_schema.message
            )
        else:
            # 기타 에러
            logger.error(
                f"Unexpected status code from redeem API: {response.status_code}, "
                f"response: {response.text}"
            )
            raise HTTPException(
                status_code=500,
                detail="Internal server error while processing redeem code"
            )

    except requests.exceptions.RequestException as e:
        logger.error(f"Network error while calling redeem API: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail="Network error while processing redeem code"
        )
    except HTTPException:
        # HTTPException은 그대로 재발생
        raise
    except Exception as e:
        logger.error(f"Unexpected error while processing redeem code: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail="Internal server error while processing redeem code"
        )
