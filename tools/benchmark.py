# _*_ coding : utf-8 _*_
"""业绩比较基准解析 — 让"业绩基准"从一行文本变成能讲清楚的结构化信息.

背景 (产品经理视角):
    产品档案 (data/products.json) 里的 `benchmark` 是业务表里原样搬过来的字符串,
    形态五花八门:
        1) 固定数值      "1.60%" / "2.00%"
        2) 区间          "1.50%~2.20%"        (或走 benchmark_range 的两个数值字段)
        3) 加权组合      "个人活期存款利率×50% + 中证同业存单AAA指数收益率×50%"
        4) 存款加点      "三个月定期存款（整存整取）+0.4%"
        5) 纯文本说明    (无数字, 只能原样展示)
        6) 缺失          (业务表未填 → 明确提示"未提供", 不编造)

    产品经理真正要回答的是三个问题:
        Q1 这个产品的业绩比较基准是什么?          → explanation
        Q2 这个基准是怎么构成的?                  → components
        Q3 产品有没有跑赢基准? 超了多少?          → comparison

    本模块只做"解析 + 解释 + 对比", 不做任何收益率推算:
        - 组合型基准需要各分项标的的实际收益才能算净值, 档案里没有 → 不臆造,
          comparison 返回 None 并在 explanation 里说明"需按分项标的实际收益加权折算";
        - 固定数值 / 区间型基准可以直接与产品多周期收益比较 → 给出超额收益.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

# 基准文本里的"某项 × 权重%" 形式, 如 "中证同业存单AAA指数（税后）收益率×50%"
_WEIGHTED_TERM = re.compile(r"^(?P<name>.+?)\s*[×xX*]\s*(?P<pct>\d+(?:\.\d+)?)\s*%\s*$")
# 纯百分比数值, 如 "1.60%" / "2%"
_PURE_PCT = re.compile(r"^(\d+(?:\.\d+)?)\s*%\s*$")
# 区间文本, 如 "1.50%~2.20%" / "1.5%-2.2%"
_RANGE_TEXT = re.compile(
    r"(\d+(?:\.\d+)?)\s*%\s*[~～\-—至]\s*(\d+(?:\.\d+)?)\s*%")
# 组合里的"加点"项, 如 "+0.4%"
_ADDON = re.compile(r"^\s*\+?\s*(\d+(?:\.\d+)?)\s*%\s*$")

KIND_LABEL = {
    "fixed":     "固定数值",
    "range":     "区间型",
    "composite": "加权组合型",
    "text":      "文字约定",
    "missing":   "未提供",
}

# 用于比较的产品收益口径 (优先近 1 年)
_COMPARE_PERIODS = (
    ("m12", "近1年"),
    ("ytd", "今年以来"),
    ("since", "成立以来"),
    ("m6", "近6月"),
)


# 文本解析                                                                        #
def _split_terms(text: str) -> List[str]:
    """按 + 号切分组合式基准 (中英文加号都认)."""
    return [t.strip() for t in re.split(r"[+＋]", text) if t.strip()]


def _parse_components(text: str) -> List[Dict]:
    """解析组合式基准的分项.

    返回 [{name, weight, annualized}, ...]
        name        分项标的名称 (加点项为 None)
        weight      该项权重 (0~1), 认不出来时为 None
        annualized  该项是固定年化加点的数值 (0~1), 否则 None
    """
    comps: List[Dict] = []
    for term in _split_terms(text):
        m = _WEIGHTED_TERM.match(term)
        if m:
            comps.append({
                "name": m.group("name").strip(" （()"),
                "weight": round(float(m.group("pct")) / 100.0, 6),
                "annualized": None,
            })
            continue
        m = _PURE_PCT.match(term) or _ADDON.match(term)
        if m:
            comps.append({
                "name": None,
                "weight": None,
                "annualized": round(float(m.group(1)) / 100.0, 6),
            })
            continue
        comps.append({"name": term, "weight": None, "annualized": None})
    return comps


def _classify(text: str, rng: Optional[Dict]) -> str:
    if rng and rng.get("lower") is not None:
        return "range"
    if _PURE_PCT.match(text):
        return "fixed"
    if _RANGE_TEXT.search(text):
        return "range"
    comps = _parse_components(text)
    if len(comps) > 1:
        return "composite"
    if len(comps) == 1 and not _PURE_PCT.match(text) and "%" in text:
        return "composite"
    return "text"


# 解释文案                                                                        #
def _fmt_pct(v: Optional[float], digits: int = 2) -> str:
    return "—" if v is None else f"{v * 100:.{digits}f}%"


def _fmt_pts(v: Optional[float], digits: int = 2) -> str:
    """超额收益用 "pct" 口径表述, 避免和百分数符号叠在一起."""
    return "—" if v is None else f"{v * 100:+.{digits}f}pct"


def _explain_fixed(value: float, compare: Optional[Dict]) -> str:
    if not compare:
        return f"该产品的业绩比较基准为固定数值「{_fmt_pct(value)}」（年化口径）。"
    return (
        f"该产品的业绩比较基准为固定数值「{_fmt_pct(value)}」（年化口径），"
        f"产品运作达到基准即视为完成业绩目标。"
        f"当前{compare['period_label']}年化收益 {_fmt_pct(compare['product_return'])}，"
        f"{compare['verdict_text']}。"
    )


def _explain_range(rng: Dict, compare: Optional[Dict]) -> str:
    lo, hi = rng.get("lower"), rng.get("upper")
    base = (f"该产品的业绩比较基准为区间型「{_fmt_pct(lo)} ~ {_fmt_pct(hi)}」"
            f"（年化口径），产品运作落在该区间内即视为达标。")
    if not compare:
        return base
    return (
        f"{base}当前{compare['period_label']}年化收益 "
        f"{_fmt_pct(compare['product_return'])}，{compare['verdict_text']}。"
    )


def _explain_composite(components: List[Dict], raw: str) -> str:
    parts, has_weight = [], False
    for c in components:
        if c.get("weight") is not None:
            has_weight = True
            parts.append(f"{c['name'] or '基准'} × {_fmt_pct(c['weight'], 0)}")
        elif c.get("annualized") is not None:
            parts.append(f"固定加点 {_fmt_pct(c['annualized'])}")
        else:
            parts.append(c["name"] or "—")
    shape = " + ".join(parts)
    if has_weight:
        tail = ("该基准由多个分项标的加权构成，需按各分项标的的实际收益加权折算后才能"
                "得到基准净值；本系统不臆造分项收益，故不给出超额收益，请以产品说明书约定为准。")
    else:
        tail = "该基准以基准利率/存款利率为锚再加固定点数，需代入当期挂牌利率才能折算。"
    return f"该产品的业绩比较基准为加权组合型：{shape}。{tail}"


def _explain_text(raw: str) -> str:
    return (f"该产品的业绩比较基准以文字约定为准：「{raw}」。"
            f"档案中未给出可折算的数值口径，无法自动计算超额收益。")


# 与产品实际收益对比                                                              #
def _pick_comparison_period(product: Dict) -> Optional[Dict]:
    rets = product.get("returns") or {}
    for key, label in _COMPARE_PERIODS:
        v = rets.get(key)
        if isinstance(v, (int, float)):
            return {"key": key, "label": label, "value": float(v)}
    return None


def _build_comparison(product: Dict, kind: str, value: Optional[float],
                      rng: Optional[Dict]) -> Optional[Dict]:
    """只在"基准口径可折算成单一数值/区间"时才给对比 — 组合型不硬算."""
    if kind not in ("fixed", "range"):
        return None
    period = _pick_comparison_period(product)
    if not period:
        return None
    prod_ret = period["value"]

    if kind == "fixed" and value is not None:
        excess = round(prod_ret - value, 6)
        if abs(excess) < 5e-5:
            verdict, text = "in_line", "与基准基本持平"
        elif excess > 0:
            verdict, text = "outperform", f"跑赢基准 {_fmt_pts(excess)}"
        else:
            # 不要把 -excess 再喂给 _fmt_pts: 它本身带强制符号,
            # 取绝对值后会输出"跑输基准 +0.69pct"这种自相矛盾的话.
            verdict, text = "underperform", f"跑输基准 {_fmt_pts(excess)}"
        return {
            "period": period["key"], "period_label": period["label"],
            "product_return": round(prod_ret, 6),
            "benchmark_value": value,
            "benchmark_low": None, "benchmark_high": None,
            "excess": excess, "verdict": verdict, "verdict_text": text,
        }

    lo, hi = (rng or {}).get("lower"), (rng or {}).get("upper")
    if lo is None or hi is None:
        return None
    if prod_ret > hi:
        verdict = "above_range"
        text = f"已超出基准上限 {_fmt_pts(prod_ret - hi)}"
    elif prod_ret < lo:
        verdict = "below_range"
        # 同上: 保持符号与方向一致 → "尚未达到基准下限 -0.30pct"
        text = f"尚未达到基准下限 {_fmt_pts(prod_ret - lo)}"
    else:
        verdict = "in_range"
        text = "落在基准区间内"
    return {
        "period": period["key"], "period_label": period["label"],
        "product_return": round(prod_ret, 6),
        "benchmark_value": round((lo + hi) / 2, 6),
        "benchmark_low": lo, "benchmark_high": hi,
        "excess": round(prod_ret - hi, 6) if prod_ret > hi
                  else (round(prod_ret - lo, 6) if prod_ret < lo else 0.0),
        "verdict": verdict, "verdict_text": text,
    }


# 对外接口                                                                        #
def describe_benchmark(product: Dict) -> Dict:
    """把产品档案里的业绩比较基准翻译成"能展示 + 能讲"的结构.

    Returns:
        {
          has_benchmark, raw, kind, kind_label,
          value, range, components, annualized_addon,
          explanation, comparison
        }
    """
    raw = (product.get("benchmark") or "").strip() or None
    rng_in = product.get("benchmark_range") or None
    rng: Optional[Dict] = None
    flat: Optional[float] = None          # 退化区间折叠出来的单值
    if rng_in and rng_in.get("lower") is not None:
        lo = float(rng_in["lower"])
        hi = float(rng_in.get("upper", lo))
        if abs(hi - lo) < 1e-12:
            # 业务表把"下限/上限"两列填成了同一个值 → 这其实是个固定数值基准.
            # 当成区间会输出"区间型「2.10% ~ 2.10%」", 既难读也不准确.
            flat = lo
        else:
            rng = {"lower": lo, "upper": hi}

    # 退化区间的兜底: 文本为空时用那个单值当文本, 免得被判成"未提供"
    if flat is not None and raw is None:
        raw = _fmt_pct(flat)

    # ---- 缺失 ---- #
    if not raw and not rng:
        return {
            "has_benchmark": False,
            "raw": None,
            "kind": "missing",
            "kind_label": KIND_LABEL["missing"],
            "value": None,
            "range": None,
            "components": [],
            "annualized_addon": None,
            "explanation": ("该产品档案未提供业绩比较基准（业务确认表的「业绩比较基准」"
                            "一栏为空）。请以产品说明书 / 发行公告的约定为准，"
                            "系统不代为假设。"),
            "comparison": None,
        }

    if not raw and rng:
        raw = f"{_fmt_pct(rng['lower'])} ~ {_fmt_pct(rng['upper'])}"

    kind = _classify(raw, rng)

    # 文本没解析出形态、但字段里确实躺着一个单值 → 按固定数值讲, 别降级成纯文本
    if kind == "text" and flat is not None:
        kind = "fixed"
        raw = _fmt_pct(flat)

    # 文本里写区间但 benchmark_range 字段为空 → 回填, 让前端量尺可用
    if kind == "range" and not rng:
        m = _RANGE_TEXT.search(raw)
        if m:
            rng = {"lower": float(m.group(1)) / 100.0,
                   "upper": float(m.group(2)) / 100.0}

    value: Optional[float] = None
    components: List[Dict] = []
    addon: Optional[float] = None

    if kind == "fixed":
        m = _PURE_PCT.match(raw)
        value = float(m.group(1)) / 100.0
    elif kind == "range":
        value = round((rng["lower"] + rng["upper"]) / 2, 6) if rng else None
    elif kind == "composite":
        components = _parse_components(raw)
        addons = [c["annualized"] for c in components
                  if c.get("annualized") is not None]
        addon = addons[0] if addons else None

    if kind == "fixed":
        comparison = _build_comparison(product, kind, value, None)
        explanation = _explain_fixed(value, comparison)
    elif kind == "range":
        comparison = _build_comparison(product, kind, value, rng)
        explanation = _explain_range(rng, comparison)
    elif kind == "composite":
        comparison = None
        explanation = _explain_composite(components, raw)
    else:
        comparison = None
        explanation = _explain_text(raw)

    return {
        "has_benchmark": True,
        "raw": raw,
        "kind": kind,
        "kind_label": KIND_LABEL[kind],
        "value": value,
        "range": rng,
        "components": components,
        "annualized_addon": addon,
        "explanation": explanation,
        "comparison": comparison,
    }
