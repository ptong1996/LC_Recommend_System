# _*_ coding : utf-8 _*_
"""风险等级归一化工具 — 全系统统一的等级口径.

背景 (v0.6):
    产品库来自业务《开放式产品业绩表现统计》, 风险等级用的是**监管口径** PR1~PR5
    (PR = Principal-protected Risk, 理财公司产品风险等级);
    而系统早期的 Mock 用户画像 / 单测里残留了 R1~R5 的旧写法.

    两边混用会让 "用户等级 >= 产品等级" 这类合规判断静默失效, 所以这里做一处收敛:
    所有比较都先过 `risk_num()` 转成 1~5 的整数, 展示统一用 PRn.

用法:
    from models.risk_level import risk_num, canon, NUM_LEVEL

    risk_num("PR2")            # 2
    risk_num("R3")             # 3   (旧写法兼容)
    canon("r2")                # "PR2"
    NUM_LEVEL[3]               # "PR3"
"""
from __future__ import annotations

import re
from typing import Optional

# 所有被接受的写法 → 1..5
RISK_LEVEL_NUM = {
    "PR1": 1, "PR2": 2, "PR3": 3, "PR4": 4, "PR5": 5,
    # 旧写法 (R1~R5) — 保留兼容, 避免历史数据/单测直接报错
    "R1": 1, "R2": 2, "R3": 3, "R4": 4, "R5": 5,
    # 数字型
    "1": 1, "2": 2, "3": 3, "4": 4, "5": 5,
}

# 1..5 → 规范展示名
NUM_LEVEL = {1: "PR1", 2: "PR2", 3: "PR3", 4: "PR4", 5: "PR5"}

# 缺字段时的兜底档位 —— **必须是最严档**
#
# 原先这里是 2 (稳健型): 未做风险测评 / 画像缺 risk_level 的客户被当作 PR2,
# 可买 PR1+PR2 产品 (库内 PR2 有 101 只)。但"不知道客户能承受多少风险"这件事,
# 只能推出"最多按最低档对待", 不能推出"他可以承受中等风险"。
# 反过来兜底(取最严)最多让客户少看到几款产品, 方向是安全的。
DEFAULT_LEVEL = 1

# 等级 → 中文名 (前端展示/话术)
LEVEL_LABEL = {
    1: "谨慎型",
    2: "稳健型",
    3: "平衡型",
    4: "进取型",
    5: "激进型",
}


def risk_num(level: Optional[str], default: int = DEFAULT_LEVEL) -> int:
    """任意写法 → 1..5 整数. 无法识别时返回 default."""
    if level is None:
        return default
    if isinstance(level, (int, float)):
        n = int(level)
        return n if 1 <= n <= 5 else default
    key = str(level).strip().upper().replace(" ", "")
    if key in RISK_LEVEL_NUM:
        return RISK_LEVEL_NUM[key]
    digits = re.sub(r"\D", "", key)
    if digits:
        n = int(digits[0])
        return n if 1 <= n <= 5 else default
    return default


def canon(level: Optional[str], default: int = DEFAULT_LEVEL) -> str:
    """任意写法 → 规范展示名 "PRn"."""
    return NUM_LEVEL[risk_num(level, default)]


def level_label(level: Optional[str]) -> str:
    """任意写法 → 中文风险类型名 (谨慎型/稳健型/...)."""
    return LEVEL_LABEL[risk_num(level)]


def allowed_levels(user_level: Optional[str]) -> list:
    """用户等级以内的所有等级档位 (1..user_num) — 合规过滤用."""
    return list(range(1, risk_num(user_level) + 1))


def is_within(user_level: Optional[str], product_level: Optional[str]) -> bool:
    """产品风险等级是否在用户可承受范围内."""
    return risk_num(product_level) <= risk_num(user_level)
