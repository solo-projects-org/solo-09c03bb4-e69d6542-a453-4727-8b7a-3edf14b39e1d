#!/usr/bin/env python3
"""端到端演示（仅用标准库，可直接对运行中的服务执行）。

用法： python3 demo/demo_requests.py [BASE_URL]
默认 BASE_URL=http://localhost:8000
"""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"


def call(method: str, path: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    print("-" * 68)
    print(f"> {method} {path}" + (f"  {json.dumps(payload, ensure_ascii=False)}" if payload else ""))
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode()
            print(f"< {resp.status} {body}")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        print(f"< {exc.code} {exc.read().decode()}")
        return None


def main() -> None:
    call("POST", "/rounds", {
        "round_no": "A-2026-001",
        "cells": [{"x": 0, "y": 0, "elevation_mm": 100},
                  {"x": 0, "y": 1, "elevation_mm": 200}],
    })
    call("POST", "/rounds", {
        "round_no": "B-2026-002",
        "cells": [{"x": 0, "y": 0, "elevation_mm": 110},
                  {"x": 1, "y": 0, "elevation_mm": 300}],
    })
    claim = call("POST", "/maps/claims",
                 {"x_min": 0, "x_max": 1, "y_min": 0, "y_max": 1})
    claim_id = claim["claim_id"] if claim else 1

    call("POST", "/rounds/withdraw", {"round_no": "B-2026-002"})
    call("GET", f"/maps/claims/{claim_id}/corrections")
    call("POST", "/rounds/withdraw", {"round_no": "B-2026-002"})  # 幂等
    call("POST", "/rounds", {  # 领图后入库，不参与该领取号订正
        "round_no": "C-2026-003",
        "cells": [{"x": 1, "y": 1, "elevation_mm": 999}],
    })
    call("GET", f"/maps/claims/{claim_id}/corrections")
    call("POST", "/rounds", {  # 重复测次号 -> 409
        "round_no": "A-2026-001",
        "cells": [{"x": 0, "y": 0, "elevation_mm": 101}],
    })


if __name__ == "__main__":
    main()
