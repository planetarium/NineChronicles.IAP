import hashlib
import hmac
import re


def format_addr(addr: str) -> str:
    """
    Check and reformat input address if not starts with `0x`.
    """
    if not addr.startswith("0x"):
        addr = f"0x{addr}"
    return addr.lower()


# 9c 주소(agent·avatar) 형식. `\Z` 를 쓴다 — `$` 는 끝 개행 하나를 허용한다.
ADDRESS_PATTERN = re.compile(r"^0x[0-9a-fA-F]{40}\Z")


def is_valid_address(addr) -> bool:
    """`0x` + 16진 40자인가. 0x 가 없는 값은 먼저 `format_addr` 로 맞춘 뒤 부른다."""
    return isinstance(addr, str) and ADDRESS_PATTERN.match(addr) is not None


def short_addr(addr, limit: int = 50) -> str:
    """로그에 남길 주소 표기 — 공격 입력이 길 수 있어 자르고 repr 로 감싼다."""
    text = repr(addr)
    return text if len(text) <= limit else f"{text[:limit]}…(len={len(str(addr))})"


# 아바타 주소 유도 규칙 — lib9c `CreateAvatar.DeriveFormat`("avatar-state-{0}") +
#   `AddressExtension.Derive`(HMAC-SHA1, 키 = UTF-8 문자열, 메시지 = agent 주소 20바이트).
#   슬롯은 `GameConfig.SlotCount`(3) 개.
AVATAR_DERIVE_FORMAT = "avatar-state-{0}"
AVATAR_SLOT_COUNT = 3


def derive_avatar_address(agent_addr: str, slot: int) -> str:
    """agent 의 `slot` 번째 아바타 주소(`0x`+소문자). agent 는 `is_valid_address` 를 지난 값이어야 한다."""
    key = AVATAR_DERIVE_FORMAT.format(slot).encode("utf-8")
    digest = hmac.new(key, bytes.fromhex(agent_addr[2:]), hashlib.sha1).hexdigest()
    return f"0x{digest}"


def is_derived_avatar(agent_addr, avatar_addr) -> bool:
    """`avatar_addr` 가 `agent_addr` 의 아바타 슬롯(0~2) 주소 중 하나인가. 대소문자 무관.

    노드 조회 없이 하는 1차 검사다 — 맞아도 아바타가 아직 만들어지지 않았을 수 있다.
    형식이 틀린 값은 False.
    """
    if not (is_valid_address(agent_addr) and is_valid_address(avatar_addr)):
        return False
    avatar = avatar_addr.lower()
    return any(
        derive_avatar_address(agent_addr, slot) == avatar
        for slot in range(AVATAR_SLOT_COUNT)
    )
