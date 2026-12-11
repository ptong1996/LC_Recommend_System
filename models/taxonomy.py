# _*_ coding : utf-8 _*_
"""业务词表 — 意图枚举 ↔ 中文标签
"""
from __future__ import annotations

from typing import Dict

# 投资目标 (与 agents/intent_agent.py SYSTEM_PROMPT 的合法值一一对应)
GOAL_CN: Dict[str, str] = {
    "wealth_preservation": "本金保护",
    "steady_income":       "稳健收益",
    "capital_growth":      "资本增值",
    "education_fund":      "教育储备",
    "retirement_fund":     "养老规划",
    "emergency_fund":      "应急资金",
}

# 风险偏好 (客户自述口径)
RISK_PREF_CN: Dict[str, str] = {
    "conservative": "保守型 本金安全 低波动 不愿承受亏损",
    "moderate":     "稳健型 中等风险 稳健增值",
    "aggressive":   "进取型 追求较高收益 可承受较大波动",
}

# 投资期限
HORIZON_CN: Dict[str, str] = {
    "short":  "短期 一年以内",
    "medium": "中期 一到三年",
    "long":   "长期 三年以上",
}

# 流动性需求
LIQUIDITY_CN: Dict[str, str] = {
    "high":   "高流动性 随时可取 应急备用",
    "medium": "中等流动性 可接受短期锁定",
    "low":    "低流动性 可长期锁定",
}

# 产品分类
#
# **口径变更 (2026-12-10)**: 由"按资产占比推断"改为"按**开放方式**归属"。
# 业务上真正能算现金管理类的, 只有 cash_product 表里那 4 只 (CASH_KSJ / CASH_KXB /
# CASH_SXB / CASH_TTY)。产品库 (products.json) 里的产品**一律不是**现金管理类 ——
# 原来的推导规则会把"每日开放 + PR1 + 权益占比 0"的固收产品也算成现金管理类,
# 772 款产品里有 72 款被这样误分类。
#
# 现行规则 (按开放方式):
#   · 空白                  → 非现金类（单独一类，不细分资产占比）
#   · 灵活申赎              → 非现金类
#   · 每日开放 / 最短持有期   → 定期开放类
#   · 投资周期               → 周期类
#   · 其余 (定期开放/其他)    → 定期开放类
PRODUCT_TYPE_CN: Dict[str, str] = {
    "cash_management":   "现金管理类",
    "non_cash":          "非现金类",
    "regular_open_type": "定期开放类",
    "period_type":       "周期类",
    "fixed_income":      "固定收益类",
    "mixed":             "混合类",
    "equity":            "权益类",
}

#: 按**开放方式**归属的类别 —— 这几类直接由 open_type 决定, 不再看资产占比
#:
#: 命名注意: 这里用 ``regular_open_type`` / ``period_type`` 而不是
#: ``regular_open`` / ``period`` —— 知识图谱 (tools/kg_builder.py) 里已有
#: 同名**概念键** ``regular_open``（含义是 open_type == '定期开放' 的产品标签），
#: 两者语义不同。共用名字会让"产品类别"和"图谱概念"在日志/调试时无法区分。
OPEN_TYPE_TO_PRODUCT_TYPE: Dict[str, str] = {
    "灵活申赎":   "non_cash",
    "每日开放":   "regular_open_type",
    "最短持有期": "regular_open_type",
    "投资周期":   "period_type",
    "定期开放":   "regular_open_type",
    "其他":       "regular_open_type",
}


def is_cash_product(p: Dict) -> bool:
    """这只产品是不是**真·现金管理类**。

    判据两条, 任一成立即可:
      · ``product_type == "cash_management"`` —— 来自 cash_product 表
        （tools/cash_product_source.py 显式这么标）
      · ``is_cash_product is True`` —— 现金源记录带的字段

    **产品库（products.json）里的 777 款产品没有一款命中。** 分类规则改成按
    开放方式归属后, ``classify_product`` 不再产出 cash_management, 所以
    产品库里这一项恒为 False —— 这正是业务要的边界。

    为什么要一个共享函数: 原来有 4 处各写一遍
    ``p.get("product_type") == "cash_management"``, 口径一改就得全改;
    漏一处就会出现"这个页面说是现金类、那个页面说不是"。
    """
    if not isinstance(p, dict):
        return False
    return p.get("product_type") == "cash_management" or bool(p.get("is_cash_product"))
