"""监控主循环：按节奏轮询各区县支行，处理有货提醒、失败告警和退避。

一轮 = 按顺序查询配置中的全部支行，每个支行一次 GetOrgs 请求，下级网点的名称末尾带着余量。规则：
- 名称显示有货的网点，再用 GetOrgProducts 确认一次准确余量。两个数字只要有一个大于 0 就提醒（宁可误报不漏报）：
  余量接口大于 0 时用它的数字，否则沿用名称里的数字；两者不一致时另外告警一次。
- 每轮另外抽查 audit_per_round 个名称显示无货的网点：万一名称里的数字不准，抽查能发现并照常提醒。
  抽查命中的网点之后每轮都复查，直到余量接口也说无货。
- 余量接口连续多轮拿不到数字（例如 product_id 写错）时按"查询连续失败"告警，避免抽查悄悄失效。
- 配置了 banks 时只看列出的网点，其余网点既不提醒也不抽查；banks 里有条目一直找不到对应网点时告警（多半是名字写错）。
- 个别支行失败不影响其他支行；各自累计连续失败次数，达到阈值单独告警。
- 只有一轮内全部支行都失败才退避（间隔翻倍，上限 MAX_BACKOFF）。
"""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, List, Optional, Set, Tuple

import requests

from .alerter import SOUND_BAD, Alert, HealthTracker, StockTracker, combine_alerts, format_stock_alert
from .config import Config
from .parser import Bank, HttpError, Ok, Rejected, Unrecognized, parse_orgs, parse_quota

logger = logging.getLogger(__name__)

MAX_BACKOFF = 300
TICK = 1.0
LOOP = "监控循环"      # HealthTracker 里给"循环本身出错"用的伪支行名
QUOTA = "余量接口"     # 同上：给"余量接口拿不到数字"用
FILTER = "网点筛选"    # 同上：给"banks 里的条目找不到对应网点"用


@dataclass
class RoundOutcome:
    stock: Dict[str, Tuple[Bank, ...]] = field(default_factory=dict)
    failed: Set[str] = field(default_factory=set)
    all_failed: bool = False


class Monitor:
    def __init__(self, config: Config, session, notify: Callable[[Alert], None], alarm,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 rand: Callable[[float, float], float] = random.uniform):
        self._config = config
        self._session = session
        self._notify = notify
        self._alarm = alarm
        self._sleep = sleep
        self._clock = clock
        self._rand = rand
        self._stock = StockTracker()
        self._health = HealthTracker(config.failure_alert_threshold)
        self._backoff = config.interval_seconds
        self._pending: List[Alert] = []
        self._confirmed: Dict[str, int] = {}     # 网点代码 → 已被余量接口确认一致的名称余量
        self._audit_hits: Dict[str, int] = {}    # 抽查命中的网点（名称显示无货、余量接口说有货）→ 上次的余量
        self._audit_seen: Dict[str, int] = {}    # 网点代码 → 上次被抽查是第几轮
        self._round = 0
        self._quota_calls = 0                    # 本轮向余量接口发了几次请求、其中几次没拿到数字
        self._quota_misses = 0
        self._banks_seen: Set[str] = set()       # 本轮命中过的 banks 条目

    # ---- 一轮 ----

    def run_round(self, stop: Optional[threading.Event] = None) -> RoundOutcome:
        out = RoundOutcome()
        any_ok = False
        self._round += 1
        self._quota_calls = self._quota_misses = 0
        self._banks_seen = set()
        zero: List[Tuple[str, Bank]] = []       # 名称显示无货的网点，供抽查
        gap_lo, gap_hi = self._config.org_gap_seconds
        for i, (name, code) in enumerate(self._config.orgs):
            if stop is not None and stop.is_set():
                self._flush()
                return out          # 正在退出：不再发请求，也不再响铃
            if i > 0 and gap_hi > 0:
                self._sleep(self._rand(gap_lo, gap_hi))
            reason = self._query_org(name, code, out, zero)
            if reason is None:
                any_ok = True
            else:
                out.failed.add(name)
                self._emit(self._health.org_failed(name, reason))

        if self._config.banks and not out.failed:       # 有支行失败时没法判断，下一轮再说
            missing = [b for b in self._config.banks if b not in self._banks_seen]
            if missing:
                self._emit(self._health.org_failed(
                    FILTER, f"banks 里的「{'」「'.join(missing)}」不在所配支行的网点里"
                            "（名称要和 list 命令列出的一致，不含末尾的数字）"))
            else:
                self._emit(self._health.org_ok(FILTER))
        self._audit(out, zero, stop)
        if self._quota_calls:
            if self._quota_misses == self._quota_calls:
                self._emit(self._health.org_failed(QUOTA, "没有返回可用的余量数字（如果配置了 product_id，请检查是否写对）"))
            else:
                self._emit(self._health.org_ok(QUOTA))
        out.all_failed = not any_ok and bool(self._config.orgs)

        self._flush()
        new = self._stock.update(out.stock, out.failed)
        if new:
            logger.info("发现可预约网点！\n%s", "\n".join(f"{o} {b.name} 余量:{b.count}" for o, b in new))
            self._send(format_stock_alert(self._config.label, new))
            if stop is None or not stop.is_set():      # 正在退出时只发通知，不再响铃
                self._alarm.start()
        return out

    def _query_org(self, name: str, code: str, out: RoundOutcome, zero: List[Tuple[str, Bank]]) -> Optional[str]:
        """查询一个支行；成功返回 None，失败返回原因。"""
        try:
            status, text = self._session.query(code)
            result = parse_orgs(status, text)
        except requests.RequestException as e:
            logger.warning("「%s」请求失败：%s", name, e)
            return f"网络错误（{type(e).__name__}）"
        except Exception:
            logger.exception("「%s」查询时出现未预期的异常", name)
            return "程序异常，详见日志"

        if isinstance(result, Rejected):
            logger.warning("「%s」服务端返回：%s", name, result.message)
            return f"服务端返回：{result.message}"
        if isinstance(result, HttpError):
            logger.warning("「%s」HTTP %s", name, result.status)
            return f"HTTP {result.status}"
        if isinstance(result, Unrecognized):
            logger.warning("「%s」响应不是预期的格式：%s", name, result.snippet[:200])
            return "响应不是预期的格式（可能是拦截页或维护页）"

        assert isinstance(result, Ok)
        if not result.banks and not result.parse_errors:
            logger.warning("「%s」（%s）没有下级网点", name, code)
            return f"机构 {code} 没有下级网点（代码可能写错了，或该批次不在此地发行）"

        self._emit(self._health.org_ok(name))
        if result.parse_errors:
            logger.warning("「%s」%d 个下级机构的名称里没有余量数字：%s", name, result.parse_errors,
                           result.error_snippets)
            self._emit(self._health.parse_errors(name, result.error_snippets))
        else:
            self._emit(self._health.parse_ok(name))

        banks = result.banks
        if self._config.banks:
            banks = tuple(b for b in result.banks if self._wanted(b))
        available: List[Bank] = []
        for bank in banks:
            if not bank.enabled:
                continue
            if bank.count <= 0:
                self._confirmed.pop(bank.code, None)
                if bank.code in self._audit_hits:
                    quota = self._recheck_hit(bank)
                    if quota > 0:
                        available.append(replace(bank, count=quota))
                else:
                    zero.append((name, bank))
                continue
            self._audit_hits.pop(bank.code, None)
            available.append(replace(bank, count=self._confirm(name, bank)))
        out.stock[name] = tuple(available)
        logger.debug("「%s」网点：%s", name, result.banks)
        scope = f"只看其中 {len(banks)} 个，" if self._config.banks else ""
        logger.info("「%s」%d 个网点，%s%s", name, len(result.banks), scope,
                    f"{len(available)} 个有货" if available else "均无货")
        return None

    def _wanted(self, bank: Bank) -> bool:
        hits = self._config.match_bank(bank.code, bank.name)
        self._banks_seen.update(hits)
        return bool(hits)

    def _confirm(self, org: str, bank: Bank) -> int:
        """名称显示有货时，向余量接口确认，返回要提醒的数量（总是大于 0）。
        两个数字一致后，名称不变就不再重复确认；不一致时每轮都重新确认，因为不知道哪个准。"""
        if self._confirmed.get(bank.code) == bank.count:
            return bank.count
        quota = self._fetch_quota(bank)
        if quota is None:
            return bank.count
        if quota == bank.count:
            self._confirmed[bank.code] = bank.count
            return quota
        self._confirmed.pop(bank.code, None)
        logger.warning("「%s」%s 名称显示余量 %d，余量接口返回 %d", org, bank.name, bank.count, quota)
        self._emit(self._health.name_mismatch(org, bank, quota))
        return quota if quota > 0 else bank.count

    def _recheck_hit(self, bank: Bank) -> int:
        """复查之前抽查命中的网点。请求失败沿用上次的余量；余量接口明确说无货才把它放回普通抽查。"""
        quota = self._fetch_quota(bank)
        if quota is None:
            return self._audit_hits[bank.code]
        if quota <= 0:
            del self._audit_hits[bank.code]
            return 0
        self._audit_hits[bank.code] = quota
        return quota

    def _fetch_quota(self, bank: Bank) -> Optional[int]:
        quota = self._request_quota(bank)
        self._quota_calls += 1
        if quota is None:
            self._quota_misses += 1
        return quota

    def _request_quota(self, bank: Bank) -> Optional[int]:
        try:
            status, text = self._session.org_products(bank.code)
            quota = parse_quota(status, text, self._config.product_id)
        except requests.RequestException as e:
            logger.debug("%s 余量确认请求失败：%s", bank.name, e)
            return None
        except Exception:
            logger.exception("%s 余量确认时出现未预期的异常", bank.name)
            return None
        if quota is None:
            logger.debug("%s 余量接口没有返回可用的数字：%s", bank.name, text[:200])
        return quota

    def _audit(self, out: RoundOutcome, zero: List[Tuple[str, Bank]], stop: Optional[threading.Event]) -> None:
        """抽查名称显示无货的网点，每轮挑最久没查过的几个。余量接口说有货就照常提醒，并告警一次"名称里的数字不可信"。"""
        n = min(self._config.audit_per_round, len(zero))
        if n <= 0:
            return
        # 按网点代码记"上次抽查的轮次"，而不是按列表位置轮转：某个支行偶尔失败、列表变短时不会有网点被长期跳过
        picked = sorted(zero, key=lambda item: self._audit_seen.get(item[1].code, 0))[:n]
        for org, bank in picked:
            if stop is not None and stop.is_set():
                return
            self._audit_seen[bank.code] = self._round
            quota = self._fetch_quota(bank)
            if quota is None or quota <= 0:
                continue
            logger.warning("抽查发现「%s」%s 名称显示余量 %d，余量接口返回 %d", org, bank.name, bank.count, quota)
            self._audit_hits[bank.code] = quota
            out.stock[org] = out.stock.get(org, ()) + (replace(bank, count=quota),)
            self._emit(self._health.name_mismatch(org, bank, quota))

    def _emit(self, alert: Optional[Alert]) -> None:
        """本轮内的状态告警先攒着，一轮结束时合并成一条发出。"""
        if alert is not None:
            self._log_alert(alert)
            self._pending.append(alert)

    def _flush(self) -> None:
        if self._pending:
            alerts, self._pending = self._pending, []
            self._safe_notify(combine_alerts(alerts))

    def _send(self, alert: Optional[Alert]) -> None:
        if alert is not None:
            self._log_alert(alert)
            self._safe_notify(alert)

    def _safe_notify(self, alert: Alert) -> None:
        try:
            self._notify(alert)
        except Exception:
            logger.exception("发送通知时出现异常")

    @staticmethod
    def _log_alert(alert: Alert) -> None:
        # 通知发不出去时（例如没装 terminal-notifier），日志里至少还有记录
        level = logging.ERROR if alert.sound == SOUND_BAD else logging.INFO
        logger.log(level, "【%s】%s", alert.title, alert.message)

    # ---- 节奏 ----

    def next_delay(self, outcome: RoundOutcome) -> float:
        interval = self._config.interval_seconds
        if outcome.all_failed:
            self._backoff = min(self._backoff * 2, max(MAX_BACKOFF, interval))   # 退避间隔不能比正常间隔还短
            delay = self._backoff
        else:
            self._backoff = interval
            delay = interval
        if self._config.jitter_seconds > 0:
            delay += self._rand(0, self._config.jitter_seconds)
        return delay

    def run_forever(self, stop: threading.Event) -> None:
        cfg = self._config
        logger.info("开始监控「%s」：%s", cfg.label, "、".join(n for n, _ in cfg.orgs))
        logger.info("每轮结束后等待 %s 秒；有货时发送系统通知并响铃；按 Ctrl+C 退出", cfg.interval_seconds)
        while not stop.is_set():
            try:
                outcome = self.run_round(stop)
                if stop.is_set():
                    break
                delay = self.next_delay(outcome)
                if outcome.all_failed:
                    logger.info("本轮全部失败，%d 秒后重试", delay)
                self._wait(delay, stop)
                self._send(self._health.org_ok(LOOP))
            except Exception:
                # 兜底：任何意外都不能让监控进程悄悄退出；连续出现时按阈值告警
                logger.exception("监控循环出现未预期的异常")
                self._send(self._health.org_failed(LOOP, "程序异常，详见日志"))
                self._sleep(self._config.interval_seconds)

    def _wait(self, delay: float, stop: threading.Event) -> None:
        """短睡眠等待，每秒检查一次停止信号。"""
        end = self._clock() + delay
        while not stop.is_set():
            remaining = end - self._clock()
            if remaining <= 0:
                return
            self._sleep(min(TICK, remaining))
