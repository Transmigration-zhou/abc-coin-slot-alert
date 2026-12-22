import json

from coin_alert.parser import (Bank, HttpError, Ok, Rejected, Unrecognized, is_auth_failure, parse_children,
                               parse_orgs, parse_quota, split_name_count)
from tests.helpers import AUTH_FAILED, envelope, orgs, products


def test_split_name_count():
    assert split_name_count("城北支行 0") == ("城北支行", 0)
    assert split_name_count("阿里革吉县支行（营业室） 12") == ("阿里革吉县支行（营业室）", 12)
    assert split_name_count("  拱墅支行营业部   3 ") == ("拱墅支行营业部", 3)
    assert split_name_count("拱墅支行") == ("拱墅支行", None)
    assert split_name_count("解放路支行2") == ("解放路支行2", None)     # 数字前没有空格：是名称的一部分


def test_parse_leaf_orgs():
    r = parse_orgs(*orgs(("1901015", "拱墅支行营业部 0"), ("190113", "城北支行 7"), ("190128", "华丰路支行 2", "0")))
    assert isinstance(r, Ok) and r.parse_errors == 0
    assert r.banks == (Bank("拱墅支行营业部", 0, "1901015"), Bank("城北支行", 7, "190113"),
                       Bank("华丰路支行", 2, "190128", enabled=False))


def test_only_explicit_disable_counts_as_disabled():
    def enabled(value):
        return parse_orgs(200, envelope("orgs", [{"orgCode": "1", "orgName": "A 5", "enabled": value}])).banks[0].enabled
    assert [enabled(v) for v in ("1", 1, True, "true", None, "Y")] == [True] * 6
    assert [enabled(v) for v in ("0", 0, False, "false")] == [False] * 4
    assert parse_orgs(200, envelope("orgs", [{"orgCode": "1", "orgName": "A 5"}])).banks[0].enabled is True


def test_non_leaf_names_are_parse_errors():
    r = parse_orgs(*orgs(("190101", "拱墅支行"), ("190201", "城西支行")))
    assert isinstance(r, Ok) and r.parse_errors == 2 and "拱墅支行" in r.error_snippets[0]
    assert [b.count for b in r.banks] == [0, 0]


def test_malformed_items_are_parse_errors():
    status, text = 200, envelope("orgs", [{"orgName": "没有代码 3"}, "字符串", {"orgCode": "1", "orgName": None}])
    r = parse_orgs(status, text)
    assert isinstance(r, Ok) and r.banks == () and r.parse_errors == 3


def test_empty_and_null_list():
    assert parse_orgs(200, envelope("orgs", [])) == Ok(banks=())
    assert parse_orgs(200, envelope("orgs", None)) == Ok(banks=())


def test_http_errors():
    assert parse_orgs(503, "<html>") == HttpError(503)
    assert parse_orgs(302, "") == HttpError(302)


def test_rejections():
    r = parse_orgs(*AUTH_FAILED)
    assert isinstance(r, Rejected) and r.auth_failed and "认证失败" in r.message
    r = parse_orgs(200, envelope("orgs", [], resp_code="9999"))
    assert isinstance(r, Rejected) and not r.auth_failed and "系统繁忙" in r.message and "9999" in r.message
    r = parse_orgs(200, envelope("orgs", [], inner_status="FAIL"))
    assert isinstance(r, Rejected) and "FAIL" in r.message


def test_unrecognized():
    assert isinstance(parse_orgs(200, "<html>拦截页</html>"), Unrecognized)
    assert isinstance(parse_orgs(200, "[1, 2]"), Unrecognized)
    assert isinstance(parse_orgs(200, json.dumps({"status": "200", "result": None})), Unrecognized)
    assert isinstance(parse_orgs(200, json.dumps({"status": "200", "result": {"respCode": "0000"}})), Unrecognized)
    assert isinstance(parse_orgs(200, envelope("orgs", {"不是": "列表"})), Unrecognized)


def test_is_auth_failure():
    assert is_auth_failure(*AUTH_FAILED)
    assert is_auth_failure(403, AUTH_FAILED[1])
    assert not is_auth_failure(401, "")                 # 只认正文：单看状态码分不清令牌失效和被拦截
    assert not is_auth_failure(403, "<html>blocked</html>")
    assert not is_auth_failure(*orgs(("1", "A 0")))
    assert not is_auth_failure(200, "<html>")
    assert not is_auth_failure(503, "<html>")


def test_parse_children_keeps_raw_names():
    assert parse_children(*orgs(("190101", "拱墅支行"), ("190113", "城北支行 0"))) == (
        ("190101", "拱墅支行"), ("190113", "城北支行 0"))
    assert parse_children(200, envelope("orgs", None)) == ()
    assert parse_children(500, "") == HttpError(500)


def test_parse_quota():
    assert parse_quota(*products(("201950", 0))) == 0
    assert parse_quota(*products(("201950", 5))) == 5
    assert parse_quota(*products(("201950", "8"))) == 8
    assert parse_quota(*products(("201950", 0), ("201951", 4))) == 4            # 不指定产品：取最大
    assert parse_quota(*products(("201950", 0), ("201951", 4)), "201950") == 0  # 指定产品：只看它
    assert parse_quota(*products(("201951", 4)), "201950") is None


def test_parse_quota_failures_are_none():
    assert parse_quota(*products()) is None
    assert parse_quota(*products(("201950", None))) is None
    assert parse_quota(*products(("201950", True))) is None
    assert parse_quota(*products(("201950", "很多"))) is None
    assert parse_quota(*AUTH_FAILED) is None
    assert parse_quota(500, "") is None
    assert parse_quota(200, "<html>") is None
    assert parse_quota(*orgs(("1", "A 3"))) is None
