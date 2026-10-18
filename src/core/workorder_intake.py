"""
AKO_cluster_guardian_agent — 工单收件通道（WO-OPS-20261018-016）

背景: 2026-10-18 台账 §十三⑥ 实测——cluster guardian 代码面只有 INS-001~007
      巡检规则与 output 两队列，**无工单收件/认领代码路径**；落在仓库根目录的
      `_dispatch_*.md` 只是留痕点，进程从不读取，故"认领戳落不下"不是流程
      陌生，而是无处可落。

本模块补的只是"收件"这一段最小通道:
  1. 扫描仓库根目录 `_dispatch_*.md`（不递归，避免把 output/snapshots 里的
     历史副本当成新工单）；
  2. 从文件名/正文提取工单号（`WO-{大写模块}-YYYYMMDD-NNN`，可带 `-SUP-01`
     之类大写后缀）；
  3. 以 sha256 做幂等：同一文件内容未变不重复上报；内容变化视为更新，重报一次；
  4. 首次见到的文件写入 `output/state/workorder_intake.json`。

边界: 只收件、不认领、不执行、不改工单原文。认领戳仍由执行端按链路协议落
      `_wo/CLAIMED/`；本模块不写 Law_Vault。

Author: AKO_studio
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

WO_PATTERN = re.compile(r"WO-[A-Z]+-\d{8}-\d{3}(?:-[A-Z0-9]+)*")
DISPATCH_GLOB = "_dispatch_*.md"
STATE_FILE = "workorder_intake.json"


def _sha256(path: Path) -> str:
    """文件内容 sha256（分块读取，避免大文件整读）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def extract_wo_no(path: Path, text: str = "") -> str:
    """从文件名优先、正文兜底提取工单号；无号返回空串。"""
    match = WO_PATTERN.search(path.name) or WO_PATTERN.search(text)
    return match.group(0) if match else ""


def _load_state(state_file: Path) -> Dict[str, Any]:
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {"version": 1, "files": {}}
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return {"version": 1, "files": {}}
    return data


def scan_workorder_inbox(repo_dir: Path, state_dir: Optional[Path] = None,
                         clock: Optional[Callable[[], datetime]] = None) -> List[Dict[str, Any]]:
    """扫描工单取件目录，返回本次新收（或内容更新）的工单记录。

    返回每条: {"path", "wo_no", "sha256", "first_seen", "changed": bool}
    """
    repo = Path(repo_dir)
    state = Path(state_dir) if state_dir else repo / "output" / "state"
    state_file = state / STATE_FILE
    state_data = _load_state(state_file)
    known: Dict[str, Any] = state_data["files"]
    now_iso = (clock() if clock else datetime.now()).isoformat()
    received: List[Dict[str, Any]] = []

    for path in sorted(repo.glob(DISPATCH_GLOB)):
        if not path.is_file():
            continue
        key = str(path.resolve())
        digest = _sha256(path)
        prev = known.get(key) or {}
        changed = bool(prev) and prev.get("sha256") != digest
        if prev and not changed:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        record = {
            "path": key,
            "wo_no": extract_wo_no(path, text),
            "sha256": digest,
            "first_seen": prev.get("first_seen") or now_iso,
            "last_seen": now_iso,
            "changed": changed,
        }
        known[key] = record
        received.append(record)

    if received:
        state.mkdir(parents=True, exist_ok=True)
        state_data["version"] = 1
        state_data["files"] = known
        state_file.write_text(json.dumps(state_data, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    return received
