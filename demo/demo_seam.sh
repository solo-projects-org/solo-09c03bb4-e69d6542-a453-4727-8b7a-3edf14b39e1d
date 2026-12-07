#!/usr/bin/env bash
# 接边复核演示请求：入库三个测次 -> 矩形接边复核（差限过滤/缓存复用）
# -> 同高程新测次触发测次重核 -> 撤回偏差测次 -> 失败写入不影响复核。
# 用法： docker compose up -d 之后执行  bash demo/demo_seam.sh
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

# 0) 健康检查
req GET /health

# 1) 早期测次 A：矩形 (0..1,0..1) 内外的 100mm 框架（含共边 halo 格）
req POST /rounds '{"round_no":"SEAM-A-2026","cells":[
  {"x":-1,"y":0,"elevation_mm":100},{"x":0,"y":0,"elevation_mm":100},
  {"x":1,"y":0,"elevation_mm":100},{"x":-1,"y":1,"elevation_mm":100},
  {"x":0,"y":1,"elevation_mm":100},{"x":1,"y":1,"elevation_mm":100},
  {"x":0,"y":-1,"elevation_mm":100},{"x":0,"y":2,"elevation_mm":100}]}'

# 2) 较新测次 B：右列与 A 同格重叠，高程差 12 / 18 mm（疑似错台来源）
req POST /rounds '{"round_no":"SEAM-B-2026","cells":[
  {"x":1,"y":0,"elevation_mm":112},{"x":1,"y":1,"elevation_mm":118}]}'

# 3) 测次 C：框外新格，与 B 构成跨测次边但较早测次在对照格无读数（无对照）
req POST /rounds '{"round_no":"SEAM-C-2026","cells":[
  {"x":2,"y":0,"elevation_mm":300},{"x":1,"y":-1,"elevation_mm":200}]}'

# 4) 首次接边复核，差限 10mm：H:0:0(差12)、H:0:1(差18) 疑似错台；
#    H:1:0、V:1:-1 无对照单列
req POST /reviews/seams '{"x_min":0,"x_max":1,"y_min":0,"y_max":1,"limit_mm":10}'

# 5) 同一矩形改差限 20mm：cache_hit=true，直接用已有比对数据重新过滤（0 条疑似）
req POST /reviews/seams '{"x_min":0,"x_max":1,"y_min":0,"y_max":1,"limit_mm":20}'

# 6) 同一矩形收紧到 0mm：仍命中缓存，两条疑似重新出现
req POST /reviews/seams '{"x_min":0,"x_max":1,"y_min":0,"y_max":1,"limit_mm":0}'

# 7) 兼容路径 + 差限别名 tolerance_mm
req POST /maps/seam-reviews '{"x_min":0,"x_max":1,"y_min":0,"y_max":1,"tolerance_mm":10}'

# 8) 新测次 D 在框内格 (0,0) 写入与 A 相同高程 100（高程相同也要核对测次）
req POST /rounds '{"round_no":"SEAM-D-2026","cells":[{"x":0,"y":0,"elevation_mm":100}]}'

# 9) 再次复核：触及框内格 -> 缓存失效按当前来源复查
#    H:0:0 变为 B/D 无对照；H:-1:0/V:0:-1/V:0:0 为 A/D 同高程 diff=0；
#    H:0:1 仍是 A/B 疑似（差 18）
req POST /reviews/seams '{"x_min":0,"x_max":1,"y_min":0,"y_max":1,"limit_mm":0}'

# 10) 撤回偏差测次 B
req POST /rounds/withdraw '{"round_no":"SEAM-B-2026"}'

# 11) 撤回生效后复查：右列回退 A，错台消失；H:1:0、V:1:-1 为 A/C 无对照
req POST /reviews/seams '{"x_min":0,"x_max":1,"y_min":0,"y_max":1,"limit_mm":0}'

# 12) 失败写入演示：重复测次号 -> 409（整批回滚，不触及缓存）
req POST /rounds '{"round_no":"SEAM-A-2026","cells":[{"x":0,"y":0,"elevation_mm":999}]}' || true

# 13) 失败写入后再复核：cache_hit=true，结果与第 11 步一致（仍按原数据复核）
req POST /reviews/seams '{"x_min":0,"x_max":1,"y_min":0,"y_max":1,"limit_mm":0}'

# 14) GET 查询参数形式（可直接粘贴到浏览器）
req GET '/reviews/seams?x_min=0&x_max=1&y_min=0&y_max=1&limit_mm=10'
