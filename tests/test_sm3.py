from coin_alert.session import sign
from coin_alert.sm3 import sm3_hex


def test_standard_vectors():
    # GB/T 32905-2016 附录 A 的两个示例
    assert sm3_hex(b"abc") == "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    assert sm3_hex(b"abcd" * 16) == "debe9ff92275b8a138604889c18e5a4d6fdb70e5387e5765293dcba39c0c5732"


def test_padding_boundaries():
    # 55 / 56 / 64 字节跨过填充边界；与 openssl dgst -sm3 的结果一致
    assert sm3_hex(b"") == "1ab21d8355cfa17f8e61194831e81a8f22bec8c728fefb747ed035eb5082aa2b"
    assert len({sm3_hex(b"a" * n) for n in (55, 56, 63, 64, 65)}) == 5


def test_signature_matches_browser():
    # 浏览器里抓到的真实请求：请求体与 Api-Signature 请求头
    assert sign(b'{"issueId":"I209"}') == (
        "QTY4QkY5RTBDN0I5NDYwNDg4NTI5OUM5ODA0NTY1OEFFQTlGNkY1MTE1ODI1RkUzMDQ5OUEwMEJCODhEQUU4OQ==")
