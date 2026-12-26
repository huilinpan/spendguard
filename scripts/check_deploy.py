"""部署后自检：检查站点、样例、工作区与 OpenAPI，不调用识别模型。

    python scripts/check_deploy.py https://xxx.onrender.com

只依赖标准库 urllib，不需要装任何东西。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass


def get(base: str, path: str, timeout: float = 65.0) -> tuple[int, bytes]:
    req = urllib.request.Request(base + path, headers={"User-Agent": "spendguard-check/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.status, resp.read()


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    base = argv[0].rstrip("/")
    results: list[tuple[str, bool, str]] = []

    try:
        code, body = get(base, "/openapi.json")
        schema = json.loads(body)
        paths = schema["paths"]
        ok = code == 200 and all(
            method in paths.get(path, {}) for path, method in [
                ("/api/ledger", "get"), ("/api/ledger", "post"),
                ("/api/ingest/jobs", "get"), ("/api/ingest/jobs", "post"),
                ("/api/ingest/bundle", "post"), ("/api/ingest/extract", "post"),
                ("/api/workspace", "get"), ("/api/reports/{report_id}", "get"),
            ]
        )
        results.append(("GET /openapi.json", ok, f"v{schema['info']['version']} paths={len(paths)}"))
    except Exception as exc:
        results.append(("GET /openapi.json", False, f"失败：{exc}"))

    try:
        code, body = get(base, "/api/workspace")
        info = json.loads(body)
        ok = code == 200 and isinstance(info["accounts"], bool) and info["reports"] == []
        results.append(("GET /api/workspace", ok, f"accounts={info['accounts']} signup={info['signup']}"))
    except Exception as exc:
        results.append(("GET /api/workspace", False, f"失败：{exc}"))

    try:
        code, body = get(base, "/api/health")
        ok = code == 200 and json.loads(body).get("ok") is True
        results.append(("GET /api/health", ok, f"{code} {body[:40]!r}"))
    except Exception as exc:  # noqa: BLE001
        results.append(("GET /api/health", False, f"失败：{exc}"))

    try:
        code, body = get(base, "/api/stats")
        data = json.loads(body)
        ok = code == 200 and data.get("total") == 150 and data.get("by_group") == {"normal": 45, "anomaly": 105}
        results.append(("GET /api/stats", ok, json.dumps(data, ensure_ascii=False)))
    except Exception as exc:  # noqa: BLE001
        results.append(("GET /api/stats", False, f"失败：{exc}"))

    try:
        code, body = get(base, "/api/cases/W3-H008")
        data = json.loads(body)
        ok = (
            code == 200
            and sorted(data.get("actual", [])) == sorted(data.get("expected", []))
            and data.get("can_pay") is False
            and bool(data.get("audit"))
        )
        results.append(
            ("GET /api/cases/W3-H008", ok, f"{data.get('disposition')} findings={len(data.get('findings', []))} audit={len(data.get('audit', []))}")
        )
    except Exception as exc:  # noqa: BLE001
        results.append(("GET /api/cases/W3-H008", False, f"失败：{exc}"))

    try:
        code, body = get(base, "/")
        ok = code == 200 and b"SpendGuard" in body and b'class="exhibit overview"' in body
        results.append(("GET /", ok, f"{code} {len(body)} bytes"))
    except Exception as exc:  # noqa: BLE001
        results.append(("GET /", False, f"失败：{exc}"))

    try:
        code, body = get(base, "/api/preview/ready")
        ok = code == 200 and json.loads(body).get("site") == "SpendGuard-P014"
        results.append(("GET /api/preview/ready", ok, f"{code}"))
    except Exception as exc:  # noqa: BLE001
        results.append(("GET /api/preview/ready", False, f"失败：{exc}"))

    print(f"自检目标：{base}\n")
    print("| 检查项 | 结果 | 说明 |")
    print("|---|---|---|")
    for name, ok, detail in results:
        print(f"| `{name}` | {'✅' if ok else '❌'} | {detail} |")

    failed = [n for n, ok, _ in results if not ok]
    print()
    if failed:
        print(f"未通过：{failed}")
        print("提示：免费实例冷启动需要 30–60 秒，失败时先重跑一次再判断。")
        return 1
    print("站点、样例、访客工作区及接口描述检查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
