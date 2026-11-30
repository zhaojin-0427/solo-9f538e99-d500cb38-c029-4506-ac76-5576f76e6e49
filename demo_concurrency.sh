#!/usr/bin/env bash
# 并发场景演示：对运行中的服务（默认 http://127.0.0.1:8000，可用 BASE 覆盖）
# 1) 同一话筒 6 路并发重报 -> 全部拿到同一个回执号
# 2) 两笔并发借频（不同频点）-> 只放一笔，拒笔给出缺频筒号
# 3) 领频与借频并发抢同一频点 -> 不会发出同一个频点
set -euo pipefail
BASE=${BASE:-http://127.0.0.1:8000}
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

post() { curl -s -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }

TWO_BORROW='{
  "protection_khz": 100,
  "mics": [
    {"mic": 1, "primary": 500,  "backups": [640, 960, 1250]},
    {"mic": 2, "primary": 750,  "backups": [960, 1250]},
    {"mic": 3, "primary": 1100, "backups": [520, 960, 1250]}
  ]
}'

echo "== 1) 同一话筒 6 路并发重报 =="
SID=$(post /shows '{
  "protection_khz": 100,
  "mics": [
    {"mic": 1, "primary": 500,  "backups": [560, 640, 820, 900, 1250]},
    {"mic": 2, "primary": 750,  "backups": [560, 640, 820, 900, 1250]},
    {"mic": 3, "primary": 1100, "backups": [560, 640, 820, 900, 1250]}
  ]
}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["show_id"])')
for i in $(seq 6); do post "/shows/$SID/claims" '{"mic": 1}' > "$TMP/c$i.json" & done
wait
python3 - "$TMP" <<'EOF'
import glob, json, sys
rs = [json.load(open(p)) for p in sorted(glob.glob(sys.argv[1] + "/c*.json"))]
ids = {r["receipt_id"] for r in rs}
print("receipt_ids:", sorted(ids), "reused flags:", sorted(r["reused"] for r in rs))
assert len(ids) == 1, "FAIL: multiple receipts"
print("OK: 全部并发重报共享同一回执")
EOF

echo "== 2) 两笔并发借频（960 / 1250，单独借都可行、一起借会借光） =="
SID=$(post /shows "$TWO_BORROW" | python3 -c 'import sys,json; print(json.load(sys.stdin)["show_id"])')
post "/shows/$SID/claims" '{"mic": 1}' > /dev/null
post "/shows/$SID/borrow" '{"frequency_khz": 960}'  > "$TMP/b1.json" &
post "/shows/$SID/borrow" '{"frequency_khz": 1250}' > "$TMP/b2.json" &
wait
python3 - "$TMP" <<'EOF'
import json, sys
b1 = json.load(open(sys.argv[1] + "/b1.json"))
b2 = json.load(open(sys.argv[1] + "/b2.json"))
for tag, b in (("borrow 960 ", b1), ("borrow 1250", b2)):
    print(tag, "-> approved:", b["approved"], "borrowed:", b["borrowed_khz"],
          "shortfall:", b["shortfall_mics"], "reason:", b["reason"])
assert [b1["approved"], b2["approved"]].count(True) == 1, "FAIL: must approve exactly one"
denied = b1 if not b1["approved"] else b2
assert denied["shortfall_mics"] == [2, 3]
print("OK: 只放一笔，拒笔列出缺频筒号 [2, 3]")
EOF

echo "== 3) 领频与借频并发抢 960 =="
SID=$(post /shows "$TWO_BORROW" | python3 -c 'import sys,json; print(json.load(sys.stdin)["show_id"])')
post "/shows/$SID/claims" '{"mic": 1}' > /dev/null
post "/shows/$SID/claims" '{"mic": 2}'              > "$TMP/claim.json" &
post "/shows/$SID/borrow" '{"frequency_khz": 960}' > "$TMP/borrow.json" &
wait
python3 - "$TMP" <<'EOF'
import json, sys
c = json.load(open(sys.argv[1] + "/claim.json"))
b = json.load(open(sys.argv[1] + "/borrow.json"))
print("claim mic2 ->", c["frequency_khz"], "| borrow ->", b["approved"], b["borrowed_khz"], b["reason"])
assert not (b["approved"] and b["borrowed_khz"] == c["frequency_khz"]), "FAIL: same point issued twice"
print("OK: 领频与借频没有撞点（借先办成领频选余点；领先签第二张借频被拒）")
EOF
