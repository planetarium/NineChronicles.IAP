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
