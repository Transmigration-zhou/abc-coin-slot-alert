"""读取 config.json。字段说明见 README.md。"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Tuple

REQUIRED = ("issue_id",)


class ConfigError(Exception):
    """配置缺失或不合法；消息直接展示给用户。"""


@dataclass(frozen=True)
class Config:
    issue_id: str                            # 发行批次，如 I209
    label: str                               # 通知标题里显示的名字
    orgs: Tuple[Tuple[str, str], ...]        # (显示名, orgCode)：要监控的区县支行，其下级就是末级网点
    lock_file: Path
    log_file: Optional[Path]
    batch_order: str = "1"
    product_id: Optional[str] = None
    interval_seconds: float = 10
    jitter_seconds: float = 0
    org_gap_seconds: Tuple[float, float] = (0, 0)
    failure_alert_threshold: int = 3
    audit_per_round: int = 1
    banks: Tuple[str, ...] = ()              # 只看这些网点（名称或代码）；空表示支行下的网点都看

    def match_bank(self, code: str, name: str) -> Tuple[str, ...]:
        """返回 banks 里命中这个网点的条目；没有配置 banks 时不应调用。"""
        return tuple(b for b in self.banks if b in (code, name))


def _parse_banks(value: Any) -> Tuple[str, ...]:
    """banks 是网点名称或代码的列表，例如 ["城北支行"] 或 ["190113"]。"""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError('banks 必须是网点名称或代码的列表，例如 ["城北支行"]')
    banks = []
    for item in value:
        text = str(item).strip() if isinstance(item, (str, int)) and not isinstance(item, bool) else ""
        if not text:
            raise ValueError(f"banks 中的 {item!r} 不合法（应为网点名称或代码）")
        if text not in banks:
            banks.append(text)
    return tuple(banks)


def _parse_orgs(value: Any) -> Tuple[Tuple[str, str], ...]:
    """orgs 可以写成 {"显示名": "代码"}，也可以只写代码列表 ["190101"]（显示名就用代码）。"""
    if value is None:
        return ()
    if isinstance(value, dict):
        pairs = [(str(name).strip(), str(code).strip()) for name, code in value.items()]
    elif isinstance(value, list):
        pairs = [(str(code).strip(), str(code).strip()) for code in value]
    else:
        raise ValueError('orgs 必须是 {"显示名": "代码"} 或代码列表')
    codes, names = set(), set()
    for name, code in pairs:
        if not name or not code.isdigit():
            raise ValueError(f"orgs 中的「{name}」代码不合法：{code!r}（应为纯数字的机构代码，用 list 命令查询）")
        if code in codes:
            raise ValueError(f"orgs 中机构代码 {code} 重复")
        if name in names:       # 库存和失败计数都按显示名记，重名会互相覆盖
            raise ValueError(f"orgs 中显示名「{name}」重复")
        codes.add(code)
        names.add(name)
    return tuple(pairs)


def load_config(path: Path) -> Config:
    path = Path(path)
    base = path.parent
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"找不到配置文件 {path}，请复制 config.example.json 为 config.json 并填写") from None
    except (OSError, ValueError) as e:
        raise ConfigError(f"无法读取配置文件 {path}：{e}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"配置文件 {path} 顶层必须是 JSON 对象")
    data = {k: v for k, v in raw.items() if not k.startswith("_")}

    missing = [k for k in REQUIRED if not str(data.get(k) or "").strip()]
    if missing:
        raise ConfigError(f"配置文件 {path} 缺少必填项：{', '.join(missing)}")

    # 锁文件和默认日志按配置文件名区分，同一目录下可以用不同配置同时监控多个批次
    log_file: Optional[Path] = base / "logs" / f"{path.stem}.log"
    if "log_file" in data:
        log_file = None if data["log_file"] is None else base / str(data["log_file"])

    try:
        raw_gap = data.get("org_gap_seconds", (0, 0))
        if not isinstance(raw_gap, (list, tuple)) or len(raw_gap) != 2:
            raise ValueError("org_gap_seconds 必须是 [最小, 最大]")
        gap = tuple(float(x) for x in raw_gap)
        if not 0 <= gap[0] <= gap[1]:
            raise ValueError("org_gap_seconds 必须是 [最小, 最大]")
        batch_order = str(data.get("batch_order") or "1").strip()
        if not batch_order.isdigit():
            raise ValueError("batch_order 必须是数字")
        issue_id = str(data["issue_id"]).strip()
        product_id = str(data.get("product_id") or "").strip() or None
        config = Config(
            issue_id=issue_id,
            label=str(data.get("label") or issue_id).strip(),
            orgs=_parse_orgs(data.get("orgs")),
            lock_file=base / f".{path.stem}.lock",
            log_file=log_file,
            batch_order=batch_order,
            product_id=product_id,
            interval_seconds=float(data.get("interval_seconds", 10)),
            jitter_seconds=float(data.get("jitter_seconds", 0)),
            org_gap_seconds=(gap[0], gap[1]),
            failure_alert_threshold=int(data.get("failure_alert_threshold", 3)),
            audit_per_round=int(data.get("audit_per_round", 1)),
            banks=_parse_banks(data.get("banks")),
        )
        if not all(math.isfinite(x) for x in (config.interval_seconds, config.jitter_seconds, gap[1])):
            raise ValueError("时间间隔必须是有限的数字")
        if config.interval_seconds <= 0:
            raise ValueError("interval_seconds 必须大于 0")
        if config.jitter_seconds < 0 or config.audit_per_round < 0:
            raise ValueError("jitter_seconds 和 audit_per_round 不能为负数")
        return config
    except (TypeError, ValueError, OverflowError) as e:
        raise ConfigError(f"配置文件 {path} 不合法：{e}") from None
