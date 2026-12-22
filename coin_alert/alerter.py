"""决定"什么时候该提醒用户"。纯逻辑，不直接发通知，由 monitor 把返回的 Alert 交给 notifier。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from .parser import Bank

MAX_MESSAGE_LEN = 1000
SOUND_GOOD = "default"
SOUND_BAD = "Basso"


@dataclass(frozen=True)
class Alert:
    title: str
    message: str
    sound: str


class StockTracker:
    """有货去重：只有出现新网点或数量增加时才需要提醒。"""

    def __init__(self) -> None:
        self._last: Dict[str, Dict[str, int]] = {}

    def update(self, stock: Dict[str, Tuple[Bank, ...]], failed: Set[str]) -> List[Tuple[str, Bank]]:
        """stock：本轮查询成功的支行 → 有货网点；failed 中的支行沿用上次库存，不视为"网点消失"。"""
        new: List[Tuple[str, Bank]] = []
        for org, banks in stock.items():
            if org in failed:
                continue
            before = self._last.get(org, {})
            for bank in banks:
                if bank.count > before.get(bank.code, 0):
                    new.append((org, bank))
            self._last[org] = {bk.code: bk.count for bk in banks if bk.count > 0}
        return sorted(new, key=lambda item: (item[0], item[1].name))


def format_stock_alert(label: str, items: List[Tuple[str, Bank]]) -> Alert:
    lines = [f"{org} {bk.name} 余量:{bk.count}" for org, bk in items]
    message = "\n".join(lines)
    if len(message) > MAX_MESSAGE_LEN:
        suffix = f"…等 {len(items)} 个网点"
        kept: List[str] = []
        for line in lines:
            if len("\n".join(kept + [line])) + 1 + len(suffix) > MAX_MESSAGE_LEN:
                break
            kept.append(line)
        message = "\n".join(kept + [suffix])
    return Alert(title=f"农行「{label}」可预约提醒", message=message, sound=SOUND_GOOD)


class HealthTracker:
    """监控健康状态。每类问题在恢复前只告警一次；恢复时发一次"已恢复"。"""

    def __init__(self, threshold: int):
        self._threshold = max(1, threshold)
        self._fail_counts: Dict[str, int] = {}
        self._org_alerted: Set[str] = set()
        self._parse_alerted: Set[str] = set()
        self._mismatch_alerted = False

    def org_failed(self, org: str, reason: str) -> Optional[Alert]:
        n = self._fail_counts.get(org, 0) + 1
        self._fail_counts[org] = n
        if n != self._threshold:
            return None
        self._org_alerted.add(org)
        return Alert(
            title="农行纪念币监控：查询连续失败",
            message=f"「{org}」已连续 {n} 轮查询失败：{reason}",
            sound=SOUND_BAD,
        )

    def org_ok(self, org: str) -> Optional[Alert]:
        self._fail_counts.pop(org, None)
        if org not in self._org_alerted:
            return None
        self._org_alerted.discard(org)
        return Alert(title="农行纪念币监控已恢复", message=f"「{org}」查询已恢复正常", sound=SOUND_GOOD)

    def parse_errors(self, org: str, snippets: Tuple[str, ...]) -> Optional[Alert]:
        if org in self._parse_alerted:
            return None
        self._parse_alerted.add(org)
        sample = "\n".join(snippets[:3])
        return Alert(
            title="农行纪念币监控：解析异常",
            message=(f"「{org}」有 {len(snippets)} 个下级机构的名称里没有余量数字，可能漏报"
                     f"（如果配置的不是区县支行代码，请用 list 命令继续下钻）：\n{sample}"),
            sound=SOUND_BAD,
        )

    def parse_ok(self, org: str) -> Optional[Alert]:
        if org not in self._parse_alerted:
            return None
        self._parse_alerted.discard(org)
        return Alert(title="农行纪念币监控已恢复", message=f"「{org}」网点数据解析已恢复正常", sound=SOUND_GOOD)

    def name_mismatch(self, org: str, bank: Bank, quota: int) -> Optional[Alert]:
        """网点名称里的余量和余量接口返回的不一样：不知道哪个准，只要有一个大于 0 就已按有货处理。只提醒一次。"""
        if self._mismatch_alerted:
            return None
        self._mismatch_alerted = True
        return Alert(
            title="农行纪念币监控：名称余量与接口不一致",
            message=(f"「{org}」{bank.name} 名称显示余量 {bank.count}，余量接口返回 {quota}。"
                     "两个数字只要有一个大于 0 就会按有货提醒；建议把 audit_per_round 调大，让每轮多抽查一些网点"),
            sound=SOUND_BAD,
        )


def combine_alerts(alerts: List[Alert]) -> Alert:
    """同一轮产生的多条状态告警合成一条通知，避免一次断网弹出一串通知。"""
    if len(alerts) == 1:
        return alerts[0]
    body = "\n".join(f"【{a.title}】{a.message}" for a in alerts)
    sound = SOUND_BAD if any(a.sound == SOUND_BAD for a in alerts) else SOUND_GOOD
    return Alert(title=f"农行纪念币监控：{len(alerts)} 条状态变化", message=body[:MAX_MESSAGE_LEN], sound=sound)
