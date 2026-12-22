import threading
from pathlib import Path

import requests

from coin_alert.config import Config
from coin_alert.monitor import MAX_BACKOFF, QUOTA, Monitor, RoundOutcome
from tests.helpers import AUTH_FAILED, orgs, products

ORGS = (("拱墅", "190101"), ("西湖", "190001"), ("滨江", "190451"))
ALL_ZERO = orgs(("L1", "网点一 0"), ("L2", "网点二 0"))


def make_cfg(n_orgs=3, **kw):
    kw.setdefault("audit_per_round", 0)
    return Config(issue_id="I209", label="贺岁钞", orgs=ORGS[:n_orgs], lock_file=Path("/nonexistent"),
                  log_file=None, **kw)


class FakeSession:
    def __init__(self, script=None, quotas=None):
        self.script = script or {}      # 支行代码 → 回复列表（元组或异常），用完后返回 ALL_ZERO
        self.quotas = quotas or {}      # 网点代码 → 回复列表，用完后返回"余量 0"
        self.queried = []
        self.confirmed = []

    @staticmethod
    def _next(replies, default):
        r = replies.pop(0) if replies else default
        if isinstance(r, Exception):
            raise r
        return r

    def query(self, code):
        self.queried.append(code)
        return self._next(self.script.get(code, []), ALL_ZERO)

    def org_products(self, code):
        self.confirmed.append(code)
        return self._next(self.quotas.get(code, []), products(("201950", 0)))


class FakeAlarm:
    def __init__(self):
        self.starts = 0

    def start(self):
        self.starts += 1


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []
        self.on_sleep = None

    def sleep(self, d):
        self.sleeps.append(d)
        self.now += d
        if self.on_sleep:
            self.on_sleep(self)

    def clock(self):
        return self.now


def build(cfg=None, script=None, quotas=None):
    session = FakeSession(script, quotas)
    alerts, alarm, t = [], FakeAlarm(), FakeTime()
    m = Monitor(cfg or make_cfg(), session, notify=alerts.append, alarm=alarm, sleep=t.sleep, clock=t.clock,
                rand=lambda lo, hi: hi)
    return m, session, alerts, alarm, t


# ---- 有货提醒 ----

def test_no_stock_no_alert():
    m, s, alerts, alarm, _ = build()
    out = m.run_round()
    assert s.queried == ["190101", "190001", "190451"] and s.confirmed == []
    assert alerts == [] and alarm.starts == 0 and not out.all_failed
    assert out.stock == {"拱墅": (), "西湖": (), "滨江": ()}


def test_stock_is_confirmed_then_alerted():
    m, s, alerts, alarm, _ = build(script={"190101": [orgs(("L1", "城北支行 5"), ("L2", "半山支行 0"))]},
                                   quotas={"L1": [products(("201950", 5))]})
    m.run_round()
    assert s.confirmed == ["L1"]
    assert len(alerts) == 1 and alerts[0].title == "农行「贺岁钞」可预约提醒"
    assert alerts[0].message == "拱墅 城北支行 余量:5" and alarm.starts == 1


def test_positive_quota_wins_over_name_and_mismatch_is_reported_once():
    reply = orgs(("L1", "城北支行 5"))
    m, s, alerts, alarm, _ = build(make_cfg(1), script={"190101": [reply, reply, reply]},
                                   quotas={"L1": [products(("201950", 2)), products(("201950", 2)),
                                                  products(("201950", 8))]})
    m.run_round()
    assert [a.title for a in alerts] == ["农行纪念币监控：名称余量与接口不一致", "农行「贺岁钞」可预约提醒"]
    assert "名称显示余量 5，余量接口返回 2" in alerts[0].message and alerts[1].message == "拱墅 城北支行 余量:2"
    m.run_round()
    assert len(alerts) == 2 and alarm.starts == 1
    m.run_round()                       # 两个数字不一致时每轮都重新确认，所以余量接口的增加能被发现
    assert s.confirmed == ["L1", "L1", "L1"] and alerts[-1].message == "拱墅 城北支行 余量:8" and alarm.starts == 2


def test_name_says_stock_but_quota_zero_still_alerts():
    reply = orgs(("L1", "城北支行 5"))
    m, s, alerts, alarm, _ = build(make_cfg(1), script={"190101": [reply, reply]},
                                   quotas={"L1": [products(("201950", 0)), products(("201950", 0))]})
    m.run_round()                       # 不知道哪个数字准：宁可误报，按名称里的数字提醒
    assert [a.title for a in alerts] == ["农行纪念币监控：名称余量与接口不一致", "农行「贺岁钞」可预约提醒"]
    assert alerts[1].message == "拱墅 城北支行 余量:5" and alarm.starts == 1
    m.run_round()
    assert len(alerts) == 2 and alarm.starts == 1 and s.confirmed == ["L1", "L1"]


def test_confirm_failure_falls_back_to_name_count():
    reply = orgs(("L1", "城北支行 5"))
    for bad in (requests.ConnectionError("x"), (500, ""), AUTH_FAILED, (200, "<html>")):
        m, s, alerts, alarm, _ = build(make_cfg(1), script={"190101": [reply]}, quotas={"L1": [bad]})
        m.run_round()
        assert [a.message for a in alerts] == ["拱墅 城北支行 余量:5"] and alarm.starts == 1


def test_unchanged_name_count_is_not_reconfirmed_or_realerted():
    reply = orgs(("L1", "城北支行 5"))
    m, s, alerts, alarm, _ = build(make_cfg(1), script={"190101": [reply, reply, reply]},
                                   quotas={"L1": [products(("201950", 5))]})
    for _ in range(3):
        m.run_round()
    assert s.confirmed == ["L1"] and len(alerts) == 1 and alarm.starts == 1


def test_increase_realerts_and_sold_out_then_back_realerts():
    seq = [orgs(("L1", "城北支行 5")), orgs(("L1", "城北支行 8")), orgs(("L1", "城北支行 0")),
           orgs(("L1", "城北支行 8"))]
    m, s, alerts, alarm, _ = build(make_cfg(1), script={"190101": seq},
                                   quotas={"L1": [products(("201950", 5)), products(("201950", 8)),
                                                  products(("201950", 8))]})
    for _ in range(4):
        m.run_round()
    assert [a.message for a in alerts] == ["拱墅 城北支行 余量:5", "拱墅 城北支行 余量:8", "拱墅 城北支行 余量:8"]
    assert s.confirmed == ["L1", "L1", "L1"]     # 卖完后缓存清掉，回货时重新确认


def test_disabled_leaf_is_ignored():
    m, s, alerts, _, _ = build(make_cfg(1), script={"190101": [orgs(("L1", "城北支行 5", "0"))]})
    out = m.run_round()
    assert s.confirmed == [] and alerts == [] and out.stock == {"拱墅": ()}


def test_product_id_filters_quota():
    reply = orgs(("L1", "城北支行 5"))
    m, s, alerts, _, _ = build(make_cfg(1, product_id="201950"), script={"190101": [reply]},
                               quotas={"L1": [products(("201950", 3), ("201951", 9))]})
    m.run_round()
    assert alerts[-1].message == "拱墅 城北支行 余量:3"


# ---- 抽查 ----

def test_audit_rotates_over_zero_leaves():
    m, s, alerts, _, _ = build(make_cfg(2, audit_per_round=1))
    for _ in range(5):
        m.run_round()
    assert s.confirmed == ["L1", "L2", "L1", "L2", "L1"] and alerts == []    # 每轮挑最久没查过的网点


def test_audit_more_than_available_checks_each_once():
    m, s, _, _, _ = build(make_cfg(1, audit_per_round=99))
    m.run_round()
    assert s.confirmed == ["L1", "L2"]


def test_audit_finds_hidden_stock():
    m, s, alerts, alarm, _ = build(make_cfg(1, audit_per_round=2), quotas={"L2": [products(("201950", 6))]})
    out = m.run_round()
    assert [b.count for b in out.stock["拱墅"]] == [6]
    titles = [a.title for a in alerts]
    assert titles == ["农行纪念币监控：名称余量与接口不一致", "农行「贺岁钞」可预约提醒"]
    assert alerts[1].message == "拱墅 网点二 余量:6" and alarm.starts == 1


def test_audit_hit_is_rechecked_every_round_and_not_realerted():
    hit = products(("201950", 6))
    m, s, alerts, alarm, _ = build(make_cfg(1, audit_per_round=1),
                                   quotas={"L2": [hit, hit, requests.Timeout("x"), hit, products(("201950", 0)), hit]})
    for _ in range(5):                  # 第 2 轮抽到 L2；之后每轮固定复查 L2，另外照常轮转抽查
        m.run_round()
    assert alarm.starts == 1 and [a.title for a in alerts].count("农行「贺岁钞」可预约提醒") == 1
    assert s.confirmed == ["L1", "L2", "L2", "L1", "L2", "L1", "L2", "L1"]   # 复查超时那轮沿用上次的余量
    m.run_round()                       # 上一轮复查明确返回 0：不再固定复查，回到普通抽查
    m.run_round()
    assert alarm.starts == 2            # 轮到它时又有货：是新的一次回货，再提醒


def test_audit_reaches_every_leaf_even_when_an_org_keeps_flapping():
    b_leaves = orgs(("L3", "网点三 0"), ("L4", "网点四 0"))
    m, s, _, _, _ = build(make_cfg(2, audit_per_round=1),
                          script={"190001": [b_leaves, (503, "")] * 6})
    for _ in range(12):
        m.run_round()
    assert {"L1", "L2", "L3", "L4"} <= set(s.confirmed)


def test_single_audit_error_is_silent_but_persistent_failure_alerts():
    m, s, alerts, _, _ = build(make_cfg(1, audit_per_round=2),
                               quotas={"L1": [requests.Timeout("x")], "L2": [(500, "")]})
    out = m.run_round()
    assert alerts == [] and out.stock == {"拱墅": ()} and not out.all_failed
    # product_id 写错：余量接口每次都"没有这个产品"，连续 3 轮后告警，恢复后再通知
    wrong = products(("999999", 6))
    m, s, alerts, _, _ = build(make_cfg(1, audit_per_round=1, product_id="201950"),
                               quotas={"L1": [wrong, wrong], "L2": [wrong]})
    for _ in range(3):
        m.run_round()
    assert len(alerts) == 1 and QUOTA in alerts[0].message and "product_id" in alerts[0].message
    m.run_round()
    assert alerts[-1].title == "农行纪念币监控已恢复"


def test_audit_skips_failed_orgs_and_stops_on_exit():
    stop = threading.Event()
    m, s, _, _, _ = build(make_cfg(1, audit_per_round=2), script={"190101": [(503, "")]})
    m.run_round()
    assert s.confirmed == []
    m, s, _, _, _ = build(make_cfg(1, audit_per_round=2))
    s.query = lambda code: (stop.set(), ALL_ZERO)[1]
    m.run_round(stop)
    assert s.confirmed == []


# ---- 失败与告警 ----

def test_one_org_failure_does_not_stop_round():
    m, s, alerts, _, _ = build(script={"190101": [requests.ConnectionError("x")]})
    out = m.run_round()
    assert s.queried == ["190101", "190001", "190451"]
    assert out.failed == {"拱墅"} and not out.all_failed and alerts == []


def test_failure_kinds_have_reasons():
    cases = [((503, ""), "HTTP 503"), (AUTH_FAILED, "认证失败"), ((200, "<html>"), "不是预期的格式"),
             (requests.Timeout("x"), "网络错误（Timeout）"), (orgs(), "没有下级网点")]
    for reply, needle in cases:
        m, s, alerts, _, _ = build(make_cfg(1, failure_alert_threshold=1), script={"190101": [reply]})
        out = m.run_round()
        assert out.all_failed and len(alerts) == 1 and needle in alerts[0].message, needle


def test_failure_alert_at_threshold_then_recovery():
    m, s, alerts, _, _ = build(make_cfg(1), script={"190101": [(503, "")] * 4})
    for _ in range(4):
        m.run_round()
    assert [a.title for a in alerts] == ["农行纪念币监控：查询连续失败"]
    m.run_round()
    assert alerts[-1].title == "农行纪念币监控已恢复"


def test_failed_org_does_not_forget_stock():
    reply = orgs(("L1", "城北支行 5"))
    m, s, alerts, alarm, _ = build(make_cfg(1), script={"190101": [reply, (503, ""), reply]},
                                   quotas={"L1": [products(("201950", 5))]})
    for _ in range(3):
        m.run_round()
    assert alarm.starts == 1


def test_non_leaf_org_triggers_parse_alert_once():
    non_leaf = orgs(("190101", "拱墅支行"), ("190201", "城西支行"))
    m, s, alerts, _, _ = build(make_cfg(1), script={"190101": [non_leaf, non_leaf, ALL_ZERO]})
    m.run_round()
    m.run_round()
    assert [a.title for a in alerts] == ["农行纪念币监控：解析异常"] and "list" in alerts[0].message
    m.run_round()
    assert alerts[-1].title == "农行纪念币监控已恢复"


def test_status_alerts_in_one_round_are_combined():
    m, s, alerts, _, _ = build(make_cfg(2, failure_alert_threshold=1),
                               script={"190101": [(503, "")], "190001": [(503, "")]})
    m.run_round()
    assert len(alerts) == 1 and "2 条状态变化" in alerts[0].title


def test_unexpected_exception_in_query_is_a_failure():
    m, s, alerts, _, _ = build(make_cfg(1, failure_alert_threshold=1), script={"190101": [RuntimeError("bug")]})
    out = m.run_round()
    assert out.all_failed and "程序异常" in alerts[0].message


def test_notify_exception_does_not_break_round():
    m, s, _, alarm, _ = build(make_cfg(1), script={"190101": [orgs(("L1", "城北支行 5"))]},
                              quotas={"L1": [products(("201950", 5))]})
    m._notify = lambda alert: (_ for _ in ()).throw(RuntimeError("通知坏了"))
    m.run_round()
    assert alarm.starts == 1


# ---- 节奏 ----

def test_gap_between_orgs():
    m, s, _, _, t = build(make_cfg(3, org_gap_seconds=(1, 2)))
    m.run_round()
    assert t.sleeps == [2, 2]


def test_delay_is_interval_and_backoff_doubles_to_cap():
    m, _, _, _, _ = build(make_cfg(interval_seconds=10))
    assert m.next_delay(RoundOutcome()) == 10
    delays = [m.next_delay(RoundOutcome(all_failed=True)) for _ in range(7)]
    assert delays == [20, 40, 80, 160, MAX_BACKOFF, MAX_BACKOFF, MAX_BACKOFF]
    assert m.next_delay(RoundOutcome()) == 10
    assert m.next_delay(RoundOutcome(all_failed=True)) == 20
    m, _, _, _, _ = build(make_cfg(interval_seconds=600))       # 间隔本来就比上限长：退避不能反而更频繁
    assert [m.next_delay(RoundOutcome(all_failed=True)) for _ in range(2)] == [600, 600]


def test_no_jitter_by_default_and_jitter_when_configured():
    m, _, _, _, _ = build(make_cfg(interval_seconds=10))
    assert m.next_delay(RoundOutcome()) == 10
    m, _, _, _, _ = build(make_cfg(interval_seconds=10, jitter_seconds=3))
    assert m.next_delay(RoundOutcome()) == 13


def test_stop_before_round_sends_nothing():
    stop = threading.Event()
    stop.set()
    m, s, alerts, alarm, _ = build()
    m.run_round(stop)
    assert s.queried == [] and alerts == [] and alarm.starts == 0


def test_stop_during_last_query_notifies_but_does_not_ring():
    stop = threading.Event()
    m, s, alerts, alarm, _ = build(make_cfg(1), quotas={"L1": [products(("201950", 5))]})
    s.query = lambda code: (stop.set(), orgs(("L1", "城北支行 5")))[1]
    m.run_round(stop)
    assert [a.message for a in alerts] == ["拱墅 城北支行 余量:5"] and alarm.starts == 0


def test_run_forever_polls_every_interval_until_stopped():
    stop = threading.Event()
    m, s, _, _, t = build(make_cfg(1, interval_seconds=10))

    def on_sleep(ft):
        if ft.now >= 25:
            stop.set()
    t.on_sleep = on_sleep
    m.run_forever(stop)
    assert s.queried == ["190101"] * 3          # 0s、10s、20s 各一轮
    assert all(d <= 1.0 for d in t.sleeps)      # 等待期按秒检查停止信号


def test_run_forever_survives_unexpected_exception():
    stop = threading.Event()
    m, s, alerts, _, t = build(make_cfg(1, failure_alert_threshold=1))
    calls = []

    def boom(_stop=None):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bug")
        stop.set()
        return RoundOutcome()
    m.run_round = boom
    m.run_forever(stop)
    assert len(calls) == 2 and "程序异常" in alerts[0].message


# ---- 只看指定网点（banks） ----

GONGSHU = orgs(("L1", "城北支行 0"), ("L2", "半山支行 3"))


def test_banks_filter_ignores_other_leaves():
    m, s, alerts, alarm, _ = build(make_cfg(1, banks=("城北支行",)), script={"190101": [GONGSHU]})
    out = m.run_round()
    assert s.confirmed == [] and alerts == [] and alarm.starts == 0
    assert out.stock == {"拱墅": ()}


def test_banks_filter_alerts_for_wanted_leaf_by_name_or_code():
    for wanted in ("城北支行", "L1"):
        m, s, alerts, alarm, _ = build(make_cfg(1, banks=(wanted,)),
                                       script={"190101": [orgs(("L1", "城北支行 2"), ("L2", "半山支行 3"))]},
                                       quotas={"L1": [products(("201950", 2))]})
        m.run_round()
        assert s.confirmed == ["L1"]
        assert [a.message for a in alerts] == ["拱墅 城北支行 余量:2"] and alarm.starts == 1


def test_banks_filter_limits_audit():
    m, s, _, _, _ = build(make_cfg(1, banks=("城北支行",), audit_per_round=5), script={"190101": [GONGSHU, GONGSHU]})
    m.run_round()
    m.run_round()
    assert s.confirmed == ["L1", "L1"]


def test_banks_filter_entry_not_found_alerts_at_threshold_then_recovers():
    m, _, alerts, _, _ = build(make_cfg(2, banks=("城北支行", "城北分行"), failure_alert_threshold=2),
                               script={"190101": [GONGSHU, GONGSHU, orgs(("L1", "城北支行 0"), ("L9", "城北分行 0"))]})
    m.run_round()
    assert alerts == []
    m.run_round()
    assert len(alerts) == 1 and "城北分行" in alerts[0].message and "城北支行" not in alerts[0].message
    m.run_round()
    assert len(alerts) == 2 and alerts[1].title == "农行纪念币监控已恢复"


def test_banks_filter_not_found_is_not_judged_when_an_org_failed():
    m, _, alerts, _, _ = build(make_cfg(2, banks=("城北支行",), failure_alert_threshold=1),
                               script={"190101": [requests.Timeout("x")]})
    m.run_round()
    assert all("城北支行" not in a.message for a in alerts)
