#!/usr/bin/env bash
# 端到端示例：建场 -> 首领 -> 重报(幂等) -> 拒借 -> 第二领；另含放行借频场。
set -euo pipefail
BASE=${BASE:-http://127.0.0.1:8000}

echo "== 紧凑场（预期借频被拒） =="
SID=$(curl -s -X POST "$BASE/shows" -H 'Content-Type: application/json' -d '{
  "protection_khz": 100,
  "mics": [
    {"mic": 1, "primary": 500, "backups": [520, 820]},
    {"mic": 2, "primary": 800, "backups": [520, 820]}
  ]
}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["show_id"])')

curl -s -X POST "$BASE/shows/$SID/claims" -H 'Content-Type: application/json' -d '{"mic": 1}'; echo
curl -s -X POST "$BASE/shows/$SID/claims" -H 'Content-Type: application/json' -d '{"mic": 1}'; echo
curl -s -X POST "$BASE/shows/$SID/borrow" -H 'Content-Type: application/json' -d '{"frequency_khz": 820}'; echo
curl -s -X POST "$BASE/shows/$SID/claims" -H 'Content-Type: application/json' -d '{"mic": 2}'; echo

echo "== 宽松场（预期借频放行） =="
SID2=$(curl -s -X POST "$BASE/shows" -H 'Content-Type: application/json' -d '{
  "protection_khz": 100,
  "mics": [
    {"mic": 1, "primary": 500,  "backups": [560, 640, 820, 900, 1250]},
    {"mic": 2, "primary": 750,  "backups": [560, 640, 820, 900, 1250]},
    {"mic": 3, "primary": 1100, "backups": [560, 640, 820, 900, 1250]}
  ]
}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["show_id"])')

curl -s -X POST "$BASE/shows/$SID2/claims" -H 'Content-Type: application/json' -d '{"mic": 1}'; echo
curl -s -X POST "$BASE/shows/$SID2/borrow" -H 'Content-Type: application/json' -d '{}'; echo
curl -s "$BASE/shows/$SID2" | python3 -m json.tool
