#!/usr/bin/env bash
# 演示请求：领图、撤回、查订正（仅依赖 curl）。
# 用法： docker compose up -d 之后执行  bash demo/demo.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"

req() {
  local method="$1" path="$2" body="${3:-}"
  echo "------------------------------------------------------------"
  echo "> ${method} ${path} ${body}"
  if [[ -n "${body}" ]]; then
    curl -sS -X "${method}" "${BASE}${path}" \
      -H 'Content-Type: application/json' -d "${body}"
  else
    curl -sS -X "${method}" "${BASE}${path}"
  fi
  echo
}

# 1) 入库测次 A（seq=1）
req POST /rounds '{"round_no":"A-2026-001","cells":[{"x":0,"y":0,"elevation_mm":100},{"x":0,"y":1,"elevation_mm":200}]}'

# 2) 入库测次 B（seq=2），覆盖 (0,0) 并新增 (1,0)
req POST /rounds '{"round_no":"B-2026-002","cells":[{"x":0,"y":0,"elevation_mm":110},{"x":1,"y":0,"elevation_mm":300}]}'

# 3) 矩形领图（2x2），每格取最新未撤回读数，无读数标缺测，返回领取号
req POST /maps/claims '{"x_min":0,"x_max":1,"y_min":0,"y_max":1}'

# 4) 撤回测次 B（因偏差撤回）
req POST /rounds/withdraw '{"round_no":"B-2026-002"}'

# 5) 凭领取号 1 查订正（默认首个领取号为 1）
req GET /maps/claims/1/corrections

# 6) 重复撤回：只生效一次
req POST /rounds/withdraw '{"round_no":"B-2026-002"}'

# 7) 领图之后才入库的测次 C，不参与该领取号的订正
req POST /rounds '{"round_no":"C-2026-003","cells":[{"x":1,"y":1,"elevation_mm":999}]}'
req GET /maps/claims/1/corrections

# 8) 失败演示：重复测次号 -> 409
req POST /rounds '{"round_no":"A-2026-001","cells":[{"x":0,"y":0,"elevation_mm":101}]}' || true
