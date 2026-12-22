"""测试用的响应构造器：按农行接口的 JSON 外壳拼出正文。"""
import json


def envelope(key, result, inner_status="SUCCESS", resp_code="0000"):
    return json.dumps({"status": "200", "returnMsg": "请求成功",
                       "result": {"respCode": resp_code, "respMessage": "交易成功" if resp_code == "0000" else "系统繁忙",
                                  key: {"status": inner_status, "result": result}}}, ensure_ascii=False)


def orgs(*items):
    """items: (code, "名称 余量") 或 (code, 名称, enabled)。"""
    return 200, envelope("orgs", [{"orgCode": i[0], "orgName": i[1], "enabled": i[2] if len(i) > 2 else "1"}
                                  for i in items])


def products(*pairs):
    return 200, envelope("orgProducts", [{"product": p, "quota": q} for p, q in pairs])


AUTH_FAILED = (200, json.dumps({"status": "FPTBE9401", "returnMsg": "认证失败", "result": None}, ensure_ascii=False))
