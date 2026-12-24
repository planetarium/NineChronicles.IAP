from typing import Optional
from uuid import uuid4

import structlog
import uvicorn
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi_cache import FastAPICache
from fastapi_cache.backends.inmemory import InMemoryBackend
from pydantic.v1.error_wrappers import _display_error_type_and_ctx
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.status import HTTP_400_BAD_REQUEST, HTTP_500_INTERNAL_SERVER_ERROR

from app import api, v8_env
from app.config import config
from app.exceptions import ReceiptNotFoundException
from shared.consts import PROD_STAGES
from shared.validator.onestore import warn_if_sandbox_host_on_prod

logger = structlog.get_logger(__name__)

__VERSION__ = "0.1.0"


def api_docs_urls(stage: str, expose: Optional[bool]) -> dict:
    """/docs·/redoc·/openapi.json 경로. 운영(PROD_STAGES)은 기본으로 끈다.

    운영의 openapi.json 이 무인증으로 열려 있어 전 엔드포인트·스키마가 그대로 보였다(2026-12-07
    `/openapi.json`·`/docs`·`/redoc` 요청 확인). 클라이언트 코드 생성은 인터널 문서로 한다.
    `API_EXPOSE_API_DOCS` 로 어느 쪽이든 덮을 수 있다.
    """
    if expose is None:
        expose = stage not in PROD_STAGES
    if not expose:
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}


app = FastAPI(
    title="Nine Chronicles In-app Purchase Validation Service",
    description="",
    version=__VERSION__,
    debug=config.debug,
    openapi_prefix=f"/{config.stage}",
    **api_docs_urls(config.stage, config.expose_api_docs),
)


@app.on_event("startup")
async def startup():
    FastAPICache.init(InMemoryBackend())
    # 설정 사고를 기동 시점에 시끄럽게 만든다 — resolve_host 가 이미 무시하므로 지급은 안 새지만,
    #   메인넷에 이 키가 들어왔다는 건 시크릿 병합이 잘못됐다는 신호다.
    warn_if_sandbox_host_on_prod(
        config.onestore_sandbox_host, config.stage in PROD_STAGES, logger
    )
    v8_env.log_develop_status(logger)


@app.middleware("http")
async def log_request_response(request: Request, call_next):
    logger.info(f"[{request.method}] {request.url}")
    response = await call_next(request)
    if response.status_code == 200:
        logger.info(f"Request success with {response.status_code}")
    else:
        logger.error(f"Request failed with {response.status_code}")
    return response


# Error handler
@app.exception_handler(RequestValidationError)
def handle_validation_error(request: Request, e: RequestValidationError):
    logger.error(e)
    ers = e.errors()
    return JSONResponse(
        status_code=HTTP_400_BAD_REQUEST,
        content={
            "message": f"{len(ers)} validation errors found",
            "detail": [
                {
                    "location": f"{e['loc']}",
                    "error_type": _display_error_type_and_ctx(e)
                }
                for e in ers
            ],
        }
    )


def handle_400(e):
    logger.error(e)
    return JSONResponse(status_code=HTTP_400_BAD_REQUEST, content=str(e))


@app.exception_handler(ValueError)
def handle_value_error(request: Request, e: ValueError):
    return handle_400(e)


@app.exception_handler(ReceiptNotFoundException)
def handle_receipt_not_found(request: Request, e: ReceiptNotFoundException):
    return handle_400(e)


@app.exception_handler(Exception)
def handle_500(request, e):
    """
    This can cause Exception inside itself: Please track https://github.com/tiangolo/fastapi/discussions/8647

    응답에 예외 원문을 싣지 않는다 — IntegrityError 면 SQL 문·컬럼·파라미터가 그대로 나갔다
    (2026-12-07). 상세는 로그에 남기고, 응답에는 로그를 찾을 error_id 만 준다.
    """
    error_id = uuid4().hex[:12]
    # 트레이스백은 Starlette 가 이 핸들러 뒤에 예외를 다시 던져 서버 로그에 남는다 — 여기선 id 만 잇는다.
    logger.error(f"[UNHANDLED_ERROR] error_id={error_id} :: {type(e).__name__}: {e}")
    return JSONResponse(
        status_code=HTTP_500_INTERNAL_SERVER_ERROR,
        content=f"An unexpected error occurred. Please contact to administrator. :: error_id={error_id}",
    )


@app.get("/ping", tags=["Default"])
def ping():
    """
    This API is for test connectivity.

    This API always returns string "pong" with HTTP status code 200
    """
    return "pong"


@app.get("/robots.txt", response_class=FileResponse, tags=["Default"], summary="Returns robots.txt")
def robots():
    """
    This API returns standard robots.txt file.

    The robots.txt blocks all agent for all routes.
    """
    return "iap/robots.txt"


@app.get("/favicon.png", response_class=FileResponse, tags=["Default"])
def favicon():
    return "iap/frontend/build/favicon.png"


# V8(Verse8) 게임 iframe 출처 CORS — 설정한 정확한 출처만(기본 비어 있음 = 미들웨어 없음, 기존과 같음)
_v8_origins = v8_env.cors_origins()
if _v8_origins:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_v8_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        # authorization: /api/v8/intent 의 요청자 증명(ES256K 유저 토큰 — app/requester_auth.py)
        allow_headers=["content-type", "x-v8-auth", "x-iap-packagename", "authorization"],
        allow_credentials=False,
    )

app.include_router(api.router)

if __name__ == "__main__":
    workers = config.workers
    timeout_keep_alive = config.timeout_keep_alive
    host = config.host
    port = config.port

    uvicorn.run(
        "main:app",
        reload=config.debug,
        host=host,
        port=port,
        workers=workers,
        timeout_keep_alive=timeout_keep_alive,
    )
