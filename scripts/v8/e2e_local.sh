#!/usr/bin/env bash
# V8 VX 결제 로컬 끝까지 시험: 주문(intent) → 가짜 결제(가짜 V8 판매) → 서명 알림(g2-sync 흉내) → 판매 재확인 → 지급 요청(대역)
# 실제 결제·실제 지급(grant_items tx)·인터널/운영 DB 접근 없음. 로컬 Postgres 의 이름에 'test' 가 든 DB 만 쓴다.
# 사용(리포 루트): bash scripts/v8/e2e_local.sh   (PY=apps/api/.venv/bin/python 기본)
set -uo pipefail
cd "$(dirname "$0")/../.."
PY=${PY:-apps/api/.venv/bin/python}
case "$PY" in /*) ;; *) PY="$PWD/$PY";; esac
DB=${E2E_DB:-iap_v8_e2e_test}
export API_PG_DSN="postgresql://${PGUSER:-$USER}@localhost:5432/$DB"
export PYTHONPATH=apps/api:apps/shared
WORK=$(mktemp -d)
export GRANT_LOG=$WORK/grants.jsonl
KEY=$WORK/signer.key
VERSE=test-9c-verse
PLANET=0x100000000000
API=http://127.0.0.1:${API_PORT:-8010}
FAKE=http://127.0.0.1:${FAKE_PORT:-8787}
export V8_WEBHOOK_SECRET=$(openssl rand -hex 24)   # 이 실행에서만 쓰는 일회용(출력 안 함)
PASS=0; FAIL=0
ok() { echo "  ✔ $1"; PASS=$((PASS+1)); }
ng() { echo "  ✘ $1"; FAIL=$((FAIL+1)); }
cleanup() { [ -n "${P1:-}" ] && kill $P1 2>/dev/null; [ -n "${P2:-}" ] && kill $P2 2>/dev/null; rm -rf "$WORK"; }
trap cleanup EXIT

psql -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname='$DB'" | grep -q 1 || psql -d postgres -Atc "CREATE DATABASE $DB" >/dev/null
(cd apps/shared && DATABASE_URI=$API_PG_DSN PYTHONPATH=. $PY -m alembic upgrade head > $WORK/alembic.log 2>&1) || { echo "alembic 실패"; tail -20 $WORK/alembic.log; exit 1; }
# 이 DB 는 e2e 전용(이름에 test) — 지난 실행의 V8 주문·이벤트를 지운다(가짜 V8 서버 상태는 실행마다 새로라 남은 보류·환불 실패가
#   재처리 대상으로 섞인다). 영수증은 둔다(매 실행 에이전트 주소가 새로라 한도에 안 걸린다)
psql -d $DB -qAtc "DELETE FROM v8_event; DELETE FROM v8_order;" >/dev/null
IDS=$($PY scripts/v8/seed_local.py) || exit 1
pid() { echo "$IDS" | $PY -c "import json,sys;print(json.load(sys.stdin)['$1'])"; }
P01=$(pid g_pkg_v8e2e01); P02=$(pid g_pkg_v8e2e02); PFREE=$(pid g_pkg_v8e2efree)

export API_V8_GAME_TOKEN_SIGNER=$($PY scripts/v8/test_token.py --key "$KEY" --signer)
export API_V8_VERSES="{\"$VERSE\": [\"$PLANET\"]}"
export API_V8_WEBHOOK_SECRET=$V8_WEBHOOK_SECRET
export API_V8_API_BASE=$FAKE
$PY scripts/v8/fake_v8_server.py --port ${FAKE_PORT:-8787} > $WORK/fake.log 2>&1 & P1=$!
$PY scripts/v8/local_api.py --port ${API_PORT:-8010} > $WORK/api.log 2>&1 & P2=$!
for i in $(seq 1 60); do curl -sf $API/ping >/dev/null 2>&1 && break; sleep 0.5; done
curl -sf $API/ping >/dev/null || { echo "API 기동 실패"; tail -20 $WORK/api.log; exit 1; }

ACCOUNT=$($PY -c "from eth_account import Account;print(Account.create().address)")
# 9c agent 는 이 실행에서 만든 시험 키 — intent 는 아바타가 agent 의 유도 주소여야 하고, 무료·마일리지는 요청자 증명을 늘 요구한다
AGENT_KEY=$WORK/agent.key
AGENT=$($PY scripts/v8/requester_token.py --key "$AGENT_KEY" --address); AVATAR=$($PY scripts/v8/requester_token.py --key "$AGENT_KEY" --avatar 0)
REQ_AUTH=$($PY scripts/v8/requester_token.py --key "$AGENT_KEY")
TOKEN=$($PY scripts/v8/test_token.py --key "$KEY" --verse $VERSE --account $ACCOUNT)
jget() { $PY -c "import json,sys;d=json.load(sys.stdin);print(eval('d'+sys.argv[1]))" "$1"; }
intent() { curl -s -X POST $API/api/v8/intent -H "content-type: application/json" -H "x-v8-auth: $TOKEN" -H "authorization: $REQ_AUTH" \
  -d "{\"productId\": $1, \"agentAddress\": \"$AGENT\", \"avatarAddress\": \"$AVATAR\", \"planetId\": \"$PLANET\"}"; }
order() { curl -s $API/api/v8/orders/$1 -H "x-v8-auth: $TOKEN"; }
sim() { $PY scripts/v8/webhook_simulator.py --endpoint $API/api/v8/webhook --verse $VERSE --account $ACCOUNT --base 0.5 "$@"; }
grants() { [ -f $GRANT_LOG ] && wc -l < $GRANT_LOG | tr -d ' ' || echo 0; }

echo "1) 정상 결제: 주문 → 결제 → 알림 → 지급 요청"
R=$(intent $P01); OID=$(echo "$R" | jget "['orderId']"); [ "$(echo "$R" | jget "['priceVx']")" = 299 ] && ok "주문 PENDING, 가격 299 VX" || ng "주문: $R"
OUT=$(sim --product g_pkg_v8e2e01 --price 299 --fake-v8 $FAKE --max-retry 2); echo "$OUT" | grep -Eq '"result": ?"delivered"' && ok "알림 → delivered" || ng "알림: $OUT"
S=$(order $OID); [ "$(echo "$S" | jget "['status']")" = DELIVERED ] && [ "$(echo "$S" | jget "['delivered']")" = True ] && ok "주문 상태 DELIVERED·영수증 $(echo "$S" | jget "['receipt']['status']")" || ng "상태: $S"
[ "$(grants)" = 1 ] && ok "지급 요청 1건(대역, tx 없음)" || ng "지급 요청 수 $(grants)"
EID=$(echo "$OUT" | grep -o 'eventId=[^ ]*' | head -1 | cut -d= -f2)

echo "2) 같은 이벤트 재전송(재시도 흉내) → 한 번만 지급"
OUT=$(sim --product g_pkg_v8e2e01 --no-purchase --event-id $EID --max-retry 0); echo "$OUT" | grep -Eq '"duplicate": ?true' && ok "duplicate" || ng "$OUT"
[ "$(grants)" = 1 ] && ok "지급 요청 여전히 1건" || ng "지급 요청 수 $(grants)"

echo "3) 서명 오류 → 401, 재시도 소진"
OUT=$(V8_WEBHOOK_SECRET=wrong sim --product g_pkg_v8e2e01 --no-purchase --max-retry 1); echo "$OUT" | grep -q "→ 401" && echo "$OUT" | grep -q EXHAUSTED && ok "401 → EXHAUSTED" || ng "$OUT"

echo "4) 주문 없는 결제 → V8 환불"
OUT=$(sim --product g_pkg_v8e2e01 --price 299 --fake-v8 $FAKE --max-retry 0); echo "$OUT" | grep -q no_order_refunded && ok "no_order_refunded" || ng "$OUT"
[ "$(curl -s $FAKE/__fake/state | jget "['refunds'].__len__()")" = 1 ] && ok "가짜 V8 환불 1건" || ng "환불 기록"

echo "5) 판매가 늦게 보이는 경우 → 503 재시도 → 결제 반영 뒤 지급"
R=$(intent $P02); OID2=$(echo "$R" | jget "['orderId']")
( sleep 1.2; curl -s -X POST $FAKE/__fake/purchase -H "content-type: application/json" \
   -d "{\"verseId\":\"$VERSE\",\"account\":\"$ACCOUNT\",\"productId\":\"g_pkg_v8e2e02\",\"unitPrice\":199}" >/dev/null ) & LATE=$!
OUT=$(sim --product g_pkg_v8e2e02 --no-purchase --max-retry 4); wait $LATE
echo "$OUT" | grep -q "→ 503" && echo "$OUT" | grep -Eq '"result": ?"delivered"' && ok "503 → 재시도 → delivered" || ng "$OUT"
[ "$(order $OID2 | jget "['status']")" = DELIVERED ] && ok "주문 DELIVERED" || ng "$(order $OID2)"

echo "6) 계정 한도 1 상품 재구매 → 주문 단계에서 거절(결제 전)"
R=$(intent $P02); echo "$R" | grep -q '"LIMIT"' && ok "LIMIT 400" || ng "$R"

echo "7) 무료 상품 → 주문에서 바로 지급(포탈 경유 없음). 요청자 증명 없거나 남의 agent 키면 거절"
R=$(curl -s -X POST $API/api/v8/intent -H "content-type: application/json" -H "x-v8-auth: $TOKEN" \
  -d "{\"productId\": $PFREE, \"agentAddress\": \"$AGENT\", \"avatarAddress\": \"$AVATAR\", \"planetId\": \"$PLANET\"}")
echo "$R" | grep -q '"REQUESTER_UNAUTHORIZED"' && ok "증명 없음 401" || ng "$R"
R=$(curl -s -X POST $API/api/v8/intent -H "content-type: application/json" -H "x-v8-auth: $TOKEN" \
  -H "authorization: $($PY scripts/v8/requester_token.py --key "$WORK/other_agent.key")" \
  -d "{\"productId\": $PFREE, \"agentAddress\": \"$AGENT\", \"avatarAddress\": \"$AVATAR\", \"planetId\": \"$PLANET\"}")
echo "$R" | grep -q '"REQUESTER_FORBIDDEN"' && ok "남의 agent 키 403" || ng "$R"
R=$(intent $PFREE); [ "$(echo "$R" | jget "['status']")" = DELIVERED ] && ok "무료 DELIVERED" || ng "$R"
[ "$(grants)" = 3 ] && ok "지급 요청 누계 3건" || ng "지급 요청 수 $(grants)"

echo "8) PREVIEW 결제(인터널 설정: PROD·PREVIEW 허용)"
R=$(intent $P01); OID3=$(echo "$R" | jget "['orderId']")
OUT=$(sim --product g_pkg_v8e2e01 --price 299 --stage PREVIEW --fake-v8 $FAKE --max-retry 1); echo "$OUT" | grep -Eq '"result": ?"delivered"' && ok "PREVIEW delivered" || ng "$OUT"

echo "9) 참조값(clientReference = 주문 id)·purchaseId 가 실린 알림 → 그 주문·그 판매로 지급"
R=$(intent $P01); OID4=$(echo "$R" | jget "['orderId']")
OUT=$(sim --product g_pkg_v8e2e01 --price 299 --fake-v8 $FAKE --client-reference $OID4 --max-retry 1)
echo "$OUT" | grep -Eq '"result": ?"delivered"' && echo "$OUT" | grep -q "$OID4" && ok "참조 주문 delivered" || ng "$OUT"
[ "$(order $OID4 | jget "['status']")" = DELIVERED ] && ok "참조 주문 DELIVERED" || ng "$(order $OID4)"

echo "10) 참조값이 다른 계정의 주문 → 지급·환불 없이 needs_review(보류 — 재처리 refund_held 가 환불)"
G0=$(grants); RF0=$(curl -s $FAKE/__fake/state | jget "['refunds'].__len__()")
R=$(intent $P01); OID5=$(echo "$R" | jget "['orderId']")   # 11 에서 쓸 이 계정의 대기 주문
OTHER=$($PY -c "from eth_account import Account;print(Account.create().address)")
TOKEN2=$($PY scripts/v8/test_token.py --key "$KEY" --verse $VERSE --account $OTHER)
AGENT2_KEY=$WORK/agent2.key
AGENT2=$($PY scripts/v8/requester_token.py --key "$AGENT2_KEY" --address); AVATAR2=$($PY scripts/v8/requester_token.py --key "$AGENT2_KEY" --avatar 0)
OIDX=$(curl -s -X POST $API/api/v8/intent -H "content-type: application/json" -H "x-v8-auth: $TOKEN2" \
  -H "authorization: $($PY scripts/v8/requester_token.py --key "$AGENT2_KEY")" \
  -d "{\"productId\": $P01, \"agentAddress\": \"$AGENT2\", \"avatarAddress\": \"$AVATAR2\", \"planetId\": \"$PLANET\"}" | jget "['orderId']")
OUT=$(sim --product g_pkg_v8e2e02 --price 199 --fake-v8 $FAKE --client-reference $OIDX --max-retry 0)
echo "$OUT" | grep -Eq '"result": ?"needs_review"' && echo "$OUT" | grep -q reference_mismatch && ok "needs_review(reference_mismatch)" || ng "$OUT"
[ "$(grants)" = "$G0" ] && [ "$(curl -s $FAKE/__fake/state | jget "['refunds'].__len__()")" = "$RF0" ] && ok "지급·환불 없음" || ng "지급 $(grants) / 환불 기록"
[ "$(curl -s $API/api/v8/orders/$OIDX -H "x-v8-auth: $TOKEN2" | jget "['status']")" = PENDING ] && ok "참조 주문(다른 계정)은 그대로 PENDING" || ng "참조 주문 상태"

echo "11) 예전 본문(키 없음) → 예전 (계정·상품·시간) 대조로 지급"
OUT=$(sim --product g_pkg_v8e2e01 --price 299 --fake-v8 $FAKE --legacy --max-retry 1); echo "$OUT" | grep -Eq '"result": ?"delivered"' && echo "$OUT" | grep -q "$OID5" && ok "예전 본문 delivered(대기 주문)" || ng "$OUT"

ADMIN_JWT=$($PY -c "import jwt,datetime as d;n=d.datetime.now(d.timezone.utc);print(jwt.encode({'iat':n-d.timedelta(seconds=30),'exp':n+d.timedelta(minutes=10),'aud':'iap'},'local-test',algorithm='HS256'))")
reprocess() { curl -s -X POST "$API/api/admin/v8/reprocess?$1" -H "Authorization: Bearer $ADMIN_JWT"; }
health() { curl -s "$API/api/admin/v8/health" -H "Authorization: Bearer $ADMIN_JWT"; }
has_action() { $PY -c "import json,sys;d=json.load(sys.stdin);sys.exit(0 if any(a.get('action')=='$1' and a.get('result','')=='$2' for a in d['actions']) else 1)"; }

echo "12) 결제 알림이 끝내 안 옴(g2-sync 재시도 소진) → 정기 재처리가 남은 주문에 지급"
G0=$(grants)
R=$(intent $P01); OID6=$(echo "$R" | jget "['orderId']")
psql -d $DB -qAtc "UPDATE v8_order SET created_at = now() - interval '20 minutes' WHERE uuid = '$OID6'" >/dev/null
SID6=$(curl -s -X POST $FAKE/__fake/purchase -H "content-type: application/json" \
  -d "{\"verseId\": \"$VERSE\", \"account\": \"$ACCOUNT\", \"productId\": \"g_pkg_v8e2e01\", \"unitPrice\": 299, \"ageSeconds\": 900}" | jget "['saleId']")
OUT=$(reprocess "dry_run=true"); echo "$OUT" | grep -q "\"deliver_orphan\"" && echo "$OUT" | grep -q "$OID6" && [ "$(grants)" = "$G0" ] && ok "드라이런: deliver_orphan(주문 $OID6), 지급 없음" || ng "드라이런: $OUT"
OUT12=$(reprocess "dry_run=false&scheduled=true"); echo "$OUT12" | has_action deliver_orphan delivered && ok "정기 재처리 deliver_orphan → delivered" || ng "재처리: $OUT12"
[ "$(order $OID6 | jget "['status']")" = DELIVERED ] && [ "$(grants)" = $((G0+1)) ] && ok "주문 DELIVERED·지급 요청 +1" || ng "$(order $OID6) / 지급 $(grants)"

echo "13) 그 판매의 알림이 늦게 옴 → 아무것도 안 하고 닫음(sale_already_handled)"
G0=$(grants)
OUT=$(sim --product g_pkg_v8e2e01 --no-purchase --purchase-id $SID6 --client-reference $OID6 --max-retry 0)
echo "$OUT" | grep -q sale_already_handled && [ "$(grants)" = "$G0" ] && ok "sale_already_handled·지급 없음" || ng "$OUT"

echo "14) 10 의 보류 결제(다른 계정 참조) → 같은 정기 재처리가 refund_held 로 환불, health 에서 빠짐"
echo "$OUT12" | has_action refund_held refunded && ok "12 의 정기 재처리에서 refund_held → refunded" || ng "재처리: $OUT12"
H=$(health); echo "$H" | $PY -c "import json,sys;d=json.load(sys.stdin);sys.exit(0 if not d['needsReviewEvents'] else 1)" && ok "health needsReviewEvents 비어 있음" || ng "health: $H"
echo "$H" | $PY -c "import json,sys;d=json.load(sys.stdin);r=d['reprocess'];sys.exit(0 if r['lastSuccessAt'] and not r['stale'] else 1)" && ok "health reprocess 마지막 성공 기록·지연 경보 없음" || ng "health reprocess: $H"

echo; echo "결과: 통과 $PASS / 실패 $FAIL"
[ $FAIL = 0 ] || { echo "--- api.log"; tail -30 $WORK/api.log; exit 1; }
