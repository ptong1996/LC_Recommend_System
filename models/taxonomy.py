# _*_ coding : utf-8 _*_
"""业务词表 — 意图枚举 ↔ 中文标签.

放在一处, 避免"后端一处英文枚举 / 前端一处中文映射 / 检索文本又一套"的命名分裂
(历史上这类分裂直接导致过图谱召回静默漏召).

前端 web/app.js 里的 *_LABEL 常量与此表保持一致; 改动时两边同步.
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

# 产品分类 (监管口径: 按权益类与商品类资产占比划分)
PRODUCT_TYPE_CN: Dict[str, str] = {
    "cash_management": "现金管理类",
    "fixed_income":    "固定收益类",
    "mixed":           "混合类",
    "equity":          "权益类",
}

# 开放方式
OPEN_TYPE_CN: Dict[str, str] = {
    "每日开放":   "每日开放",
    "最短持有期": "最短持有期",
    "定期开放":   "定期开放",
    "投资周期":   "投资周期",
}

# 人生阶段
LIFE_STAGE_CN: Dict[str, str] = {
    "early_career":   "事业起步期",
    "family_growth":  "家庭成长期",
    "pre_retirement": "退休准备期",
    "retirement":     "退休期",
}
