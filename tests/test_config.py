import json

import pytest

from coin_alert.config import ConfigError, load_config


def write(tmp_path, data, name="config.json"):
    p = tmp_path / name
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def test_minimal_config_defaults(tmp_path):
    c = load_config(write(tmp_path, {"issue_id": " I209 "}))
    assert c.issue_id == "I209" and c.label == "I209" and c.orgs == () and c.batch_order == "1"
    assert c.product_id is None
    assert (c.interval_seconds, c.jitter_seconds, c.org_gap_seconds) == (10, 0, (0, 0))
    assert (c.failure_alert_threshold, c.audit_per_round) == (3, 1)
    assert c.lock_file == tmp_path / ".config.lock" and c.log_file == tmp_path / "logs" / "config.log"


def test_full_config(tmp_path):
    c = load_config(write(tmp_path, {
        "_备注": "忽略", "issue_id": "I210", "label": "贺岁币", "batch_order": 2, "product_id": 201951,
        "orgs": {"拱墅": "190101", "西湖": "190001"}, "interval_seconds": 30, "jitter_seconds": 2,
        "org_gap_seconds": [0.5, 1], "failure_alert_threshold": 5, "audit_per_round": 0, "log_file": None}))
    assert c.orgs == (("拱墅", "190101"), ("西湖", "190001"))
    assert (c.label, c.batch_order, c.product_id) == ("贺岁币", "2", "201951")
    assert (c.interval_seconds, c.jitter_seconds, c.org_gap_seconds) == (30, 2, (0.5, 1))
    assert (c.failure_alert_threshold, c.audit_per_round, c.log_file) == (5, 0, None)


def test_orgs_as_code_list(tmp_path):
    assert load_config(write(tmp_path, {"issue_id": "I209", "orgs": ["190101", 190001]})).orgs == (
        ("190101", "190101"), ("190001", "190001"))


def test_files_follow_config_name(tmp_path):
    c = load_config(write(tmp_path, {"issue_id": "I210"}, name="config.i210.json"))
    assert c.lock_file == tmp_path / ".config.i210.lock" and c.log_file == tmp_path / "logs" / "config.i210.log"


def test_custom_log_file(tmp_path):
    assert load_config(write(tmp_path, {"issue_id": "I209", "log_file": "a/b.log"})).log_file == tmp_path / "a" / "b.log"


@pytest.mark.parametrize("data,needle", [
    ({}, "issue_id"),
    ({"issue_id": "  "}, "issue_id"),
    ({"issue_id": "I209", "orgs": "190101"}, "orgs"),
    ({"issue_id": "I209", "orgs": {"拱墅": "拱墅支行"}}, "代码不合法"),
    ({"issue_id": "I209", "orgs": {"": "190101"}}, "代码不合法"),
    ({"issue_id": "I209", "orgs": {"A": "190101", "B": "190101"}}, "机构代码 190101 重复"),
    ({"issue_id": "I209", "orgs": {"A": "190101", "A ": "190001"}}, "显示名「A」重复"),
    ({"issue_id": "I209", "batch_order": "一"}, "batch_order"),
    ({"issue_id": "I209", "org_gap_seconds": "12"}, "org_gap_seconds"),
    ({"issue_id": "I209", "org_gap_seconds": [-1, 1]}, "org_gap_seconds"),
    ({"issue_id": "I209", "interval_seconds": "快"}, "不合法"),
    ({"issue_id": "I209", "interval_seconds": 0}, "interval_seconds"),
    ({"issue_id": "I209", "jitter_seconds": -1}, "不能为负数"),
    ({"issue_id": "I209", "audit_per_round": -1}, "不能为负数"),
    ({"issue_id": "I209", "org_gap_seconds": [1]}, "org_gap_seconds"),
    ({"issue_id": "I209", "org_gap_seconds": [2, 1]}, "org_gap_seconds"),
    ({"issue_id": "I209", "org_gap_seconds": 3}, "org_gap_seconds"),
])
def test_invalid_config(tmp_path, data, needle):
    with pytest.raises(ConfigError) as e:
        load_config(write(tmp_path, data))
    assert needle in str(e.value)


def test_missing_and_broken_file(tmp_path):
    with pytest.raises(ConfigError) as e:
        load_config(tmp_path / "nope.json")
    assert "config.example.json" in str(e.value)
    bad = tmp_path / "config.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad)
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad)


@pytest.mark.parametrize("field,value", [
    ("interval_seconds", "NaN"), ("interval_seconds", "Infinity"), ("jitter_seconds", "Infinity"),
    ("audit_per_round", "Infinity"), ("failure_alert_threshold", "1e999"), ("org_gap_seconds", "[0, Infinity]"),
])
def test_non_finite_numbers_rejected(tmp_path, field, value):
    p = tmp_path / "config.json"
    p.write_text('{"issue_id": "I209", "%s": %s}' % (field, value), encoding="utf-8")   # json 模块接受这些非标准字面量
    with pytest.raises(ConfigError):
        load_config(p)


def test_null_batch_order_falls_back_to_default(tmp_path):
    assert load_config(write(tmp_path, {"issue_id": "I209", "batch_order": None})).batch_order == "1"


def test_banks_filter(tmp_path):
    assert load_config(write(tmp_path, {"issue_id": "I209"})).banks == ()
    c = load_config(write(tmp_path, {"issue_id": "I209", "banks": [" 城北支行 ", 190113]}))
    assert c.banks == ("城北支行", "190113")


@pytest.mark.parametrize("value", ["城北支行", [""], [["a"]], {"a": 1}])
def test_invalid_banks(tmp_path, value):
    with pytest.raises(ConfigError) as e:
        load_config(write(tmp_path, {"issue_id": "I209", "banks": value}))
    assert "banks" in str(e.value)
