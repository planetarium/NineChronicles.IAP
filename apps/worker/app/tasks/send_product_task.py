import json
import logging
from typing import Any, Dict, Optional, Tuple

import structlog
from shared._crypto import Account
from shared._graphql import GQL
from shared.enums import PackageName, PlanetID, TxStatus
from shared.models.product import Product
from shared.models.receipt import Receipt
from shared.schemas.message import SendProductMessage
from shared.utils.grant import build_claim_data, create_grant_items_tx, promo_multiplier
from shared.utils.nonce import as_bytes, lock_planet_nonce, max_db_nonce, pick_nonce
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, joinedload, selectinload, scoped_session, sessionmaker

from app.celery_app import app
from app.config import config

logger = structlog.get_logger(__name__)
engine = create_engine(
    str(config.pg_dsn),
    pool_size=10,  # 기본 연결 수 증가
    max_overflow=20,  # 오버플로우 연결 수 증가
    pool_timeout=60,  # 연결 타임아웃 증가
    pool_recycle=3600,  # 연결 재사용 시간 (1시간)
    pool_pre_ping=True  # 연결 상태 확인
)


class _AlreadyCreated(Exception):
    """잠금 뒤 다시 읽은 영수증에 이미 tx 가 있다(같은 uuid 동시 처리)."""


def create_tx(sess: Session, account: Account, receipt: Receipt) -> bytes:
    if receipt.tx is not None:
        return bytes.fromhex(receipt.tx)

    logger.debug(f"Looking for product with ID: {receipt.product_id} for receipt: {receipt.uuid}")
    logger.debug(f"Session state: active={sess.is_active}")

    # First try a simple query without joins to see if the product exists
    simple_product = sess.scalar(select(Product).where(Product.id == receipt.product_id))
    logger.debug(f"Simple product lookup result: {simple_product}")

    if simple_product is None:
        error_msg = f"Product not found for product_id: {receipt.product_id} in receipt: {receipt.uuid}"
        logger.error(error_msg)
        raise ValueError(error_msg)

    # Test joinedload to confirm the issue (for debugging)
    try:
        joinedload_product = sess.scalar(
            select(Product)
            .options(joinedload(Product.fav_list))
            .options(joinedload(Product.fungible_item_list))
            .where(Product.id == receipt.product_id)
        )
        logger.debug(f"joinedload result: {joinedload_product}")
        if joinedload_product is None:
            logger.warning("joinedload returned None - this confirms the LEFT JOIN issue!")
    except Exception as e:
        logger.debug(f"joinedload test failed: {e}")
        # Don't re-raise the exception, continue with selectinload

    # Use selectinload to avoid joinedload issues with mixed NULL/non-NULL results
    # This is especially important when fav_count=0 and item_count=1
    try:
        product = sess.scalar(
            select(Product)
            .options(selectinload(Product.fav_list))
            .options(selectinload(Product.fungible_item_list))
            .where(Product.id == receipt.product_id)
        )
        logger.debug(f"Product lookup with selectinload result: {product}")

        # Check if product exists but relationships are empty
        if product is not None:
            logger.debug(f"Product found - fav_list count: {len(product.fav_list)}, fungible_item_list count: {len(product.fungible_item_list)}")
        else:
            logger.warning("selectinload returned None, this should not happen if simple query worked")

    except Exception as e:
        logger.warning(f"selectinload failed: {e}, falling back to separate queries")
        # Fallback: load product and related data separately
        product = simple_product
        # Explicitly load the relationships using separate queries
        try:
            sess.refresh(product, ['fav_list', 'fungible_item_list'])
            logger.debug(f"After refresh - fav_list count: {len(product.fav_list)}, fungible_item_list count: {len(product.fungible_item_list)}")
        except Exception as refresh_error:
            logger.warning(f"refresh failed: {refresh_error}, using manual loading")
            # Manual loading as last resort
            from shared.models.product import FungibleAssetProduct, FungibleItemProduct
            product.fav_list = sess.scalars(
                select(FungibleAssetProduct).where(FungibleAssetProduct.product_id == product.id)
            ).all()
            product.fungible_item_list = sess.scalars(
                select(FungibleItemProduct).where(FungibleItemProduct.product_id == product.id)
            ).all()
            logger.debug(f"After manual loading - fav_list count: {len(product.fav_list)}, fungible_item_list count: {len(product.fungible_item_list)}")

    if product is None:
        error_msg = f"Product not found for product_id: {receipt.product_id} in receipt: {receipt.uuid}"
        logger.error(error_msg)
        raise ValueError(error_msg)

    package_name = PackageName(receipt.package_name)
    is_v8 = package_name == PackageName.NINE_CHRONICLES_V8
    memo = json.dumps(
        {
            "iap": {
                "g_sku": product.google_sku,
                # V8(VX) 결제는 앱스토어 결제가 아니다 — a_sku 대신 v_sku 로 결제 수단을 표시한다(클라 알림은 g_sku 로 상품을 찾는다)
                "a_sku": (
                    None
                    if is_v8
                    else product.apple_sku_k
                    if package_name == PackageName.NINE_CHRONICLES_K
                    else product.apple_sku
                ),
                # Web payment uses google_sku as the primary identifier
                "w_sku": (
                    product.google_sku
                    if package_name == PackageName.NINE_CHRONICLES_WEB
                    else None
                ),
                **({"v_sku": product.google_sku} if is_v8 else {}),
            }
        }
    )

    planet_id = PlanetID(receipt.planet_id)
    # 구성품→티커 변환·액션·서명은 shared.utils.grant 한 곳에 있다. 무영수증 지급
    #   (grant_outbox, PLD-1564)도 같은 함수를 쓴다 — 여기서 복제하면 두 경로가 다른 tx 를 만든다.
    claim_data = build_claim_data(product, multiplier=promo_multiplier(planet_id))
    logger.debug(f"Total claim_data items: {len(claim_data)}")

    return create_grant_items_tx(
        account=account,
        planet_id=planet_id,
        avatar_addr=receipt.avatar_addr,
        claim_data=claim_data,
        nonce=receipt.nonce,
        memo=memo,
    )


def stage_tx(receipt: Receipt) -> Tuple[bool, str, Optional[str]]:
    """Stage transaction to the blockchain node.

    Returns:
        Tuple[bool, str, Optional[str]]: (success, message, tx_id)
        If node is down, returns (False, error_message, None)
    """
    logging.debug(f"STAGE: {config.stage} || REGION: {config.region_name}")
    try:
        gql = GQL(
            config.converted_gql_url_map[receipt.planet_id], config.headless_jwt_secret
        )
        return gql.stage(bytes.fromhex(receipt.tx))
    except Exception as e:
        error_msg = f"Failed to connect to node for planet {receipt.planet_id}: {str(e)}"
        logger.error(error_msg)
        return False, error_msg, None


def handle(message: SendProductMessage):
    """
    Receive purchase/buyer data from IAP server and create Tx to 9c.

    Receiving data
    - inventory_addr (str): Target inventory address to receive items
    - product_id (int): Target product ID to send to buyer
    - uuid (uuid): UUID of receipt-tx pair managed by DB
    """
    results = []
    sess = scoped_session(sessionmaker(bind=engine))

    try:
        receipt = sess.scalar(select(Receipt).where(Receipt.uuid == message.uuid))
        logger.debug(f"Receipt lookup result for UUID {message.uuid}: {receipt}")

        if not receipt:
            # Receipt not found
            success, msg, tx_id = (
                False,
                f"Receipt with UUID {message.uuid} not found in database",
                None,
            )
            logger.error(msg)
            return results

        if receipt.tx_status is not None and receipt.tx_status == TxStatus.SUCCESS:
            logger.info(f"{message.uuid} is already sent with Tx : {receipt.tx_id}")
            return

        account = Account(config.kms_key_id)

        # 지연 초기화를 지원하는 커스텀 딕셔너리 클래스
        class LazyGQLDict(dict):
            """지연 초기화를 지원하는 GQL 딕셔너리"""
            def __init__(self, gql_url_map, jwt_secret):
                super().__init__()
                self._gql_url_map = gql_url_map
                self._jwt_secret = jwt_secret
                self._failed_planets = set()  # 초기화 실패한 planet 추적

            def __missing__(self, key: PlanetID):
                """키가 없을 때 자동으로 GQL 객체 생성 (지연 초기화)"""
                if key in self._failed_planets:
                    # 이미 실패한 planet은 None 반환
                    return None

                try:
                    gql = GQL(
                        self._gql_url_map[key],
                        self._jwt_secret
                    )
                    self[key] = gql
                    logger.info(f"GQL client created for planet {key}")
                    return gql
                except Exception as e:
                    logger.error(f"Failed to create GQL client for planet {key}: {e}")
                    self._failed_planets.add(key)
                    return None

        # 지연 초기화를 지원하는 gql_dict 생성
        gql_dict = LazyGQLDict(config.converted_gql_url_map, config.headless_jwt_secret)

        # DB 최대 nonce 는 채번 직전에 **자문 잠금 안에서** 읽는다(아래 max_db_nonce).
        #   핸들러 진입 시 한 번 읽어두면 그 사이 커밋된 다른 경로(무영수증 지급 grant_outbox,
        #   PLD-1564 — 같은 KMS 지갑을 쓴다)의 nonce 를 놓쳐 같은 값을 두 번 발급한다.
        nonce_dict = {}
        target_list = []

        logger.debug(f"UUID : {message.uuid}")
        if receipt.tx_id:
            # Tx already staged
            success, msg, tx_id = (
                False,
                f"{receipt.uuid} is already treated with Tx : {receipt.tx_id}",
                None,
            )
            logger.warning(msg)
        elif receipt.tx:
            # Tx already created - stage만 시도
            target_list.append((receipt, message.uuid))
            logger.info(f"{receipt.uuid} already has created tx with nonce {receipt.nonce}")
        else:
            # Fresh receipt - 노드 연결 확인 필요
            planet_id = PlanetID(receipt.planet_id)

            # gql_dict에 접근하면 자동으로 지연 초기화됨
            gql = gql_dict[planet_id]

            if gql is None:
                # 노드가 다운되어 있으면 해당 receipt는 처리하지 않음
                error_msg = f"Planet {planet_id} node is down, skipping receipt {receipt.uuid}"
                logger.warning(error_msg)
                result = {
                    "sqs_message_id": message.uuid,
                    "success": False,
                    "message": error_msg,
                    "uuid": str(receipt.uuid),
                    "tx_id": None,
                    "nonce": None,
                    "order_id": str(receipt.order_id),
                }
                results.append(result)
                return results

            # 노드가 정상이면 nonce 조회 및 트랜잭션 생성
            #   (nonce 를 새로 고르는 경우 CREATED 표시는 잠금 뒤 다시 읽은 다음에 한다 — 미리 바꿔 두면 자동 flush 가 먼저 나간다)
            if receipt.nonce is not None:
                receipt.tx_status = TxStatus.CREATED
            if receipt.nonce is None:
                # nonce_dict에 값이 있으면 사용, 없으면 노드에서 가져오기
                # 노드에서 가져올 때 실패하면 해당 receipt는 처리하지 않음
                def get_nonce_from_node():
                    """노드에서 nonce를 가져오는 헬퍼 함수"""
                    nonce = gql_dict[receipt.planet_id].get_next_nonce(account.address)
                    if nonce == -1:
                        raise ValueError(f"Failed to get nonce from node for planet {receipt.planet_id}")
                    return nonce

                try:
                    planet_key = as_bytes(receipt.planet_id)
                    # 노드 조회는 잠금 밖에서(네트워크 호출).
                    node_nonce = nonce_dict.get(planet_key)
                    if node_nonce is None:
                        node_nonce = get_nonce_from_node()
                    # 행성별 자문 잠금 — 이 트랜잭션의 commit(바로 아래 create_tx 다음)에서 풀린다.
                    #   무영수증 지급(grant_outbox)이 **같은 지갑**으로 tx 를 내므로, 이쪽이
                    #   잠그지 않으면 "둘 다 같은 값을 골라 하나가 영구 스테이징 실패" 하는 창이
                    #   남는다(손해 보는 쪽이 결제면 유상 미지급). 잠금은 커밋 순서를 바꾸지 않는다.
                    lock_planet_nonce(sess, receipt.planet_id)
                    # 같은 영수증 uuid 가 두 번 발행돼 두 처리기가 동시에 여기 오면(웹훅 재시도·재발행 등) 둘 다
                    #   시작 때 읽은 "tx 없음"을 믿고 nonce N·N+1 로 grant_items tx 를 두 개 만든다. 잠금 뒤 행을
                    #   잠그고 다시 읽어, 그사이 다른 처리기가 tx 를 만들었으면 그것을 재사용(스테이징만)하거나 끝낸다.
                    sess.scalar(
                        select(Receipt)
                        .where(Receipt.id == receipt.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if receipt.tx_id or receipt.tx is not None:
                        raise _AlreadyCreated()
                    receipt.tx_status = TxStatus.CREATED
                    receipt.nonce = pick_nonce(
                        node_nonce,
                        # DB stored nonce (receipt + grant_outbox) — 잠금 안에서 읽어야
                        #   방금 커밋된 다른 경로의 nonce 를 본다.
                        max_db_nonce(sess, planet_key),
                    )
                except _AlreadyCreated:
                    logger.warning(
                        f"[SEND_PRODUCT_DUP] {receipt.uuid} already has tx (nonce {receipt.nonce}) "
                        f"created by a concurrent handler — reusing, not creating another"
                    )
                    if receipt.tx_id:
                        sess.commit()
                        return results
                    target_list.append((receipt, message.uuid))
                    sess.commit()
                    receipt = None
                except (ValueError, Exception) as e:
                    # 노드에서 nonce를 가져오지 못함
                    error_msg = f"Failed to get nonce from node for planet {receipt.planet_id}, skipping receipt {receipt.uuid}: {str(e)}"
                    logger.error(error_msg)
                    result = {
                        "sqs_message_id": message.uuid,
                        "success": False,
                        "message": error_msg,
                        "uuid": str(receipt.uuid),
                        "tx_id": None,
                        "nonce": None,
                        "order_id": str(receipt.order_id),
                    }
                    results.append(result)
                    return results

            if receipt is not None:
                receipt.tx = create_tx(sess, account, receipt).hex()
                nonce_dict[as_bytes(receipt.planet_id)] = receipt.nonce + 1
                target_list.append((receipt, message.uuid))
                logger.info(f"{receipt.uuid}: Tx created with nonce: {receipt.nonce}")
                sess.add(receipt)
        sess.commit()

        # Stage created tx
        logger.info(f"Stage {len(target_list)} receipts")
        for _receipt, _uuid in target_list:
            success, msg, tx_id = stage_tx(_receipt)

            if success:
                _receipt.tx_id = tx_id
                _receipt.tx_status = TxStatus.STAGED
            else:
                # Stage 실패 시 (노드 다운 등) 상태는 CREATED로 유지하여 나중에 재시도 가능
                logger.warning(f"Failed to stage tx for {_uuid}: {msg}")
                # tx_status는 이미 CREATED이므로 변경하지 않음

            sess.add(_receipt)
            sess.commit()

            result = {
                "sqs_message_id": _uuid,
                "success": success,
                "message": msg,
                "uuid": str(_receipt.uuid) if _receipt else None,
                "tx_id": str(_receipt.tx_id) if _receipt else None,
                "nonce": str(_receipt.nonce) if _receipt else None,
                "order_id": str(_receipt.order_id) if _receipt else None,
            }
            results.append(result)
            if success:
                logger.info(json.dumps(result))
            else:
                logger.error(json.dumps(result))

    finally:
        # Always close the session to prevent connection pool exhaustion
        if sess is not None:
            sess.close()
            logger.debug("Session closed successfully")

    return results


@app.task(
    name="iap.send_product",
    bind=True,
    max_retries=3,
    default_retry_delay=30,
    acks_late=True,
    priority=0,
    queue="product_queue",
)
def send_product(self, message: Dict[str, Any]) -> str:
    """
    Process claim messages as a Celery task

    Args:
        self: Task instance
        message: The message data from RabbitMQ/task queue

    Returns:
        str: Processing result message
    """
    try:
        logger.info("Send product", message=message)
        send_product_message = SendProductMessage.model_validate(message)
        handle(send_product_message)
        return "Send product successfully"
    except Exception as exc:
        logger.error("Error processing send product", message=message, exc_info=exc)
        self.retry(exc=exc)
