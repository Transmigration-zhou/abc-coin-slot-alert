import base64
import json
from pathlib import Path

import pytest
import requests

from coin_alert.config import Config
from coin_alert.session import TOKEN_MARGIN, TOKEN_TTL, AbcSession, TokenError, jwt_expiry, sign
from tests.helpers import AUTH_FAILED, orgs, products


def make_cfg(**kw):
    return Config(issue_id="I209", label="钞", orgs=(("拱墅", "190101"),), lock_file=Path("/nonexistent"),
                  log_file=None, **kw)


def jwt(exp=None):
    payload = {"userId": "ORDER_x"} if exp is None else {"exp": exp, "userId": "ORDER_x"}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"aGVhZGVy.{body}.c2ln"


def token_reply(token, checksum="CHK"):
    return 200, json.dumps({"status": "200", "returnMsg": "请求成功",
                            "result": {"token": token, "checksum": checksum, "coinDegree": "false"}})


class FakeResponse:
    def __init__(self, status, text):
        self.status_code, self.text, self.encoding = status, text, None


class FakeHttp:
    """替换 requests.Session.post：按顺序吐出预设的回复，并记录每次请求。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def post(self, url, data=None, headers=None, timeout=None, allow_redirects=None):
        self.calls.append({"path": url.rsplit("/", 1)[-1], "data": data, "headers": dict(headers),
                           "allow_redirects": allow_redirects})
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return FakeResponse(*r)


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def make(replies, clock=None, on_token=None, **kw):
    s = AbcSession(make_cfg(**kw), clock=clock or Clock(), on_token=on_token)
    fake = FakeHttp(replies)
    s._http.post = fake.post
    return s, fake


def test_jwt_expiry():
    assert jwt_expiry(jwt(1798037829)) == 1798037829.0
    assert jwt_expiry(jwt()) is None
    assert jwt_expiry("不是jwt") is None
    assert jwt_expiry("a.@@@.c") is None


def test_first_query_fetches_token_then_queries():
    s, http = make([token_reply(jwt(2_000_000)), orgs(("190113", "城北支行 0"))])
    status, text = s.query("190101")
    assert status == 200 and "城北支行" in text
    first, second = http.calls
    assert first["path"] == "getOrderUrl"
    assert json.loads(first["data"]) == {"issueId": "I209", "batchOrder": "1", "tokenType": "ORDER"}
    assert "X-Token" not in first["headers"]
    assert second["path"] == "GetOrgs"
    assert json.loads(second["data"]) == {"orgCode": "190101", "issueId": "I209", "orgsBatch": "1"}
    assert second["headers"]["X-Token"] == jwt(2_000_000) and second["headers"]["X-Hash"] == "CHK"
    assert second["allow_redirects"] is False


def test_signature_covers_exact_bytes_sent():
    s, http = make([token_reply(jwt(2_000_000)), orgs()])
    s.query("190101")
    for call in http.calls:
        assert isinstance(call["data"], bytes) and b" " not in call["data"]
        assert call["headers"]["Api-Signature"] == sign(call["data"])


def test_batch_order_is_used():
    s, http = make([token_reply(jwt(2_000_000)), orgs()], batch_order="2")
    s.query("190101")
    assert json.loads(http.calls[0]["data"])["batchOrder"] == "2"
    assert json.loads(http.calls[1]["data"])["orgsBatch"] == "2"


def test_token_reused_across_calls():
    s, http = make([token_reply(jwt(2_000_000)), orgs(), products(("201950", 3))])
    s.query("190101")
    s.org_products("190113")
    assert [c["path"] for c in http.calls] == ["getOrderUrl", "GetOrgs", "GetOrgProducts"]
    assert json.loads(http.calls[2]["data"]) == {"issueId": "I209", "orgCode": "190113"}


def test_token_refreshed_before_expiry():
    clock = Clock(1_000_000.0)
    s, http = make([token_reply(jwt(1_001_000), "C1"), orgs(), orgs(), token_reply(jwt(1_090_000), "C2"), orgs()],
                   clock=clock)
    s.query("1")
    clock.now = 1_001_000 - TOKEN_MARGIN - 1
    s.query("1")                              # 还没到提前量：继续用旧令牌
    clock.now = 1_001_000 - TOKEN_MARGIN
    s.query("1")
    assert [c["path"] for c in http.calls] == ["getOrderUrl", "GetOrgs", "GetOrgs", "getOrderUrl", "GetOrgs"]
    assert http.calls[-1]["headers"]["X-Hash"] == "C2"


def test_token_without_exp_uses_default_ttl():
    clock = Clock(1_000_000.0)
    s, http = make([token_reply(jwt()), orgs(), orgs(), token_reply(jwt()), orgs()], clock=clock)
    s.query("1")
    clock.now += TOKEN_TTL - TOKEN_MARGIN - 1
    s.query("1")
    clock.now += 1
    s.query("1")
    assert [c["path"] for c in http.calls].count("getOrderUrl") == 2


def test_auth_failure_refreshes_and_retries_once():
    s, http = make([token_reply(jwt(2_000_000), "C1"), AUTH_FAILED, token_reply(jwt(2_000_000), "C2"),
                    orgs(("1", "A 0"))])
    status, text = s.query("190101")
    assert "A 0" in text
    assert [c["path"] for c in http.calls] == ["getOrderUrl", "GetOrgs", "getOrderUrl", "GetOrgs"]
    assert http.calls[-1]["headers"]["X-Hash"] == "C2"


def test_auth_failure_twice_returns_the_failure():
    s, http = make([token_reply(jwt(2_000_000)), AUTH_FAILED, token_reply(jwt(2_000_000)), AUTH_FAILED])
    assert s.query("190101") == AUTH_FAILED
    assert len(http.calls) == 4


@pytest.mark.parametrize("reply", [
    (200, "<html>拦截</html>"),
    (200, json.dumps({"status": "FPTBE0001", "returnMsg": "系统繁忙", "result": None})),
    (200, json.dumps({"status": "200", "result": {"token": "", "checksum": "c"}})),
    (200, json.dumps({"status": "200", "result": {"token": "t"}})),
    (200, "[]"),
    (503, ""),
])
def test_token_failure_raises_token_error(reply):
    s, http = make([reply, token_reply(jwt(2_000_000)), orgs()])
    with pytest.raises(TokenError):
        s.query("190101")
    assert s.secrets() == []
    s.query("190101")                         # 下一次调用会重新取令牌
    assert [c["path"] for c in http.calls] == ["getOrderUrl", "getOrderUrl", "GetOrgs"]


def test_token_error_message_never_contains_response_body():
    leaky = (200, json.dumps({"status": "200", "returnMsg": "请求成功", "result": {"token": "eyJSECRET.aaa.bbb", "checksum": ""}}))
    s, _ = make([leaky])
    with pytest.raises(TokenError) as e:
        s.query("190101")
    assert "eyJSECRET" not in str(e.value) and "请求成功" in str(e.value)


def test_http_403_is_not_treated_as_token_expiry():
    s, http = make([token_reply(jwt(2_000_000)), (403, "<html>blocked</html>")])
    assert s.query("190101") == (403, "<html>blocked</html>")
    assert [c["path"] for c in http.calls] == ["getOrderUrl", "GetOrgs"] and s.secrets() != []


def test_token_error_is_a_request_exception():
    assert issubclass(TokenError, requests.RequestException)


def test_network_error_propagates():
    s, _ = make([token_reply(jwt(2_000_000)), requests.ConnectionError("断网")])
    with pytest.raises(requests.ConnectionError):
        s.query("190101")


def test_on_token_receives_secrets():
    seen = []
    s, _ = make([token_reply("tok.en.x", "CHK")], on_token=seen.append)
    with pytest.raises(IndexError):           # 回复用完了；这里只关心令牌回调
        s.query("1")
    assert seen == [["tok.en.x", "CHK"]] and s.secrets() == ["tok.en.x", "CHK"]


def test_does_not_use_system_proxy():
    assert AbcSession(make_cfg())._http.trust_env is False
