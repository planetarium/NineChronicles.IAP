"""아바타 주소 유도 관계(lib9c `avatar-state-{slot}`, HMAC-SHA1) 단위 시험."""

import pytest

from shared.utils.address import derive_avatar_address, is_derived_avatar

# 실제 체인 쌍(tests/utils/test_actions.py 의 지급 메모에 쓰인 agent·avatar).
REAL_AGENT = "0x9eaac29af78f88f8dbb5fad976c683e92f25fdb3"
REAL_AVATAR = "0x25b4ce744b7e0150ef9999b6eff5010b6d4a164a"  # 슬롯 0

# lib9c 규칙으로 직접 계산한 고정값 — 슬롯마다 다른 주소가 나온다.
AGENT = "0x12345678901234567890123456789012345678ab"
AGENT_SLOTS = [
    "0x1a3e21fd1332f3b17602bb291a4cbed4ff05e6f1",
    "0x32324a09249999409d9d16ec54427340aa595d17",
    "0xb7662e3e64bdfb478f251516a1b1f406e13613a2",
]


def test_real_pair_is_derived():
    assert derive_avatar_address(REAL_AGENT, 0) == REAL_AVATAR
    assert is_derived_avatar(REAL_AGENT, REAL_AVATAR)


@pytest.mark.parametrize("slot", [0, 1, 2])
def test_every_slot_is_derived(slot):
    assert derive_avatar_address(AGENT, slot) == AGENT_SLOTS[slot]
    assert is_derived_avatar(AGENT, AGENT_SLOTS[slot])


def test_slot_beyond_slot_count_is_not_accepted():
    assert not is_derived_avatar(AGENT, derive_avatar_address(AGENT, 3))


@pytest.mark.parametrize(
    "agent, avatar",
    [
        pytest.param("0x" + "1" * 40, "0x" + "2" * 40, id="fake-pair"),
        pytest.param(AGENT, REAL_AVATAR, id="avatar-of-other-agent"),
        pytest.param(REAL_AVATAR, REAL_AGENT, id="swapped"),
        pytest.param(REAL_AGENT, REAL_AGENT, id="agent-as-avatar"),
        pytest.param("0xx'y", REAL_AVATAR, id="malformed-agent"),
        pytest.param(REAL_AGENT, REAL_AVATAR + "0", id="malformed-avatar"),
        pytest.param(None, REAL_AVATAR, id="none"),
    ],
)
def test_not_derived(agent, avatar):
    assert not is_derived_avatar(agent, avatar)


def test_case_insensitive():
    assert is_derived_avatar(
        REAL_AGENT.upper().replace("0X", "0x"), REAL_AVATAR.upper().replace("0X", "0x")
    )
    assert is_derived_avatar("0x9EaAc29af78f88f8DbB5FAD976c683e92F25fDb3", REAL_AVATAR)
