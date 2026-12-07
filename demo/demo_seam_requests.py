#!/usr/bin/env python3
"""接边复核端到端演示（仅用标准库，可直接对运行中的服务执行）。

用法： python3 demo/demo_seam_requests.py [BASE_URL]
默认 BASE_URL=http://localhost:8000

建议对全新启动的服务/卷运行（测次号固定；重复运行时重复入库返回 409，
复核仍可基于已提交数据运行）。演示剧情：

  入库 A（早期全区 100mm 框架）/ B（较新右列，与 A 同格差 12、18mm）
  / C（框外新格，与 B 形成无对照边）
  -> 矩形 0..1 x 0..1，差限 10mm：两条疑似错台 + 两条无对照
  -> 同矩形改差限 20/0：命中比对缓存，只重新过滤
  -> 入库 D 在 (0,0) 写与 A 相同高程：高程没变，测次配对仍被复查
  -> 撤回 B：右列回退 A，错台消失，只剩 A/C 无对照边
  -> 重复测次号入库 409：失败写入不影响缓存，复核照旧
"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
RECT = {"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1}


def call(method: str, path: str, payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    print("-" * 72)
    print(f"> {method} {path}" + (f"  {json.dumps(payload, ensure_ascii=False)}" if payload else ""))
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode()
            print(f"< {resp.status} {body}")
            return resp.status, json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        print(f"< {exc.code} {body}")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, None


def review(limit_mm: int, path: str = "/reviews/seams"):
    payload = {**RECT, "limit_mm": limit_mm}
    status, body = call("POST", path, payload)
    if status == 200 and body:
        print(
            f"  => cache_hit={body['cache_hit']} 候选边={body['candidate_edge_count']} "
            f"有对照={body['compared_edge_count']} 疑似错台={body['suspect_count']} "
            f"无对照={body['uncompared_count']}"
        )
        for e in body["suspect_edges"]:
            print(
                f"     [疑似] {e['edge_id']} {e['orientation']} "
                f"({e['x1']},{e['y1']})-({e['x2']},{e['y2']}) "
                f"测次 {e['earlier_round_no']}/{e['newer_round_no']} "
                f"同格({e['compare_point']['x']},{e['compare_point']['y']}) "
                f"高程 {e['earlier_elevation_mm']} vs {e['newer_elevation_mm']} "
                f"差 {e['diff_mm']}mm"
            )
        for e in body["uncompared_edges"]:
            print(
                f"     [无对照] {e['edge_id']} {e['orientation']} "
                f"({e['x1']},{e['y1']})-({e['x2']},{e['y2']}) "
                f"测次 {e['round_no_1']} / {e['round_no_2']} "
                f"(较早 {e['earlier_round_no']}，较新 {e['newer_round_no']} 端 "
                f"({e['compare_point']['x']},{e['compare_point']['y']}) 缺较早测次读数)"
            )
    return status, body


def main() -> None:
    call("GET", "/health")

    # 1) 早期测次 A：矩形内外的 100mm 框架（含与框内格共边的 halo）
    call("POST", "/rounds", {
        "round_no": "SEAM-A-2026",
        "cells": [
            {"x": -1, "y": 0, "elevation_mm": 100},
            {"x": 0, "y": 0, "elevation_mm": 100},
            {"x": 1, "y": 0, "elevation_mm": 100},
            {"x": -1, "y": 1, "elevation_mm": 100},
            {"x": 0, "y": 1, "elevation_mm": 100},
            {"x": 1, "y": 1, "elevation_mm": 100},
            {"x": 0, "y": -1, "elevation_mm": 100},
            {"x": 0, "y": 2, "elevation_mm": 100},
        ],
    })

    # 2) 较新测次 B：补测右列，在 (1,0)/(1,1) 与 A 同格重叠且有系统性偏差
    call("POST", "/rounds", {
        "round_no": "SEAM-B-2026",
        "cells": [
            {"x": 1, "y": 0, "elevation_mm": 112},
            {"x": 1, "y": 1, "elevation_mm": 118},
        ],
    })

    # 3) 测次 C：框外新格 (2,0)/(1,-1)，与 B 的端点构成跨测次边但无重叠对照
    call("POST", "/rounds", {
        "round_no": "SEAM-C-2026",
        "cells": [
            {"x": 2, "y": 0, "elevation_mm": 300},
            {"x": 1, "y": -1, "elevation_mm": 200},
        ],
    })

    # 4) 首次复核，限 10mm：12/18 两笔同格差超限 -> 两条疑似错台
    review(10)

    # 5) 同矩形放宽到 20mm：命中缓存，只重新过滤（0 条疑似）
    review(20)

    # 6) 同矩形收紧到 0mm：仍命中缓存，两条疑似重新出现
    review(0)

    # 7) 兼容路径 /maps/seam-reviews + 差限别名 tolerance_mm（等价 limit_mm=10）
    status, body = call("POST", "/maps/seam-reviews", {**RECT, "tolerance_mm": 10})
    if status == 200 and body:
        print(
            f"  => 别名 tolerance_mm 解析成功：cache_hit={body['cache_hit']} "
            f"疑似错台={body['suspect_count']}"
        )

    # 8) 新测次 D 在框内格 (0,0) 写入与 A 完全相同的高程 100
    call("POST", "/rounds", {
        "round_no": "SEAM-D-2026",
        "cells": [{"x": 0, "y": 0, "elevation_mm": 100}],
    })
    # 9) 触及框内格 -> 缓存失效重算：H:0:0 改为 B/D 无对照；
    #    新增 A/D 同高程 diff=0 的邻边（测次仍被核对）；H:0:1 仍是 A/B 疑似
    review(0)

    # 10) 撤回偏差测次 B
    call("POST", "/rounds/withdraw", {"round_no": "SEAM-B-2026"})

    # 11) 撤回生效后按当前来源复查：右列回退 A，错台消失，剩 A/C 无对照边
    review(0)

    # 12) 失败写入：重复测次号 -> 409，事务回滚、不触及缓存
    call("POST", "/rounds", {
        "round_no": "SEAM-A-2026",
        "cells": [{"x": 0, "y": 0, "elevation_mm": 999}],
    })

    # 13) 再复核：失败写入后仍直接复用已有比对数据，结果与第 11 步一致
    review(0)

    print("-" * 72)
    print("演示完成：接口文档见 http://localhost:8000/docs")


if __name__ == "__main__":
    main()
