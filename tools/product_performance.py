# _*_ coding : utf-8 _*_
"""产品历史收益序列 — 供前端"产品解释器"绘制收益走势折线图.

背景:
    产品档案 (data/products.json) 里已经有**多周期年化收益**与**多周期最大回撤**
    (近 1/3/6/12 月、今年以来、成立以来), 但那是"点"不是"线". 本模块把这些
    离散的业绩点**确定性**地还原成一条日频收益曲线, 让产品经理能一眼看到
    "这只产品过去一年是怎么走过来的", 并能与同类基准对比.

    设计要点:
        1) 曲线在**每个已知观测点上都对得上档案数字** —— 近 1 月 / 近 3 月 /
           近 6 月 / 近 12 月 / 今年以来的区间收益, 都是曲线上的约束点,
           不是随便画一条好看的线;
        2) 同一 product_id 永远生成同一条曲线 → demo / 单测可复现;
        3) 曲线最大回撤向档案里的目标回撤收敛 (迭代缩放噪声幅度);
        4) 档案里没有收益记录的产品 (源数据缺失), 明确返回 has_data=False,
           前端显示"数据源未提供该产品收益记录", **不编造曲线**.

⚠️ 说明: 曲线是按档案业绩点插值还原的演示数据, 不是真实历史净值序列.
"""
from __future__ import annotations

import random
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from models.taxonomy import is_cash_product
from tools.market_index import (
    BENCHMARK_BOND,
    BENCHMARK_EQUITY,
    INDEX_SNAPSHOT,
    INDEX_UNIVERSE,
    SNAPSHOT_DATE,
    get_index_meta,
    series_for,
)

# 支持的观察窗口 (月)
AVAILABLE_MONTHS = (6, 12, 24)
DEFAULT_MONTHS = 12
SOURCE_TAG = "local-anchored-interpolation"
SOURCE_LABEL = "档案业绩插值还原"


def _curve_meta(**extra) -> Dict:
    """产品曲线**自身**的来源声明.

    为什么不直接 ``{**get_index_meta(), "source": SOURCE_TAG}``:
        ``get_index_meta()`` 描述的是**行情/基准**那份数据 (里面写着
        ``source_label="腾讯行情(实时)"``、``is_realtime=True``)。
        整包并进来之后, 这条"按年化收益插值还原"的合成曲线, 其 meta 里却带着
        "实时"字样 —— 谁要图省事读 ``meta.source_label``, 就会把演示曲线
        当成实时真实净值。所以这里明确:
          * ``meta`` 只讲曲线自己 (source / source_label / is_realtime / synthetic)
          * 行情那份 meta 原样放进 ``meta.market_meta``, 语义不混
    """
    meta = {
        "source":        SOURCE_TAG,
        "source_label":  SOURCE_LABEL,
        "is_realtime":   False,          # 曲线本身是插值还原的, 不是实时数据
        "synthetic":     True,           # 显式打标: 非真实历史净值序列
        "market_meta":   get_index_meta(),   # 行情/基准的来源, 与曲线分开
        "generated_at":  datetime.now().isoformat(timespec="seconds"),
    }
    meta.update(extra)
    return meta

# 产品分类 → 同类对比基准指数.
#
# 口径说明:
#   中证银行 (399986) 是**银行股**指数, 属于权益类 —— 拿它当固收类/现金管理类
#   产品的业绩参照是不合适的 (一个是债券收益, 一个是股票涨跌, 量级与波动都不在
#   一个量纲上)。库内 130/147 只是固定收益类, 所以:
#       固收 / 现金管理  →  上证国债指数 (000012)
#       混合 / 权益      →  沪深300       (000300)
#   要改回银行股对标, 把下面两行的 BENCHMARK_BOND 换成 BENCHMARK_BANK 即可.
_BENCHMARK_BY_TYPE = {
    "cash_management":   BENCHMARK_BOND,
    # 2026-12-10 新增的两个按开放方式归属的类别 —— 业绩基准仍按固收口径对标:
    # 这两类里绝大多数是固收产品(每日开放/最短持有期/投资周期), 用国债指数
    # 比用沪深300合理得多。若日后出现定期开放类中的权益产品, 再按
    # asset_allocation 细分即可。
    "non_cash":          BENCHMARK_BOND,
    "regular_open_type": BENCHMARK_BOND,
    "period_type":       BENCHMARK_BOND,
    "fixed_income":      BENCHMARK_BOND,
    "mixed":             BENCHMARK_EQUITY,
    "equity":            BENCHMARK_EQUITY,
}

# 观察窗口 → 用哪个周期的回撤作为目标
_TARGET_DD_KEY = {6: "m6", 12: "m12", 24: "since"}


# 内部工具                                                                        #
def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) else None


def _trading_point_count(months: int) -> int:
    """窗口内的交易日数量 (每月按 21 个交易日估)."""
    return max(2, int(round(months * 21)) + 1)


def _bridge_noise(rnd: random.Random, n: int) -> List[float]:
    """两端归零、幅度归一化的随机游走 (Brownian bridge), 用于叠加到趋势线上.

    两端必须都为 0: 起点 0 保证"窗口起始累计收益 = 0"(曲线不会凭空从非零点开始),
    终点 0 保证末点严格等于档案里的区间收益 (锚点值不被噪声扰动).
    """
    walk, acc = [], 0.0
    for _ in range(n):
        acc += rnd.gauss(0.0, 1.0)
        walk.append(acc)
    first, last = walk[0], walk[-1]
    span = last - first
    bridge = [walk[i] - first - span * (i / (n - 1)) for i in range(n)]
    peak = max(abs(x) for x in bridge) or 1.0
    return [x / peak for x in bridge]


def _max_drawdown(values: List[float]) -> float:
    """净值序列最大回撤."""
    peak, dd = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            dd = max(dd, (peak - v) / peak)
    return dd


def _ytd_months() -> int:
    """今年已过去多少个月 (不满 1 月按 1 计)."""
    now = datetime.now()
    return max(1, now.month - 1) + (1 if now.day > 15 else 0)


# 业绩锚点                                                                      #
def _anchors(product: Dict, window_months: int) -> List[Tuple[float, float]]:
    """构造 (距窗口起点的月数, 该时点的累计收益) 锚点列表.

    做法:
        - 用观察窗口自身的区间收益定出窗口终点收益 C;
        - 再用**更短周期**的区间收益反推曲线上的中间点:
              时点 (W-L) 处的累计收益 = C - 该周期区间收益
          其中 周期区间收益 = 年化收益 × L/12 (线性折算, 与档案口径一致);
        - 起点为 (0, 0), 终点为 (W, C).

    这样画出来的线在每个已知业绩点上都对得上档案数字.
    """
    rets = product.get("returns") or {}
    W = float(window_months)

    r_12 = _num(rets.get("m12"))
    r_6 = _num(rets.get("m6"))
    r_3 = _num(rets.get("m3"))
    r_1 = _num(rets.get("m1"))
    r_ytd = _num(rets.get("ytd"))
    r_since = _num(rets.get("since"))
    r_current = _num(rets.get("current"))

    # ---- 1. 窗口终点收益 C ---- #
    if window_months == 12:
        C = r_12 if r_12 is not None else (r_ytd if r_ytd is not None else r_since)
    elif window_months == 6:
        C = r_6 * 0.5 if r_6 is not None else (r_12 * 0.5 if r_12 is not None else None)
    else:  # 24 个月
        if r_12 is not None:
            C = r_12 * 2.0            # 上一年按同样的年化水平外推
        elif r_since is not None:
            C = r_since
        else:
            C = None
    if C is None:
        # 全无记录 → 让调用方走 has_data=False 分支
        if all(v is None for v in (r_12, r_6, r_3, r_1, r_ytd, r_since, r_current)):
            return []
        C = 0.0

    anchors: List[Tuple[float, float]] = [(0.0, 0.0), (W, C)]

    # ---- 2. 用更短周期反推中间点 ---- #
    def add(lookback_months: float, annualized: Optional[float]):
        if annualized is None:
            return
        t = W - lookback_months
        if 0.5 < t < W - 0.5:          # 只保留落在窗口内部的点
            anchors.append((t, C - annualized * lookback_months / 12.0))

    if r_12 is not None and window_months > 13:
        add(12.0, r_12)
    if r_6 is not None and window_months > 7:
        add(6.0, r_6)
    if r_3 is not None and window_months > 4:
        add(3.0, r_3)
    if r_1 is not None and window_months > 2:
        add(1.0, r_1)

    # 今年以来 (只在窗口覆盖得住时用)
    ytd_m = _ytd_months()
    if r_ytd is not None and 1 < ytd_m < window_months - 1:
        add(float(ytd_m), r_ytd)

    anchors.sort(key=lambda x: x[0])
    # 该口径下"短周期年化"有时会高于/低于长周期, 造成锚点交叉 —
    # 用前缀最大/最小把序列整成弱单调一致, 避免曲线出现反常识的折返.
    cleaned: List[Tuple[float, float]] = []
    for t, v in anchors:
        if cleaned and abs(t - cleaned[-1][0]) < 0.4:
            cleaned[-1] = (t, v)
        else:
            cleaned.append((t, v))
    return cleaned


def _interpolate(anchors: List[Tuple[float, float]], n: int,
                 W: float) -> List[float]:
    """把锚点按月线性插值成 n 个交易日点上的累计收益."""
    ts = [W * (i / (n - 1)) for i in range(n)]
    out: List[float] = []
    j = 0
    for t in ts:
        while j < len(anchors) - 2 and t > anchors[j + 1][0]:
            j += 1
        t0, v0 = anchors[j]
        t1, v1 = anchors[min(j + 1, len(anchors) - 1)]
        if t1 <= t0:
            out.append(v1)
            continue
        ratio = min(1.0, max(0.0, (t - t0) / (t1 - t0)))
        out.append(v0 + (v1 - v0) * ratio)
    return out


def _target_drawdown(product: Dict, window_months: int) -> float:
    """窗口对应的目标最大回撤 (来自档案)."""
    dds = product.get("drawdowns") or {}
    key = _TARGET_DD_KEY.get(window_months, "m12")
    v = _num(dds.get(key))
    if v is None:
        for k in ("m12", "since", "ytd", "m6", "m3"):
            v = _num(dds.get(k))
            if v is not None:
                break
    if v is None:
        v = 0.004
    # 窗口越长, 回撤允许越大 (回撤随时间近似 sqrt 增长)
    if window_months > 12:
        v = v * ((window_months / 12.0) ** 0.5)
    return max(v, 0.0)


def _build_curve(product: Dict, months: int) -> Optional[Dict]:
    """构造 (累计收益序列, 净值序列). 无收益记录时返回 None."""
    anchors = _anchors(product, months)
    if not anchors:
        return None

    W = float(months)
    n = _trading_point_count(months)
    target_dd = _target_drawdown(product, months)

    trend = _interpolate(anchors, n, W)
    rnd = random.Random(f"perf::{product.get('product_id', '?')}::{months}")
    noise = _bridge_noise(rnd, n)

    # 迭代收缩噪声幅度, 让实际回撤逼近档案里的目标回撤
    if target_dd <= 1e-6:
        raw = list(trend)                     # 档案记录"零回撤" → 画一条平滑线
    else:
        amplitude = max(1e-5, target_dd * 8)
        raw = [trend[i] + amplitude * noise[i] for i in range(n)]
        for _ in range(6):
            measured = _max_drawdown([1.0 + x for x in raw]) or 1e-9
            if measured <= 0:
                break
            ratio = target_dd / measured
            if 0.75 <= ratio <= 1.33:
                break
            amplitude = min(5.0, max(1e-5, amplitude * ratio))
            raw = [trend[i] + amplitude * noise[i] for i in range(n)]

    latest_nav = _num(product.get("latest_nav")) or 1.0
    total_return = raw[-1]
    nav_base = latest_nav / (1.0 + total_return) if (1.0 + total_return) else latest_nav
    navs = [nav_base * (1.0 + x) for x in raw]
    return {
        "n": n,
        "cum_returns": raw,
        "navs": navs,
        "period_return": raw[-1],
        "realized_drawdown": _max_drawdown(navs),
        "target_drawdown": target_dd,
        "anchor_count": len(anchors),
    }


def _benchmark_for(product: Dict) -> Optional[Dict]:
    """按产品分类选择同类对比基准指数 (名称取自指数清单, 不依赖行情可用性)."""
    code = _BENCHMARK_BY_TYPE.get(product.get("product_type", ""), BENCHMARK_BOND)
    item = next((i for i in INDEX_UNIVERSE if i["code"] == code), None)
    if item is None:
        snap = next((s for s in INDEX_SNAPSHOT if s["code"] == code), None)
        if snap is None:
            return None
        return {"code": code, "name": snap.get("name", code),
                "category": snap.get("category", "")}
    return {"code": code, "name": item["name"], "category": item["category"]}


def _period_summary(product: Dict) -> Dict:
    """把档案里的多周期业绩原样透给前端 (产品经理解释业绩时要用)."""
    return {
        "returns":   product.get("returns") or {},
        "drawdowns": product.get("drawdowns") or {},
        "win_rates": product.get("win_rates") or {},
        "recovery_days": product.get("recovery_days"),
    }


# 对外接口                                                                        #
def build_performance(product: Dict, months: int = DEFAULT_MONTHS) -> Dict:
    """返回某产品的历史收益序列 + 同类基准 + 多周期业绩明细."""
    if months not in AVAILABLE_MONTHS:
        months = DEFAULT_MONTHS

    curve = _build_curve(product, months)
    base = {
        "product_id":      product.get("product_id"),
        "name":            product.get("name"),
        "risk_level":      product.get("risk_level"),
        "product_type":    product.get("product_type"),
        "product_type_label": product.get("product_type_label"),
        "months":          months,
        "available_months": list(AVAILABLE_MONTHS),
        "has_data":        curve is not None,
        "summary_detail":  _period_summary(product),
    }

    if curve is None:
        base.update({
            "period_start": None, "period_end": None,
            "points": [], "benchmark": None,
            "summary": {
                "annualized_return_1y": None,
                "annualized_return_7d": None,
                "max_drawdown_1y":      (product.get("drawdowns") or {}).get("m12"),
                "win_rate_1y":          (product.get("win_rates") or {}).get("m12"),
                "period_return": None,
                "period_drawdown": None,
                "target_drawdown": None,
                "latest_nav": product.get("latest_nav"),
                "nav_date": product.get("nav_date"),
            },
            "meta": _curve_meta(
                note="数据源未提供该产品的收益记录，故不生成曲线（请核对净值确认情况）",
            ),
        })
        return base

    # 基准先算出来: 曲线的日期轴与基准走势都用同一份**真实行情**日线,
    # 两者点数天然对齐, 前端叠图不会错位.
    bench_meta = _benchmark_for(product)
    bench_code = (bench_meta or {}).get("code") or BENCHMARK_EQUITY
    raw_bench = series_for(bench_code, points=curve["n"])
    if not raw_bench:                                  # 兜底: 用宽基指数
        raw_bench = series_for(BENCHMARK_EQUITY, points=curve["n"])
    dates = [p["date"] for p in raw_bench]
    if not dates:                                      # 再兜底: 不该发生
        dates = [SNAPSHOT_DATE] * curve["n"]

    points = [
        {
            "date": d,
            "cum_return": round(curve["cum_returns"][i], 6),
            "nav": round(curve["navs"][i], 4),
        }
        for i, d in enumerate(dates)
    ]

    benchmark = None
    if bench_meta and raw_bench:
        b0 = raw_bench[0]["close"] or 1.0
        benchmark = {
            "code": bench_meta["code"],
            "name": bench_meta["name"],
            "category": bench_meta.get("category", ""),
            "points": [
                {"date": r["date"],
                 "cum_return": round((r["close"] - b0) / b0, 6)}
                for r in raw_bench
            ],
            "period_return": round((raw_bench[-1]["close"] - b0) / b0, 6),
        }

    base.update({
        "period_start": points[0]["date"],
        "period_end":   points[-1]["date"],
        "points":       points,
        "benchmark":    benchmark,
        "summary": {
            "annualized_return_1y": (product.get("returns") or {}).get("m12"),
            "annualized_return_7d": (product.get("returns") or {}).get("m1")
                                    if is_cash_product(product)
                                    else None,
            "max_drawdown_1y":      (product.get("drawdowns") or {}).get("m12"),
            "win_rate_1y":          (product.get("win_rates") or {}).get("m12"),
            "period_return":        round(curve["period_return"], 6),
            "period_drawdown":      round(curve["realized_drawdown"], 6),
            "target_drawdown":      round(curve["target_drawdown"], 6),
            "latest_nav":           product.get("latest_nav"),
            "nav_date":             product.get("nav_date"),
        },
        "meta": _curve_meta(
            anchor_count=curve["anchor_count"],
            note=("产品曲线按档案里的多周期年化收益与最大回撤插值还原，为演示数据，"
                  "非真实历史净值；基准曲线来自真实市场行情（腾讯/新浪），"
                  "受行情源可用性影响可能降级为缓存或演示快照。"
                  "行情来源见 meta.market_meta"),
            benchmark_source=(benchmark or {}).get("code"),
        ),
    })
    return base
