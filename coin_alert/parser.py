"""把农行接口响应解析成结构化结果。纯函数：无 I/O、无日志，便于测试。

所有接口都返回同一种 JSON 外壳：
    {"status": "200", "returnMsg": "请求成功", "result": {"respCode": "0000", ..., "<键>": {"status": "SUCCESS", "result": ...}}}
GetOrgs 的 <键> 是 orgs，result 是下级机构列表；末级网点的 orgName 形如 "城北支行 0"，
末尾的数字是余量，非末级机构（省 / 市 / 区县支行）的名称不带数字。
GetOrgProducts 的 <键> 是 orgProducts，result 是 [{"product": "201950", "quota": 0}]，quota 是该网点的准确余量。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

SNIPPET_LEN = 120
UNRECOGNIZED_LEN = 300
AUTH_FAILED_STATUS = "FPTBE9401"


@dataclass(frozen=True)
class Bank:
    name: str                 # 网点名称（已去掉末尾的余量数字）
    count: int                # 余量
    code: str                 # orgCode
    enabled: bool = True      # 页面上是否可选
    raw: Dict[str, Any] = field(default_factory=dict, compare=False, hash=False)


@dataclass(frozen=True)
class Ok:
    banks: Tuple[Bank, ...]
    parse_errors: int = 0
    error_snippets: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Rejected:
    """HTTP 200 但业务上失败（外壳 status 不是 200、respCode 不是 0000 等），消息原样保留。"""
    message: str
    auth_failed: bool = False


@dataclass(frozen=True)
class HttpError:
    status: int


@dataclass(frozen=True)
class Unrecognized:
    """不是预期的 JSON：WAF 拦截页、维护页或接口格式变了。"""
    snippet: str


QueryResult = Union[Ok, Rejected, HttpError, Unrecognized]

# 只有明确标记为不可选才跳过；字段缺失或出现没见过的取值时按可选处理，宁可误报不漏报
_DISABLED = ("0", 0, False, "false")
_NAME_COUNT = re.compile(r"^(.*\S)\s+(-?\d+)$", re.DOTALL)


def _unwrap(status: int, text: str, key: str) -> Tuple[Any, Optional[Union[Rejected, HttpError, Unrecognized]]]:
    """剥掉外壳，返回 (最内层 result, None)；任何一层不对返回 (None, 错误结果)。"""
    if status >= 300:
        return None, HttpError(status)
    try:
        data = json.loads(text)
    except ValueError:
        return None, Unrecognized(text[:UNRECOGNIZED_LEN].strip())
    if not isinstance(data, dict):
        return None, Unrecognized(text[:UNRECOGNIZED_LEN].strip())
    if str(data.get("status")) != "200":
        code = str(data.get("status"))
        return None, Rejected(f"{data.get('returnMsg') or '未知错误'}（{code}）", auth_failed=code == AUTH_FAILED_STATUS)
    result = data.get("result")
    if not isinstance(result, dict):
        return None, Unrecognized(text[:UNRECOGNIZED_LEN].strip())
    if str(result.get("respCode")) != "0000":
        return None, Rejected(f"{result.get('respMessage') or '未知错误'}（{result.get('respCode')}）")
    inner = result.get(key)
    if not isinstance(inner, dict):
        return None, Unrecognized(text[:UNRECOGNIZED_LEN].strip())
    if inner.get("status") != "SUCCESS":
        return None, Rejected(f"{key} 返回 {inner.get('status')}")
    return inner.get("result"), None


def is_auth_failure(status: int, text: str) -> bool:
    """匿名令牌过期 / 无效时服务端返回 {"status": "FPTBE9401", "returnMsg": "认证失败"}。
    只认正文里的这个状态码：单看 HTTP 403 分不清是令牌失效还是被拦截，被拦截时反复换令牌只会多发请求。"""
    try:
        data = json.loads(text)
    except ValueError:
        return False
    return isinstance(data, dict) and str(data.get("status")) == AUTH_FAILED_STATUS


def split_name_count(org_name: str) -> Tuple[str, Optional[int]]:
    """"城北支行 0" → ("城北支行", 0)；末尾没有数字返回 (原名, None)。"""
    m = _NAME_COUNT.match(org_name.strip())
    if not m:
        return org_name.strip(), None
    return m.group(1), int(m.group(2))


def parse_orgs(status: int, text: str) -> QueryResult:
    """解析 GetOrgs。把每个下级机构都当作末级网点：名称末尾没有余量数字的计为解析错误（余量按 0）。"""
    items, err = _unwrap(status, text, "orgs")
    if err is not None:
        return err
    if items is None:
        items = []
    if not isinstance(items, list):
        return Unrecognized(text[:UNRECOGNIZED_LEN].strip())
    banks: List[Bank] = []
    errors: List[str] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("orgCode") or not isinstance(item.get("orgName"), str):
            errors.append(json.dumps(item, ensure_ascii=False)[:SNIPPET_LEN])
            continue
        name, count = split_name_count(item["orgName"])
        if count is None:
            errors.append(json.dumps(item, ensure_ascii=False)[:SNIPPET_LEN])
            count = 0
        banks.append(Bank(name=name, count=count, code=str(item["orgCode"]),
                          enabled=item.get("enabled") not in _DISABLED, raw=item))
    return Ok(banks=tuple(banks), parse_errors=len(errors), error_snippets=tuple(errors))


def parse_children(status: int, text: str) -> Union[Tuple[Tuple[str, str], ...], Rejected, HttpError, Unrecognized]:
    """解析 GetOrgs 用于浏览机构树：返回 ((orgCode, 原始 orgName), ...)，不要求名称带余量。"""
    items, err = _unwrap(status, text, "orgs")
    if err is not None:
        return err
    if not isinstance(items, list):
        return ()
    return tuple((str(i["orgCode"]), str(i.get("orgName") or "")) for i in items
                 if isinstance(i, dict) and i.get("orgCode"))


def parse_quota(status: int, text: str, product_id: Optional[str] = None) -> Optional[int]:
    """解析 GetOrgProducts，返回余量；任何地方不对都返回 None（调用方据此决定是否沿用名称里的数字）。
    指定 product_id 时只看该产品；否则取所有产品中的最大值。"""
    items, err = _unwrap(status, text, "orgProducts")
    if err is not None or not isinstance(items, list):
        return None
    quotas: List[int] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if product_id and str(item.get("product")) != product_id:
            continue
        quota = item.get("quota")
        if isinstance(quota, bool) or not isinstance(quota, (int, float, str)):
            continue
        try:
            quotas.append(int(float(quota)))
        except (ValueError, OverflowError):
            continue
    return max(quotas) if quotas else None
