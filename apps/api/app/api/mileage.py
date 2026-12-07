from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header
from shared.enums import PlanetID
from shared.schemas.mileage import MileageSchema
from shared.utils.address import format_addr, is_valid_address
from sqlalchemy.orm import Session

from app.config import config
from app.dependencies import session
from app.requester_auth import check_requester
from app.utils import find_mileage

router = APIRouter(
    prefix="/mileage",
    tags=["Mileage"],
)


@router.get("", response_model=MileageSchema)
def get_mileage(
    agent_addr: str,
    planet_id: str,
    authorization: Annotated[Optional[str], Header()] = None,
    sess: Session = Depends(session),
):
    # 무인증 조회라 잔고 훑기에 쓰였고(2026-12-07), 예전엔 없는 주소면 행을 만들어 임의 문자열
    #   (`0x../../etc/passwd` 등)이 mileage 테이블에 쌓였다. 형식·플래닛을 DB 전에 확인하고,
    #   조회는 읽기만 한다 — 행은 구매(get_mileage/upsert_mileage) 때만 생긴다.
    agent_addr = format_addr(agent_addr)
    if not is_valid_address(agent_addr):
        raise ValueError("Invalid address format: agent_addr")
    planet = PlanetID(bytes(planet_id, "utf-8"))
    check_requester(
        authorization,
        agent_addr,
        enforce=config.require_requester_auth_for_lookup,
        endpoint="GET /mileage",
    )

    mileage = find_mileage(sess, agent_addr)
    if mileage is None:
        # 행이 없으면 잔고 0. id 는 저장된 행이 없다는 뜻으로 0 을 준다.
        return MileageSchema(id=0, agent_addr=agent_addr, mileage=0, planet_id=planet)
    return MileageSchema(
        id=mileage.id,
        agent_addr=mileage.agent_addr,
        mileage=mileage.mileage,
        planet_id=planet,
    )
