"""WO-OPS-20261017-006 验收脚本：核对各 Agent logging 初始化已接入覆盖态消费端。

只读：遍历清单文件并做 AST/文本核验，不导入 Agent 模块、不写任何日志目录。

用法：
    D:\\AKO\\ako_agent_env\\Scripts\\python.exe scripts\\verify_log_quota_consumers.py
退出码：0=全部通过；1=存在未接线/语法错误文件。
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "config" / "log_quota_consumer_manifest.json"
SHARED_MODULE = Path(r"D:\AKO\AKO_shared\ako_log_quota.py")
HELPER = "_ako_log_quota_level"


def check_target(path: Path, agent_id: str) -> tuple[bool, str]:
    if not path.exists():
        return False, "文件不存在"
    text = path.read_text(encoding="utf-8-sig")
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return False, f"语法错误: {exc}"
    has_def = any(isinstance(node, ast.FunctionDef) and node.name == HELPER
                  and node.col_offset == 0 for node in tree.body)
    if not has_def:
        return False, "缺顶层 _ako_log_quota_level 定义"
    calls = text.count(HELPER + "(") - 1
    if calls < 1:
        return False, "未调用 _ako_log_quota_level"
    if f'"{agent_id}"' not in text and f"'{agent_id}'" not in text:
        return False, f"未传入 agent_id={agent_id}"
    return True, f"calls={calls}"


def main() -> int:
    if not MANIFEST.exists():
        print(f"MANIFEST_MISSING: {MANIFEST}")
        return 1
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    root = Path(data["agents_root"])
    failures = []
    checked = 0
    for item in data["targets"]:
        path = root / item["path"]
        ok, detail = check_target(path, item["agent_id"])
        checked += 1
        if not ok:
            failures.append((item["path"], item["agent_id"], detail))
            print(f"FAIL {item['path']} [{item['agent_id']}] {detail}")
    print(f"CHECKED={checked} FAILURES={len(failures)}")
    if not SHARED_MODULE.exists():
        print(f"SHARED_MISSING: {SHARED_MODULE}")
        return 1
    sys.path.insert(0, str(SHARED_MODULE.parent))
    import ako_log_quota  # noqa: E402
    missing = Path(r"C:\__ako_wo006_no_such_state__.json")
    info = ako_log_quota.read_override("AKO_verify_agent", "DEBUG", state_file=missing)
    if info.degraded or info.applied_level != "DEBUG":
        print(f"FAIL fail-open: {info}")
        return 1
    print(f"SHARED_OK module={SHARED_MODULE} fail_open={info.applied_level} source={info.source}")
    print("EXCEPTIONS=" + json.dumps(data.get("exceptions", []), ensure_ascii=False))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
