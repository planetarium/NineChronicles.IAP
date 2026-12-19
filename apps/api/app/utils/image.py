import io

import structlog
from PIL import Image, UnidentifiedImageError

logger = structlog.get_logger(__name__)

JPEG_QUALITY = 90
# 작은 파일이라도 픽셀이 많으면 펼칠 때 메모리를 많이 쓴다. 상점 이미지는 800x410 이다.
MAX_PIXELS = 4096 * 4096


def compress_image(data: bytes) -> bytes:
    """
    투명한 부분이 없는 PNG 를 JPG 로 바꿔 용량을 줄인다. 그 밖의 파일은 받은 그대로 돌려준다.

    내용은 JPG 여도 파일 이름은 `.png` 를 그대로 써야 한다 — 게임 클라이언트가 SKU 로 `.png` 주소를
    만들고, 이미지 형식은 이름이 아니라 내용으로 판별한다.
    """
    try:
        # PNG 해석기만 쓴다. 다른 형식의 파일은 열지 않는다.
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if image.width * image.height > MAX_PIXELS:
                return data
            # 16비트 흑백(I;16)은 8비트로 바꿀 때 밝기가 깨진다.
            if image.mode.startswith("I"):
                return data
            # 투명색을 따로 지정한 PNG 는 16비트일 때 Pillow 가 투명한 부분을 놓친다.
            if image.mode != "P" and "transparency" in image.info:
                return data
            rgba = image.convert("RGBA")

        if rgba.getchannel("A").getextrema()[0] < 255:
            return data

        buffer = io.BytesIO()
        rgba.convert("RGB").save(
            buffer, "JPEG", quality=JPEG_QUALITY, subsampling=0, optimize=True
        )
    except UnidentifiedImageError:
        # PNG 가 아닌 파일(JPG 등)은 압축 대상이 아니다. 실패가 아니므로 경고를 남기지 않는다.
        return data
    except Exception as e:
        # 압축은 부가 기능이라, 실패해도 업로드는 원본으로 계속한다.
        logger.warning("Failed to compress image. Use the original.", error=str(e))
        return data

    compressed = buffer.getvalue()
    return compressed if len(compressed) < len(data) else data
