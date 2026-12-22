from coin_alert.alerter import HealthTracker, StockTracker, combine_alerts, format_stock_alert
from coin_alert.parser import Bank


def b(name, count, code=None):
    return Bank(name=name, count=count, code=code or name)


def test_first_stock_is_new():
    t = StockTracker()
    assert t.update({"拱墅": (b("A", 5),)}, set()) == [("拱墅", b("A", 5))]


def test_same_stock_not_repeated():
    t = StockTracker()
    t.update({"拱墅": (b("A", 5),)}, set())
    assert t.update({"拱墅": (b("A", 5),)}, set()) == []


def test_increase_alerts_decrease_does_not():
    t = StockTracker()
    t.update({"拱墅": (b("A", 5),)}, set())
    assert t.update({"拱墅": (b("A", 8),)}, set()) == [("拱墅", b("A", 8))]
    assert t.update({"拱墅": (b("A", 3),)}, set()) == []


def test_disappear_then_reappear_is_new():
    t = StockTracker()
    t.update({"拱墅": (b("A", 5),)}, set())
    assert t.update({"拱墅": ()}, set()) == []
    assert t.update({"拱墅": (b("A", 5),)}, set()) == [("拱墅", b("A", 5))]


def test_failed_org_keeps_last_stock():
    t = StockTracker()
    t.update({"拱墅": (b("A", 5),), "西湖": ()}, set())
    assert t.update({"西湖": ()}, {"拱墅"}) == []
    assert t.update({"拱墅": (b("A", 5),), "西湖": ()}, set()) == []


def test_same_name_different_code_tracked_separately():
    t = StockTracker()
    t.update({"拱墅": (b("营业部", 5, "1"),)}, set())
    assert t.update({"拱墅": (b("营业部", 5, "1"), b("营业部", 5, "2"))}, set()) == [("拱墅", b("营业部", 5, "2"))]


def test_new_items_sorted_by_org_then_name():
    t = StockTracker()
    got = t.update({"西湖": (b("Z", 1), b("B", 1)), "拱墅": (b("A", 1),)}, set())
    assert [(o, x.name) for o, x in got] == sorted([("西湖", "Z"), ("西湖", "B"), ("拱墅", "A")])


def test_stock_message_format():
    a = format_stock_alert("2027年贺岁纪念钞", [("拱墅", b("城北支行", 5))])
    assert a.title == "农行「2027年贺岁纪念钞」可预约提醒"
    assert a.message == "拱墅 城北支行 余量:5"
    assert a.sound == "default"


def test_stock_message_truncates():
    items = [("拱墅", b(f"中国农业银行杭州某某支行{i:03d}", 5)) for i in range(100)]
    a = format_stock_alert("I209", items)
    assert len(a.message) <= 1000 and a.message.endswith("…等 100 个网点")


def test_org_failure_threshold():
    h = HealthTracker(3)
    assert h.org_failed("拱墅", "HTTP 503") is None
    assert h.org_failed("拱墅", "HTTP 503") is None
    a = h.org_failed("拱墅", "HTTP 503")
    assert a is not None and "拱墅" in a.message and "HTTP 503" in a.message and a.sound == "Basso"
    assert h.org_failed("拱墅", "HTTP 503") is None
    assert h.org_ok("拱墅") is not None


def test_org_ok_without_alert_is_silent():
    h = HealthTracker(3)
    h.org_failed("拱墅", "x")
    h.org_failed("拱墅", "x")
    assert h.org_ok("拱墅") is None
    assert h.org_failed("拱墅", "x") is None   # 计数已清零


def test_parse_errors_once():
    h = HealthTracker(3)
    a = h.parse_errors("拱墅", ('{"orgName": "拱墅支行"}',))
    assert a is not None and "拱墅支行" in a.message and "解析异常" in a.title
    assert h.parse_errors("拱墅", ("x",)) is None
    assert h.parse_ok("拱墅") is not None
    assert h.parse_ok("拱墅") is None


def test_name_mismatch_only_once():
    h = HealthTracker(3)
    a = h.name_mismatch("拱墅", b("城北支行", 0), 6)
    assert a is not None and "城北支行" in a.message and "6" in a.message and "audit_per_round" in a.message
    assert h.name_mismatch("西湖", b("B", 0), 1) is None


def test_combine_alerts():
    h = HealthTracker(1)
    a1, a2 = h.org_failed("拱墅", "x"), h.org_ok("拱墅")
    assert combine_alerts([a1]) is a1
    c = combine_alerts([a1, a2])
    assert "2 条状态变化" in c.title and c.sound == "Basso" and a1.message in c.message
