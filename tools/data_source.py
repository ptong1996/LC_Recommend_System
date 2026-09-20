# _*_ coding : utf-8 _*_
# @Time : 2026/7/30 14:51
# @Author : pengtong
# @File : data_source
# @Project : finance_recommendation


"""数据源适配器 - 统一数据获取接口.

历史: v1 仅 MockDataSource 一份实现. v2/v3 拆出独立模块:
    - tools.local_data_source  — LocalJSONDataSource (本地 JSON 知识库)
    - tools.online_data        — OnlineDataClient + Router (联网公开数据)
    - tools.hybrid_data_source — HybridDataSource (上面两个的合并)

外部代码建议直接:
    from tools.local_data_source import LocalJSONDataSource
    from tools.hybrid_data_source import HybridDataSource
或者:
    from tools import LocalJSONDataSource, HybridDataSource

下面只保留最基础的接口契约 BaseDataSource 与一份完整的
Mock 实现 (供单元测试使用).
"""
from abc import ABC, abstractmethod
from typing import List, Dict, Optional
from datetime import datetime, timedelta

from models.behavior import BehaviorEvent, BehaviorEventType


class BaseDataSource(ABC):
    """数据源抽象基类."""

    @abstractmethod
    def get_user_profile(self, user_id: str) -> Optional[Dict]:
        pass

    @abstractmethod
    def get_products(self, filters: Optional[Dict] = None) -> List[Dict]:
        pass

    def get_product_by_id(self, product_id: str) -> Optional[Dict]:
        """按 ID 查找产品 — 默认实现走 get_products 全量, 可被子类优化."""
        for p in self.get_products():
            if p.get("product_id") == product_id:
                return p
        return None

    @abstractmethod
    def get_market_context(self) -> Dict:
        pass

    # 行级数据权限的取数入口                                                #
    def find_customers(self, manager_id: Optional[str] = None,
                       keyword: Optional[str] = None) -> List[Dict]:
        """按「归属经理 + 关键字」检索客户 —— **客户数据权限的唯一取数口**.

        为什么要有这个方法
            ``customer`` 表里一直有 ``manager_id``, 但 v0.9.0 之前 API 层是
            "遍历全部客户 ID 再逐条取档案"的写法, **没有任何 manager 维度**,
            于是经理 A 能查到经理 B 名下客户。行级权限必须在**取数**时就生效
            (而不是查完再在应用层筛, 那只是把越权数据搬进了内存)。

        默认实现遍历 ``get_all_user_ids`` + ``get_user_profile``;
        子类应覆盖为更高效的实现 (MySQL 走 ``idx_customer_manager`` 索引)。
        """
        out: List[Dict] = []
        kw = (keyword or "").strip().lower()
        try:
            ids = self.get_all_user_ids()          # type: ignore[attr-defined]
        except AttributeError:
            return out
        for uid in ids:
            p = self.get_user_profile(uid)
            if not p:
                continue
            if manager_id and str(p.get("manager_id") or "") != manager_id:
                continue
            if kw and (kw not in str(p.get("user_id", "")).lower()
                       and kw not in str(p.get("name", "")).lower()):
                continue
            out.append(p)
        return out


class MockDataSource(BaseDataSource):
    """客户档案 + 行为事件 的 Mock 数据源.

    v0.6 职责收窄: **只提供客户与行为数据**.
        产品库已统一交给 tools.local_data_source.LocalJSONDataSource
        (data/products.json, 由 scripts/build_product_library.py 从业务 Excel 生成),
        所以这里不再内置产品, get_products() 返回空列表.
        生产路径上 server.py 会把它当作 HybridDataSource 的 user_behavior_source.
    """

    def __init__(self):
        self._users = self._init_users()
        self._events = self._init_behavior_events()

        # 添加 last_risk_assessment 时间字段, 让 risk_agent 时效校验过
        now = datetime.now()
        for uid, user in self._users.items():
            user.setdefault("last_risk_assessment",
                            (now - timedelta(days=60)).isoformat())

    def get_user_profile(self, user_id: str) -> Optional[Dict]:
        return self._users.get(user_id)

    def get_products(self, filters: Optional[Dict] = None) -> List[Dict]:
        """本数据源不含产品 — 产品请走 LocalJSONDataSource / HybridDataSource."""
        return []

    def get_market_context(self) -> Dict:
        """演示用市场环境 — 只给"趋势/风险偏好"这类可展示的粗粒度信号.

        刻意**不**返回 ``lpr_rate`` / ``cpi``, 也不再返回编造的
        ``recent_events``(曾经塞过一条"央行维持LPR不变"的假政策快讯):
        演示数据源不该伪造宏观数值和政策事件 —— 那类内容一旦被当成事实读进
        报告或话术, 性质就不是"演示"了。要宏观参数请接真实可缓存的数据源。
        """
        return {
            "trend": "neutral",
            "risk_appetite_index": 0.55,
            "recent_events": [],
            "source": "mock",
            "updated_at": datetime.now().isoformat()
        }

    # 行为事件                                                             #
    def get_behavior_events(self, user_id: str,
                            strict: bool = False) -> List[BehaviorEvent]:
        """获取某用户的所有行为事件 — 默认从内置 _events 装载.

        ``strict`` 只有需要区分"取数失败"与"确实没有"的数据源才用得上
        (见 ``MySQLDataSource``); 演示源全在内存, 恒不会失败, 这里只接受
        这个参数以保持接口一致。
        """
        return list(self._events.get(user_id, []))

    def get_all_user_ids(self) -> List[str]:
        return list(self._users.keys())

    def find_customers(self, manager_id: Optional[str] = None,
                       keyword: Optional[str] = None) -> List[Dict]:
        """按归属经理 + 关键字检索 —— 演示数据源也要有一模一样的数据权限语义.

        刻意**不**复用基类的遍历实现: 演示源是全内存字典, 直接过滤更直白,
        也保证"离线演示时的权限行为"与 MySQL 路径一致 (否则演示看着没问题,
        上线换真库才发现漏了)。
        """
        kw = (keyword or "").strip().lower()
        out: List[Dict] = []
        for p in self._users.values():
            if manager_id and str(p.get("manager_id") or "") != manager_id:
                continue
            if kw and (kw not in str(p.get("user_id", "")).lower()
                       and kw not in str(p.get("name", "")).lower()):
                continue
            out.append(dict(p))
        return out

    def _init_behavior_events(self) -> Dict[str, List[BehaviorEvent]]:
        """合成每个客户最近 60 天内的行为事件.

        事件指向的产品 ID 均取自当前产品库 (data/products.json), 否则行为画像
        里的信号会挂不到任何真实产品上.
        """
        now = datetime.now()
        return {
            "U001": [
                # 已持有 (现金管理 + 90 天最短持有)
                BehaviorEvent("U001", BehaviorEventType.HOLD,
                              now - timedelta(days=20), product_id="0900099C93"),
                BehaviorEvent("U001", BehaviorEventType.HOLD,
                              now - timedelta(days=120), product_id="2101DK001B"),
                # 看过更长持有期的固收与混合
                BehaviorEvent("U001", BehaviorEventType.VIEW,
                              now - timedelta(days=3), product_id="2101DP0001"),
                BehaviorEvent("U001", BehaviorEventType.VIEW,
                              now - timedelta(days=4), product_id="2101AL0015"),
                BehaviorEvent("U001", BehaviorEventType.VIEW,
                              now - timedelta(days=10), product_id="2101AL0015"),
                # 比较过"日日升 vs 90天持有"
                BehaviorEvent("U001", BehaviorEventType.COMPARE,
                              now - timedelta(days=2),
                              product_ids=["0900099C93", "2101DK001B"]),
                BehaviorEvent("U001", BehaviorEventType.SEARCH,
                              now - timedelta(days=1), query="稳健 教育金"),
                # 投诉过一次两年定开 (封闭期太长)
                BehaviorEvent("U001", BehaviorEventType.COMPLAINT,
                              now - timedelta(days=40), product_id="2101AL0015"),
            ],
            "U002": [
                BehaviorEvent("U002", BehaviorEventType.HOLD,
                              now - timedelta(days=60), product_id="0900099C93"),
                # 反复看含权益敞口的混合类
                BehaviorEvent("U002", BehaviorEventType.VIEW,
                              now - timedelta(days=2), product_id="2101AL0015"),
                BehaviorEvent("U002", BehaviorEventType.VIEW,
                              now - timedelta(days=3), product_id="2101AL0015"),
                BehaviorEvent("U002", BehaviorEventType.VIEW,
                              now - timedelta(days=8), product_id="2001AL0011"),
                BehaviorEvent("U002", BehaviorEventType.SEARCH,
                              now - timedelta(days=5), query="高收益 混合类 权益"),
                BehaviorEvent("U002", BehaviorEventType.SEARCH,
                              now - timedelta(days=12), query="进取型 资本增值"),
                BehaviorEvent("U002", BehaviorEventType.PURCHASE,
                              now - timedelta(days=30), product_id="2001AL0011"),
            ],
        }

    def _init_users(self) -> Dict[str, Dict]:
        """Mock 客户档案 — 理财经理视角: 客户号 / 姓名 / 风险等级 / 资产 / 持仓.

        v0.5: 系统改为理财经理使用, 客户数量扩到 6 个, 覆盖不同风险等级与人生阶段,
        便于演示"查客户 → 出推荐"的完整展业流程.
        v0.9.0: 补 ``manager_id`` —— U001~U003 归 M001, U004~U006 归 M002,
        与 MySQL 演示库的归属**保持一致**, 这样离线也能演示"经理只看到自己名下
        客户"这条行级权限 (与 tools/auth.py 播种的演示账号 M001/M002 对齐).
        """
        return {
            "U001": {
                "user_id": "U001",
                "name": "张三",
                "age": 35,
                "life_stage": "family_growth",
                "risk_level": "PR2",
                "monthly_income": 25000,
                "total_assets": 500000,
                "investment_goals": ["education_fund", "steady_income"],
                "holding_products": ["0900099C93", "2101DK001B"],
                "manager_id": "M001",
            },
            "U002": {
                "user_id": "U002",
                "name": "李四",
                "age": 28,
                "life_stage": "early_career",
                "risk_level": "PR3",
                "monthly_income": 15000,
                "total_assets": 100000,
                "investment_goals": ["capital_growth"],
                "holding_products": [],
                "manager_id": "M001",
            },
            "U003": {
                "user_id": "U003",
                "name": "王芳",
                "age": 42,
                "life_stage": "family_growth",
                "risk_level": "PR2",
                "monthly_income": 32000,
                "total_assets": 800000,
                "investment_goals": ["retirement_fund", "education_fund"],
                "holding_products": ["1801ZQ0204", "2101DP0001"],
                "manager_id": "M001",
            },
            "U004": {
                "user_id": "U004",
                "name": "陈明",
                "age": 51,
                "life_stage": "pre_retirement",
                "risk_level": "PR2",
                "monthly_income": 40000,
                "total_assets": 1500000,
                "investment_goals": ["retirement_fund", "wealth_preservation"],
                "holding_products": ["1801ZQ0220", "2101DK0001"],
                "manager_id": "M002",
            },
            "U005": {
                "user_id": "U005",
                "name": "赵磊",
                "age": 30,
                "life_stage": "early_career",
                "risk_level": "PR3",
                "monthly_income": 18000,
                "total_assets": 60000,
                "investment_goals": ["capital_growth"],
                "holding_products": ["2101AL0015"],
                "manager_id": "M002",
            },
            "U006": {
                "user_id": "U006",
                "name": "孙倩",
                "age": 26,
                "life_stage": "early_career",
                "risk_level": "PR1",
                "monthly_income": 12000,
                "total_assets": 80000,
                "investment_goals": ["emergency_fund", "steady_income"],
                "holding_products": ["2501HN004A"],
                "manager_id": "M002",
            }
        }
# 产品库已迁出:
#   data/products.json  ← 由 scripts/build_product_library.py 从业务 Excel 生成
#   读取入口            ← tools/local_data_source.LocalJSONDataSource
#   组合读取            ← tools/hybrid_data_source.HybridDataSource
