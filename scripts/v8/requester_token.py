#!/usr/bin/env python3
"""시험용 요청자 증명 — 로컬 시험 agent 키(파일, 권한 600)로 IAP 요청자 증명(app/requester_auth.py, ES256K 유저 토큰 —
Unity `ArenaServiceManager.CreateJwt` 와 같은 모양)을 만든다. 키는 출력하지 않는다.
  python scripts/v8/requester_token.py --key /tmp/agent.key --address     → agent 주소
  python scripts/v8/requester_token.py --key /tmp/agent.key --avatar 0    → 슬롯 0 아바타 주소(lib9c avatar-state-0 유도)
  python scripts/v8/requester_token.py --key /tmp/agent.key               → Authorization 값("Bearer …")
/api/v8/intent 는 무료·마일리지 상품에서 이 증명을 늘 요구한다. 로컬·시험 전용 키다(실제 agent 키를 넣지 말 것).
"""
import argparse
import base64
import json
import os
import sys
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "apps", "shared"))
from shared.utils.address import derive_avatar_address  # noqa: E402


def load_key(path):
    if not os.path.exists(path):
        key = ec.generate_private_key(ec.SECP256K1())
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(format(key.private_numbers().private_value, "064x"))
    with open(path) as f:
        return ec.derive_private_key(int(f.read().strip(), 16), ec.SECP256K1())


def address(key) -> str:
    from Crypto.Hash import keccak

    raw = key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    k = keccak.new(digest_bits=256)
    k.update(raw[1:])
    return "0x" + k.hexdigest()[-40:]


def token(key, ttl: int) -> str:
    now = int(time.time())
    payload = {"sub": key.public_key().public_bytes(Encoding.X962, PublicFormat.CompressedPoint).hex(),
               "iat": now, "exp": now + ttl, "aud": "iap"}
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode()
    sig = key.sign(payload_bytes, ec.ECDSA(hashes.SHA256()))
    enc = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")  # noqa: E731
    return "Bearer " + ".".join([enc(json.dumps({"alg": "ES256K", "typ": "JWT"}).encode()), enc(payload_bytes), enc(sig)])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", required=True)
    ap.add_argument("--address", action="store_true")
    ap.add_argument("--avatar", type=int)
    ap.add_argument("--ttl", type=int, default=3600)
    a = ap.parse_args()
    key = load_key(a.key)
    if a.address:
        print(address(key))
    elif a.avatar is not None:
        print(derive_avatar_address(address(key), a.avatar))
    else:
        print(token(key, a.ttl))


if __name__ == "__main__":
    main()
