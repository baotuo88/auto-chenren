from __future__ import annotations

from mail_parser import extract_material_code


DEFAULT_PATTERN = r"物料代码[：:]\s*([A-Z0-9\-]+)"


def test_extract_matches_chinese_colon():
    text = "标题: 需要承认\n物料代码：WH-A029-CN234\n请及时处理"
    assert extract_material_code(text, DEFAULT_PATTERN) == "WH-A029-CN234"


def test_extract_matches_ascii_colon_with_spaces():
    text = "物料代码:   WH-A020-CN123 "
    assert extract_material_code(text, DEFAULT_PATTERN) == "WH-A020-CN123"


def test_extract_fallback_when_primary_regex_misses():
    # 邮件里没有"物料代码:",走兜底料号形态
    text = "以下料号 WH-A029-CN234 需要承认,请尽快处理"
    assert extract_material_code(text, DEFAULT_PATTERN) == "WH-A029-CN234"


def test_extract_returns_none_when_no_match():
    assert extract_material_code("你好世界", DEFAULT_PATTERN) is None


def test_extract_case_insensitive_on_primary():
    # 主正则带 IGNORECASE,小写也能命中(实际下游会 .upper() 归一)
    text = "物料代码: wh-a020-cn123"
    assert extract_material_code(text, DEFAULT_PATTERN) == "wh-a020-cn123"


def test_extract_prefers_first_match_when_multiple_codes():
    text = "物料代码: WH-A029-CN234\n还有另一个 WH-B001-CN999"
    assert extract_material_code(text, DEFAULT_PATTERN) == "WH-A029-CN234"
