"""与农行纪念币预约接口的 HTTP 会话。

接口不需要登录，但要带三个请求头：
- Api-Signature：请求体的 SM3 摘要（大写十六进制再 base64），没有密钥；
- X-Token / X-Hash：先调 getOrderUrl 拿到的匿名令牌和校验值，有效期 24 小时。
令牌只放在内存里：过期前自动换新，服务端返回"认证失败"时也换新并重试一次。
"""
from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from .config import Config
from .parser import is_auth_failure
from .sm3 import sm3_hex

logger = logging.getLogger(__name__)

BASE = "https://eapply.abchina.com/coin/api/"
ORIGIN = "https://eapply.abchina.com"
TIMEOUT = (5, 15)            # (连接, 读取) 秒
TOKEN_TTL = 24 * 3600        # JWT 里读不出过期时间时的保守估计
TOKEN_MARGIN = 600           # 距过期不足这么多秒就提前换新

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Content-Type": "application/json",
    "Origin": ORIGIN,
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"),
}


class TokenError(requests.RequestException):
    """拿不到匿名令牌。继承 RequestException，调用方按一次普通的请求失败处理。"""


def sign(body: bytes) -> str:
    return base64.b64encode(sm3_hex(body).upper().encode("ascii")).decode("ascii")


def jwt_expiry(token: str) -> Optional[float]:
    """读出 JWT 的 exp（秒级时间戳）；读不出返回 None。只解码，不校验签名。"""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return float(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
    except (IndexError, ValueError, AttributeError):
        return None


class AbcSession:
    def __init__(self, config: Config, base: str = BASE, clock: Callable[[], float] = time.time,
                 on_token: Optional[Callable[[List[str]], None]] = None):
        self._config = config
        self._base = base
        self._clock = clock
        self._on_token = on_token      # 令牌更新时回调，用于刷新日志脱敏名单
        self._http = requests.Session()
        # 走直连：系统代理如果是境外出口，境内银行站点可能拒绝或很慢
        self._http.trust_env = False
        self._http.headers.update(HEADERS)
        self._http.headers["Referer"] = (f"{ORIGIN}/coin/coin/OrdinaryCoinRequest"
                                         f"?id={config.issue_id}&batchOrder={config.batch_order}")
        self._token = ""
        self._checksum = ""
        self._expires = 0.0

    # ---- 对外接口 ----

    def query(self, org_code: str) -> Tuple[int, str]:
        """查询一个机构的下级机构（GetOrgs），返回 (HTTP 状态码, 正文)。网络异常抛 requests.RequestException。"""
        return self._call("GetOrgs", {"orgCode": org_code, "issueId": self._config.issue_id,
                                      "orgsBatch": self._config.batch_order})

    def org_products(self, org_code: str) -> Tuple[int, str]:
        """查询一个网点各产品的准确余量（GetOrgProducts）。"""
        return self._call("GetOrgProducts", {"issueId": self._config.issue_id, "orgCode": org_code})

    def secrets(self) -> List[str]:
        return [s for s in (self._token, self._checksum) if s]

    # ---- 内部 ----

    def _call(self, path: str, body: Dict[str, Any]) -> Tuple[int, str]:
        if not self._token or self._clock() >= self._expires - TOKEN_MARGIN:
            self._refresh_token()
        status, text = self._post(path, body, auth=True)
        if is_auth_failure(status, text):
            logger.info("令牌已失效，重新获取后重试")
            self._refresh_token()
            status, text = self._post(path, body, auth=True)
        return status, text

    def _post(self, path: str, body: Dict[str, Any], auth: bool) -> Tuple[int, str]:
        # 签名是对实际发出的字节算的，所以这里自己序列化，不交给 requests 的 json= 参数
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {"Api-Signature": sign(raw)}
        if auth:
            headers["X-Token"] = self._token
            headers["X-Hash"] = self._checksum
        response = self._http.post(self._base + path, data=raw, headers=headers, timeout=TIMEOUT,
                                   allow_redirects=False)
        response.encoding = "utf-8"
        return response.status_code, response.text

    def _refresh_token(self) -> None:
        self._token = self._checksum = ""
        status, text = self._post("getOrderUrl", {"issueId": self._config.issue_id,
                                                  "batchOrder": self._config.batch_order,
                                                  "tokenType": "ORDER"}, auth=False)
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        try:
            result = data["result"]
            token, checksum = result["token"], result["checksum"]
            if not (isinstance(token, str) and token and isinstance(checksum, str) and checksum):
                raise ValueError("token 为空")
        except (ValueError, TypeError, KeyError):
            # 错误信息里不带响应原文：这时令牌还没登记到日志脱敏名单，原文里万一有半截令牌会被明文记下来
            detail = (f"{data.get('status')} {data.get('returnMsg')}" if isinstance(data, dict)
                      else "响应不是预期的 JSON")
            raise TokenError(f"获取令牌失败（HTTP {status}）：{detail}") from None
        self._token, self._checksum = token, checksum
        now = self._clock()
        exp = jwt_expiry(token)
        self._expires = exp if exp is not None and exp > now else now + TOKEN_TTL
        if self._on_token is not None:
            self._on_token(self.secrets())
        logger.debug("已获取新令牌，有效期约 %d 分钟", (self._expires - now) // 60)
