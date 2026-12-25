#!/usr/bin/env python3
"""시험용 V8 게임 토큰 — 로컬 시험 키(파일, 권한 600)로 g2-sync 와 같은 형식의 `?auth=` 값을 만든다.
키는 출력하지 않는다. 서명자 주소(공개)는 `--signer` 로 출력해 IAP 의 API_V8_GAME_TOKEN_SIGNER 에 넣는다.
  python scripts/v8/test_token.py --key /tmp/v8_test_signer.key --signer
  python scripts/v8/test_token.py --key /tmp/v8_test_signer.key --verse test-9c-verse --account 0x…   → ?auth= 값
운영·인터널 서명 키가 아니다(인터널 IAP 에 쓰려면 그 배포의 서명자 설정을 이 주소로 바꿔야 한다 — 사람 승인).
"""
import argparse
import base64
import json
import os
import time

from eth_account import Account
from eth_account.messages import encode_defunct


def load_key(path):
    if not os.path.exists(path):
        acct = Account.create()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(acct.key.hex())
    with open(path) as f:
        return Account.from_key(f.read().strip())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", required=True)
    ap.add_argument("--signer", action="store_true")
    ap.add_argument("--verse", default="")
    ap.add_argument("--account", default="")
    ap.add_argument("--ttl", type=int, default=3600)
    a = ap.parse_args()
    acct = load_key(a.key)
    if a.signer:
        print(acct.address)
        return
    payload = {"verse": a.verse, "account": a.account, "sub": None, "follow": False, "exp": int(time.time()) + a.ttl}
    msg = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = acct.sign_message(encode_defunct(text=msg)).signature.hex()
    sig = sig if sig.startswith("0x") else "0x" + sig
    print(base64.b64encode(json.dumps({"msg": msg, "signature": sig}).encode()).decode())


if __name__ == "__main__":
    main()
