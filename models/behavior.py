# _*_ coding : utf-8 _*_
"""
用户动态行为信号模块

把用户的浏览 / 持有 / 搜索 / 比较 / 转化等离散事件, 汇总成可推理的结构化
"行为画像" (BehaviorProfile), 再被匹配 / 合规 / 组合 Agent 消费.

设计要点:
    - event 不可变 dataclass, 易于落库 / 序列化
    - signal 由 tracker 计算得出, 是带衰减权重的聚合特征
    - profile 把 signal + 派生偏好 (偏好的产品类型 / 风险区间) 一起给到下游
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional, Any


# 事件定义                                                                    #
class BehaviorEventType(str, Enum):
    VIEW = "view"               # 浏览某个产品
    SEARCH = "search"           # 发起一次搜索 query
    COMPARE = "compare"         # 比较两个产品
    HOLD = "hold"               # 已持有某产品
    PURCHASE = "purchase"       # 成交
    COMPLAINT = "complaint"     # 投诉 (强负向信号)
    INCOME_UPDATE = "income_update"  # 用户更新了收入/资产 (静态更新, 不衰减)


# 每个事件类型的"权重" - 影响聚合
# 浏览 1, 比较 2, 持仓 5 (持续信号), 购买 4, 投诉 -3
EVENT_WEIGHT: Dict[BehaviorEventType, float] = {
    BehaviorEventType.VIEW:           1.0,
    BehaviorEventType.SEARCH:         0.5,
    BehaviorEventType.COMPARE:        2.0,
    BehaviorEventType.HOLD:           5.0,
    BehaviorEventType.PURCHASE:       4.0,
    BehaviorEventType.COMPLAINT:     -3.0,
    BehaviorEventType.INCOME_UPDATE:   0.0,   # 不计入兴趣
}


@dataclass
class BehaviorEvent:
    """单条用户行为事件 (不可变)."""
    user_id: str
    event_type: BehaviorEventType
    timestamp: datetime
    product_id: Optional[str] = None       # 关联产品 (VIEW/HOLD/COMPARE 等)
    product_ids: Optional[List[str]] = None # COMPARE/CART 等关联多个
    query: Optional[str] = None           # SEARCH 的 query
    payload: Dict[str, Any] = field(default_factory=dict)

    def weight(self) -> float:
        return EVENT_WEIGHT.get(self.event_type, 0.0)


# 信号与画像                                                                  #
@dataclass
class BehaviorSignal:
    """对单一产品的兴趣度信号."""
    product_id: str
    score: float            # >0 兴趣, <0 厌恶
    recency_days: float     # 距今最近的一次交互
    interactions: int       # 累计交互次数

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class BehaviorProfile:
    """用户行为画像 — 由 Tracker 聚合事件后产出, 供下游 Agent 使用."""
    user_id: str
    hot_concepts: List[str]                 # 关注过的概念 (投资目标)
    product_signals: Dict[str, BehaviorSignal]  # 产品粒度
    risk_tilt: float = 0.0                  # [-1, 1], 越正越激进
    recent_searches: List[str] = field(default_factory=list)
    complaint_products: List[str] = field(default_factory=list)
    last_active_at: Optional[datetime] = None
    total_events: int = 0

    # -------------------- 派生属性 -------------------- #
    def interested_product_ids(self, top_n: int = 5,
                               min_score: float = 1.5) -> List[str]:
        """取兴趣度 Top-N 产品 id (用于个性化召回)."""
        ranked = sorted(
            self.product_signals.values(),
            key=lambda s: s.score, reverse=True,
        )
        out = [s.product_id for s in ranked if s.score >= min_score]
        return out[:top_n]

    def is_negative_on(self, product_id: str) -> bool:
        return product_id in self.complaint_products

    def to_dict(self) -> Dict[str, Any]:
        return {
            "user_id":       self.user_id,
            "hot_concepts":  self.hot_concepts,
            "product_signals": {
                pid: s.to_dict() for pid, s in self.product_signals.items()
            },
            "risk_tilt":     self.risk_tilt,
            "recent_searches": self.recent_searches,
            "complaint_products": self.complaint_products,
            "last_active_at": (
                self.last_active_at.isoformat() if self.last_active_at else None
            ),
            "total_events":  self.total_events,
        }


# 信号 Tracker                                                                #
class BehaviorTracker:
    """把事件流聚合成 BehaviorProfile.

    衰减模型:  half_life 天数衰减一半, 默认 14 天.
    真实场景可换成更复杂的 (贝叶斯 / time decay Bayesian);
    这里用指数衰减保持轻量.
    """

    def __init__(self, half_life_days: float = 14.0,
                 negative_threshold: float = -2.0):
        self.half_life_days = half_life_days
        self.negative_threshold = negative_threshold
        # user_id -> list[event]
        self._buffer: Dict[str, List[BehaviorEvent]] = defaultdict(list)
        # user_id -> {事件指纹} —— 去重用, 见 record_batch 的说明
        self._seen: Dict[str, set] = defaultdict(set)

    # 写入                                                                #
    @staticmethod
    def _fingerprint(event: BehaviorEvent) -> tuple:
        """事件的业务指纹 —— 同指纹视为同一条事件, 不重复累加."""
        return (
            event.event_type,
            event.timestamp,
            event.product_id,
            tuple(event.product_ids or ()),
            event.query,
            tuple(sorted((str(k), str(v)) for k, v in event.payload.items())),
        )

    def record(self, event: BehaviorEvent) -> bool:
        """记录一条事件. 同指纹的事件已存在则忽略, 返回 False."""
        fp = self._fingerprint(event)
        bucket = self._seen[event.user_id]
        if fp in bucket:
            return False
        bucket.add(fp)
        self._buffer[event.user_id].append(event)
        return True

    def record_batch(self, events: List[BehaviorEvent]) -> int:
        """批量记录 (幂等) → 返回真正新增的事件数.

        幂等是硬要求: 调用方 (``orchestrator._load_behavior_profile`` /
        ``api/routes`` 的 behavior 与 kg 两个端点) 每次都把数据源的**全量**事件喂进来,
        而缓冲原先只增不减 —— 同一批事件被反复累加. 实测同一批 2 条事件喂 5 次:
        产品兴趣分 0.952 → 1.903 → 2.855 → 4.758, ``total_events`` 2 → 10.
        后果是服务跑得越久推荐越偏行为通道, 同一客户同一 query 的结果不可复现.
        """
        return sum(1 for e in events if self.record(e))

    def reset(self, user_id: Optional[str] = None) -> None:
        """清空事件缓冲 (指定用户或全部)."""
        if user_id is None:
            self._buffer.clear()
            self._seen.clear()
            return
        self._buffer.pop(user_id, None)
        self._seen.pop(user_id, None)

    # 聚合                                                                #
    def profile_for(self, user_id: str,
                    now: Optional[datetime] = None) -> BehaviorProfile:
        events = self._buffer.get(user_id, [])
        now = now or datetime.now()

        # --- product 维度 ---
        product_score: Dict[str, float] = defaultdict(float)
        product_last:  Dict[str, datetime] = {}
        product_count: Dict[str, int] = defaultdict(int)
        complaints:    List[str] = []
        searches:      List[str] = []
        concept_counter: Counter = Counter()
        risk_acc: float = 0.0          # 加权求和, 最后归一化
        risk_w:   float = 0.0
        last_active: Optional[datetime] = None

        for e in events:
            age_days = max(0.0, (now - e.timestamp).total_seconds() / 86400.0)
            decay = math.pow(0.5, age_days / max(self.half_life_days, 0.1))
            w = e.weight() * decay
            if w == 0:
                continue

            # 记录事件时间
            if last_active is None or e.timestamp > last_active:
                last_active = e.timestamp

            # product 维度聚合
            pids = []
            if e.product_id:
                pids.append(e.product_id)
            if e.product_ids:
                pids.extend(e.product_ids)
            # 把单事件权重按产品数均分
            per_pid_weight = w / max(len(pids), 1) if pids else 0.0
            for pid in pids:
                product_score[pid] += per_pid_weight
                product_count[pid] += 1
                if pid not in product_last or e.timestamp > product_last[pid]:
                    product_last[pid] = e.timestamp

            # 风险倾向事件 (e.g. 用户频繁搜索 "高收益" / "股票型")
            # 注: 关键词集合跟 tools/llm_client.py _INTENT_BUCKETS 保持一致
            #     否则同一 query 走 intent 和 behavior 会得出不同信号.
            if e.event_type == BehaviorEventType.SEARCH and e.query:
                searches.append(e.query)
                if any(k in e.query for k in ("高收益", "翻倍", "激进", "成长", "股票基金",
                                              "股票型", "权益")):
                    risk_acc += w; risk_w += abs(w)
                if any(k in e.query for k in ("保本", "安全", "不能亏", "稳定", "保守",
                                              "稳健", "存款")):
                    risk_acc -= w; risk_w += abs(w)

            # 投诉
            if e.event_type == BehaviorEventType.COMPLAINT and e.product_id:
                complaints.append(e.product_id)

        # === 派生概念 (从历史搜索中提取) ===
        concept_counter.update(
            [self._extract_concept(s) for s in searches if self._extract_concept(s)]
        )

        # === 组装 signal ===
        signals: Dict[str, BehaviorSignal] = {}
        for pid, score in product_score.items():
            recency = (now - product_last[pid]).total_seconds() / 86400.0
            signals[pid] = BehaviorSignal(
                product_id=pid,
                score=round(score, 3),
                recency_days=round(recency, 1),
                interactions=product_count[pid],
            )

        risk_tilt = (risk_acc / risk_w) if risk_w else 0.0

        return BehaviorProfile(
            user_id=user_id,
            hot_concepts=[c for c, _ in concept_counter.most_common(5)],
            product_signals=signals,
            risk_tilt=round(risk_tilt, 3),
            recent_searches=searches[-5:],
            complaint_products=list(set(complaints)),
            last_active_at=last_active,
            total_events=len(events),
        )

    # 工具                                                                #
    @staticmethod
    def _extract_concept(query: str) -> Optional[str]:
        """把 search query 映射到一个抽象概念 (投资目标).

        命名必须跟 agents/intent_agent.py SYSTEM_PROMPT 中合法 investment_goal 一致 —
        否则 hot_concepts 在 KG / graph_recall 里就对应不上 concept 节点.
        """
        mapping = {
            "教育":  "education_fund",
            "孩子":  "education_fund",
            "学费":  "education_fund",
            "养老":  "retirement_fund",
            "退休":  "retirement_fund",
            "买房":  "house_fund",
            "首付":  "house_fund",
            "结婚":  "marriage_fund",
            "换车":  "big_purchase",
            "应急":  "emergency_fund",
            "备用金":"emergency_fund",
            "活期":  "emergency_fund",
            "高收益":"capital_growth",
            "激进":  "capital_growth",
            "成长":  "capital_growth",
            "权益":  "capital_growth",
            "保本":  "wealth_preservation",
            "保守":  "wealth_preservation",
            "稳定":  "wealth_preservation",
            "安全":  "wealth_preservation",
            "稳健":  "steady_income",
            "收入":  "steady_income",
            "分红":  "steady_income",
            "利息":  "steady_income",
            "债":    "steady_income",
        }
        for k, v in mapping.items():
            if k in query:
                return v
        return None
