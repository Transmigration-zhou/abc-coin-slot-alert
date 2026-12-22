import json

import pytest
import requests

import main as cli
from tests.helpers import orgs, products


class FakeSession:
    replies = {}
    quotas = {}

    def __init__(self, config, on_token=None):
        self.config = config

    def query(self, code):
        r = self.replies.get(code, orgs())
        if isinstance(r, Exception):
            raise r
        return r

    def org_products(self, code):
        r = self.quotas.get(code, products(("201950", 0)))
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "AbcSession", FakeSession)
    monkeypatch.setattr(cli, "LIST_GAP", 0)
    FakeSession.replies, FakeSession.quotas = {}, {}

    def _run(args, config=None):
        path = tmp_path / "config.json"
        base = {"issue_id": "I209", "label": "贺岁钞", "log_file": None, "orgs": {"拱墅": "190101"}}
        path.write_text(json.dumps({**base, **(config or {})}, ensure_ascii=False), encoding="utf-8")
        rc = cli.main(["-c", str(path)] + args)
        out = capsys.readouterr()
        return rc, out.out, out.err
    return _run


def test_missing_config_exits_1(tmp_path, capsys):
    assert cli.main(["-c", str(tmp_path / "nope.json"), "once"]) == 1
    assert "找不到配置文件" in capsys.readouterr().err


def test_once_no_stock(run):
    FakeSession.replies = {"190101": orgs(("L1", "城北支行 0"), ("L2", "半山支行 0"))}
    rc, out, _ = run(["once"])
    assert rc == 0 and "「拱墅」共 2 个网点，均无货" in out


def test_once_with_stock_shows_confirmed_quota(run):
    FakeSession.replies = {"190101": orgs(("L1", "城北支行 5"), ("L2", "半山支行 0"), ("L3", "大关支行 3"))}
    FakeSession.quotas = {"L1": products(("201950", 4)), "L3": requests.Timeout("x")}
    rc, out, _ = run(["once"])
    assert rc == 0 and "2 个显示有货" in out
    assert "城北支行（L1）  名称显示:5  余量接口确认:4" in out
    assert "大关支行（L3）  名称显示:3  余量接口未确认" in out


def test_once_by_name_or_any_code(run):
    FakeSession.replies = {"190101": orgs(("L1", "城北支行 0")), "190001": orgs(("L9", "西湖网点 0"))}
    assert "「拱墅」" in run(["once", "拱墅"])[1]
    assert "「拱墅」" in run(["once", "190101"])[1]
    assert "「190001」共 1 个网点" in run(["once", "190001"])[1]
    rc, _, err = run(["once", "不存在"])
    assert rc == 1 and "不存在" in err


def test_once_failures_exit_1(run):
    for reply, needle in [((503, ""), "HTTP 503"), (requests.ConnectionError("断网"), "请求失败"),
                          (orgs(), "没有下级网点"), ((200, "<html>"), "不是预期的格式")]:
        FakeSession.replies = {"190101": reply}
        rc, out, _ = run(["once"])
        assert rc == 1 and needle in out, needle


def test_once_non_leaf_hints_list(run):
    FakeSession.replies = {"190101": orgs(("190113", "拱墅支行"))}
    rc, out, _ = run(["once"])
    assert rc == 1 and "python main.py list 190101" in out


def test_once_and_monitor_require_orgs(run):
    for args in (["once"], []):
        rc, _, err = run(args, {"orgs": {}})
        assert rc == 1 and "python main.py list" in err


def test_list_defaults_to_root(run):
    FakeSession.replies = {"999999": orgs(("199999", "浙江省分行"), ("449999", "广东省分行"))}
    rc, out, _ = run(["list"], {"orgs": {}})
    assert rc == 0 and out.splitlines() == ["199999  浙江省分行", "449999  广东省分行"]


def test_list_depth_expands_children(run):
    FakeSession.replies = {"190999": orgs(("190101", "拱墅支行"), ("190001", "西湖支行")),
                           "190101": orgs(("L1", "城北支行 0")), "190001": (503, "")}
    rc, out, _ = run(["list", "190999", "-d", "2"])
    assert out.splitlines() == ["190101  拱墅支行", "  L1  城北支行 0", "190001  西湖支行", "  （190001 查询失败：HTTP 503）"]
    assert rc == 1


def test_list_empty_and_network_error(run):
    rc, out, _ = run(["list", "123456"])
    assert rc == 1 and "没有下级机构" in out
    FakeSession.replies = {"999999": requests.ConnectionError("断网")}
    rc, _, err = run(["list"])
    assert rc == 1 and "请求失败" in err


def test_once_respects_banks_filter(run):
    FakeSession.replies = {"190101": orgs(("L1", "城北支行 0"), ("L2", "半山支行 5"))}
    rc, out, _ = run(["once"], {"banks": ["城北支行"]})
    assert rc == 0 and "「拱墅」共 2 个网点，只看其中 1 个，均无货" in out and "半山支行" not in out
    FakeSession.replies = {"190101": orgs(("L1", "城北支行 4"), ("L2", "半山支行 5"))}
    rc, out, _ = run(["once"], {"banks": ["L1"]})
    assert rc == 0 and "城北支行（L1）  名称显示:4" in out and "半山支行" not in out
    rc, out, _ = run(["once"], {"banks": ["城北分行"]})
    assert rc == 1 and "城北分行" in out
