# _*_ coding : utf-8 _*_
"""产品档案的**唯一**字段口径 — 上游数据源 → 本地产品库的标准映射.

为什么要有这个模块
产品库有两条写入路径:

    1. scripts/build_product_library.py   —— 从 Excel 一次性建库 (当前)
    2. tools/product_sync.py              —— 每日从"产品系统"接口拉取更新 (新增)

如果两条路径各写一份字段映射, 迟早会漂移 —— 比如 Excel 侧把风险等级归一成
``PR3``、接口侧却写成 ``3``; 或者 Excel 侧算了 ``liquidity=T90``、接口侧漏了
这个字段, 于是排序因子/合规规则悄悄失效.

所以把**所有字段派生规则**收敛到这里, 两边都 import 它. 上游字段名可以不一
样 (Excel 列 / 接口 JSON key / 中文列名), 通过 ``FIELD_ALIASES`` 做别名归一.

约定
- 主键 = 产品子代码 (``product_id``), 全局唯一;
- 收益 / 回撤 / 胜率统一用**小数** (0.0123 = 1.23%), 前端负责百分比格式化;
- 风险等级统一 ``PR1``~``PR5`` (监管口径), 数值走 ``models.risk_level``;
- 资管新规后无保本产品 → ``is_principal_guaranteed`` 恒 False.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from models.taxonomy import OPEN_TYPE_TO_PRODUCT_TYPE, PRODUCT_TYPE_CN

# 常量                                                                          #
ISSUER = "中邮理财"

# 规范产品档案的字段集合 = "上游可提供" ∪ "本地维护"
UPSTREAM_FIELDS: Tuple[str, ...] = (
    "product_id", "parent_code", "name",
    "series", "tags", "sale_channels", "inception_date",
    "risk_level", "risk_level_num",
    "product_type", "product_type_label",
    "open_type", "min_hold_days", "min_hold_label",
    "next_open_start", "next_open_end", "liquidity",
    "nav_date", "latest_nav",
    "benchmark", "benchmark_range",
    "returns", "drawdowns", "win_rates", "recovery_days",
    "asset_allocation", "scale",
)

# 产品系统通常不提供、由本地维护的字段 —— 同步时必须**保留本地值**, 不能被上游空值覆盖
LOCAL_ONLY_FIELDS: Tuple[str, ...] = (
    "min_investment",           # 起投金额 (业务口径, 系统里统一 1 元)
    "is_principal_guaranteed",  # 资管新规后恒 False
    "issuer",                   # 发行机构 (本地口径)
    "status",                   # active / inactive —— 由同步流程维护
    "delisted_at",
    "first_seen_at",
    "updated_at",
)

# 必填字段 —— 缺任何一个都视为脏数据, 不写库
REQUIRED_FIELDS: Tuple[str, ...] = ("product_id", "name", "risk_level")

# 由 returns / drawdowns / win_rates **读时摊平**出来的引擎字段.
# 它们必须跟原始嵌套字段一样受"权威保护": 否则外部行情插件能绕过 returns
# 直接改掉 annualized_return_1y —— 表面上"没动 returns", 实际把业绩改了.
DERIVED_ENGINE_FIELDS: Tuple[str, ...] = (
    "annualized_return_1y", "annualized_return_7d", "max_drawdown_1y",
    "win_rate_1y", "return_1y_display", "display_period",
)


def authoritative_fields() -> List[str]:
    """写进 ``_meta.authoritative_fields`` 的完整集合.

    消费方 (tools/hybrid_data_source.py) 直接读它来决定"哪些字段不许被外部
    数据源覆盖", 这样同步脚本给产品库加了新字段, 不用改数据源代码就能生效.
    """
    return list(UPSTREAM_FIELDS) + list(LOCAL_ONLY_FIELDS) + list(DERIVED_ENGINE_FIELDS)

# 上游字段别名表: 规范字段名 → 可能出现的别名 (含中文列名)
# 接口定下来后, 如果字段名不在表里, 直接在这里补一行即可, 不用改同步逻辑.
FIELD_ALIASES: Dict[str, Tuple[str, ...]] = {
    "product_id":  ("product_id", "sub_code", "subCode", "prod_code", "prodCode",
                    "code", "子代码", "子份额代码", "产品代码", "产品子代码"),
    "parent_code": ("parent_code", "parentCode", "parent_id", "母代码", "产品母代码"),
    "name":        ("name", "prod_name", "prodName", "product_name", "产品名称", "名称"),
    "series":      ("series", "series_name", "产品系列", "系列"),
    "sale_channel": ("sale_channel", "sale_channelname", "saleChannel", "channel",
                     "销售渠道", "代销渠道", "渠道"),
    "inception_date": ("inception_date", "inceptionDate", "establish_date",
                       "成立日期", "成立时间", "产品成立日"),
    "risk_level":  ("risk_level", "riskLevel", "risk_grade", "riskGrade",
                    "风险等级", "风险级别", "风险评级"),
    "open_type":   ("open_type", "openType", "operation_mode", "openMode",
                    "开放类型", "运作方式", "开放方式"),
    "min_hold_raw": ("min_hold_raw", "min_hold", "minHold", "min_hold_period",
                     "最短投资周期", "最短持有期", "持有期", "投资周期"),
    "next_open_start": ("next_open_start", "nextOpenStart", "下一开放日",
                        "下一开放起始日", "下一开放期首日"),
    "next_open_end":   ("next_open_end", "nextOpenEnd", "下一开放结束日",
                        "下一开放期末日"),
    "benchmark":   ("benchmark", "benchmark_text", "performance_benchmark",
                    "业绩比较基准", "业绩基准", "比较基准"),
    "benchmark_lower": ("benchmark_lower", "benchmarkLower", "基准下限",
                        "业绩基准下限"),
    "benchmark_upper": ("benchmark_upper", "benchmarkUpper", "基准上限",
                        "业绩基准上限"),
    "nav_date":    ("nav_date", "navDate", "navAsOfDate", "净值日期"),
    "latest_nav":  ("latest_nav", "latestNav", "nav", "unit_nav", "unitNav",
                    "nav_value", "单位净值", "最新净值", "净值"),
    "ret_current": ("ret_current", "current_return", "本期年化", "当期年化",
                    "本期年化收益"),
    "ret_m1":      ("ret_m1", "return_m1", "return1m", "m1_return", "近1月年化",
                    "近一月年化", "近1个月年化", "近1个月年化收益"),
    "ret_m3":      ("ret_m3", "return_m3", "return3m", "m3_return", "近3月年化",
                    "近三月年化", "近3个月年化", "近3个月年化收益"),
    "ret_m6":      ("ret_m6", "return_m6", "return6m", "m6_return", "近6月年化",
                    "近六月年化", "近6个月年化", "近6个月年化收益"),
    "ret_m12":     ("ret_m12", "return_m12", "return1y", "m12_return", "年化收益率",
                    "近12月年化", "近一年年化", "近1年年化", "近12个月年化",
                    "近12个月年化收益"),
    "ret_ytd":     ("ret_ytd", "return_ytd", "ytd_return", "今年以来年化",
                    "今年以来", "今年以来年化收益"),
    "ret_since":   ("ret_since", "return_since", "since_return", "成立以来年化",
                    "成立以来", "成立以来年化收益"),
    "dd_m1":  ("dd_m1", "drawdown_m1", "m1_drawdown", "近1月最大回撤",
               "近1个月最大回撤"),
    "dd_m3":  ("dd_m3", "drawdown_m3", "m3_drawdown", "近3月最大回撤",
               "近3个月最大回撤"),
    "dd_m6":  ("dd_m6", "drawdown_m6", "m6_drawdown", "近6月最大回撤",
               "近6个月最大回撤"),
    "dd_m12": ("dd_m12", "drawdown_m12", "m12_drawdown", "近12月最大回撤",
               "近一年最大回撤", "近12个月最大回撤"),
    "dd_ytd": ("dd_ytd", "drawdown_ytd", "ytd_drawdown", "今年以来最大回撤"),
    "dd_since": ("dd_since", "drawdown_since", "since_drawdown", "成立以来最大回撤"),
    # ⚠️ "成立以来最大回撤修复天数" 同时包含 dd_since 的别名 "成立以来最大回撤",
    # 所以这里必须收全称 —— 匹配是"精确优先 → 最长包含", 全称在表里才能精确命中,
    # 否则会被判成 dd_since（回撤天数被当成回撤幅度写进档案）。
    "recovery_days": ("recovery_days", "recoveryDays", "回撤修复天数", "修复天数",
                      "成立以来最大回撤修复天数", "最大回撤修复天数"),
    "wr_m1":  ("wr_m1", "win_rate_m1", "m1_win_rate", "近1月胜率", "近1个月胜率"),
    "wr_m3":  ("wr_m3", "win_rate_m3", "m3_win_rate", "近3月胜率", "近3个月胜率"),
    "wr_m6":  ("wr_m6", "win_rate_m6", "m6_win_rate", "近6月胜率", "近6个月胜率"),
    "wr_m12": ("wr_m12", "win_rate_m12", "m12_win_rate", "近12月胜率", "近一年胜率",
               "近12个月胜率"),
    "wr_ytd": ("wr_ytd", "win_rate_ytd", "ytd_win_rate", "今年以来胜率"),
    "wr_since": ("wr_since", "win_rate_since", "since_win_rate", "成立以来胜率"),
    "eq_ratio": ("eq_ratio", "equity_ratio", "权益类资产占比", "权益占比"),
    "cm_ratio": ("cm_ratio", "commodity_ratio", "商品类资产占比", "商品占比"),
    "eq_cm_ratio": ("eq_cm_ratio", "equity_commodity_ratio", "权益及商品类资产占比",
                    "权益及商品占比", "权益和商品类资产占比", "权益类与商品类资产占比"),
    "scale":   ("scale", "scale_amount", "aum", "产品规模", "规模"),
    "data_date": ("data_date", "dataDate", "biz_date", "bizDate", "数据日期",
                  "业务日期", "统计日期"),
    "status":  ("status", "product_status", "产品状态"),
}

# 开放类型归一化 (上游写法五花八门)
OPEN_TYPE_ALIAS: Dict[str, str] = {
    "最短持有期（定期开放）": "最短持有期",
    "最短持有期(定期开放)": "最短持有期",
    "最短持有期产品": "最短持有期",
    "持有期": "最短持有期",
    "min_holding": "最短持有期",
    "daily": "每日开放",
    "每日开放型": "每日开放",
    "现金管理": "每日开放",
    "定开": "定期开放",
    "定期开放式": "定期开放",
    "periodic": "定期开放",
}

# 销售渠道顺位 (母行永远排最前, 便于展示)
CHANNEL_ORDER = ["母行", "中邮理财", "邮惠万家"]

# 风险等级文字 → 数值
_RISK_WORDS: Tuple[Tuple[str, int], ...] = (
    ("中低", 2), ("较低", 2), ("稳健", 2), ("低风险", 1), ("谨慎", 1),
    ("中高", 4), ("较高", 4), ("进取", 4),
    ("平衡", 3), ("中风险", 3),
    ("激进", 5), ("高风险", 5),
    ("低", 1), ("中", 3), ("高", 5),
)

# 收益/回撤的合理区间 —— 用于同步时的脏数据拦截 (不是业务规则, 是防呆)
RETURN_SANE_BOUND = 1.0        # 任一年化收益绝对值 > 100% → 告警
DRAWDOWN_SANE_BOUND = 1.0      # 回撤 > 100% → 告警
NAV_SANE_RANGE = (0.01, 10000.0)


# 1. 取值转换                                                                  #
def to_float(v: Any) -> Optional[float]:
    """任意单元格/JSON 值 → float | None (空/文本一律 None)."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("%", "")
    if s in ("", "-", "--", "/", "—", "N/A", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def to_ratio(v: Any) -> Optional[float]:
    """百分比 → 小数.

    两种情况都要吃下:
        - 已是小数: 0.0123
        - 文本百分号: "1.23%" / "1.23 %"
    特别注意: 上游接口常把 1.23% 传成字符串 "1.23"(不带 %), 那只能当小数 1.23 处理
    —— 这种情况由 ``autoscale_ratio`` 兜底.
    """
    if v is None or v == "":
        return None
    if isinstance(v, str):
        s = v.strip()
        if s.endswith("%"):
            n = to_float(s[:-1])
            return None if n is None else n / 100.0
        return to_float(s)
    return to_float(v)


def autoscale_ratio(v: Optional[float]) -> Optional[float]:
    """把 0~100 的"裸百分数"折成小数 (1.23 → 0.0123; 0.0123 → 0.0123).

    只在 |v| 落在 (1, 100] 时折算 —— 收益/回撤/胜率不可能出现 >100% 的合理值,
    所以这种量级一定是忘了除 100.
    """
    if v is None:
        return None
    if 1.0 < abs(v) <= 100.0:
        return v / 100.0
    return v


def to_int(v: Any) -> Optional[int]:
    n = to_float(v)
    return None if n is None else int(round(n))


def to_text(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    s = str(v).strip()
    return s or None


def to_iso_date(v: Any) -> Optional[str]:
    """成立日 / 净值日 / 下一开放日 → ISO 日期字符串."""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float)):
        # Excel 序列号 或 20260916 / 2026.09.16
        n = int(v)
        if 19000101 <= n <= 29991231:
            s = str(n)
            return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
        try:
            return (date(1899, 12, 30) + timedelta(days=n)).isoformat()
        except (ValueError, OverflowError):
            return None
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d", "%Y.%m.%d",
                "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s or None


# 2. 字段派生                                                                  #
def parse_risk(raw: Any) -> Tuple[str, int]:
    """风险等级 → (规范等级 "PRn", 数值 n).

    能吃下: 3 / "3" / "PR3" / "R3" / "三级" / "中低风险" / "稳健型".
    """
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        n = int(raw)
    else:
        s = to_text(raw) or ""
        m = re.search(r"(\d)", s)
        if m:
            n = int(m.group(1))
        else:
            s2 = s.upper()
            if s2 in ("PR1", "PR2", "PR3", "PR4", "PR5", "R1", "R2", "R3", "R4", "R5"):
                n = int(s2[-1])
            else:
                n = 2
                for word, lvl in _RISK_WORDS:
                    if word in s:
                        n = lvl
                        break
    n = max(1, min(5, n))
    return f"PR{n}", n


_ACTIVE_WORDS = ("active", "on", "在售", "正常", "存续", "1", "true",
                 "open", "selling", "listed")
_INACTIVE_WORDS = ("inactive", "off", "下架", "停售", "终止", "已终止",
                   "0", "false", "closed", "delisted", "ended", "暂停")

# 规范状态值
STATUS_ACTIVE, STATUS_INACTIVE = "active", "inactive"


def parse_status(raw: Any, *, default: str = STATUS_ACTIVE) -> str:
    """上游状态字段 → ``active`` / ``inactive``.

    上游可能给中英文、数字、布尔任意写法; 缺省 (None/空) 视为**在售** ——
    产品系统不返回状态字段是常态, 不能因此把产品全下架.
    写法落不进两份名单时, 只要含"下架/停售/终止"类关键词就判下架.
    """
    if raw is None or raw == "":
        return default
    s = str(raw).strip().lower()
    if s in _INACTIVE_WORDS:
        return STATUS_INACTIVE
    if s in _ACTIVE_WORDS:
        return STATUS_ACTIVE
    # 未知写法: 含下架类关键词就下架, 否则保持 default
    if any(w in s for w in ("下架", "停售", "终止", "closed", "delisted")):
        return STATUS_INACTIVE
    return default


def norm_min_hold_days(raw: Any) -> Optional[int]:
    """最短投资周期 → 天数.

    上游是混合写法: 60 / "1年" / "3个月" / "1天" / "7天" / "9个月" / "3年".
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(round(float(raw)))
    s = str(raw).strip()
    m = re.match(r"^(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    n = float(m.group(1))
    if "年" in s:
        return int(round(n * 365))
    if "月" in s:
        return int(round(n * 30))
    if "周" in s:
        return int(round(n * 7))
    return int(round(n))


def min_hold_label(days: Optional[int], raw: Any = None) -> Optional[str]:
    """展示用最短投资周期文案: 60 → "60天" / "1年" → "1年" / "3个月" → "3个月"."""
    if days is None:
        return to_text(raw)
    s = "" if raw is None else str(raw).strip()
    if "年" in s:
        n = re.match(r"^(\d+(?:\.\d+)?)", s)
        return f"{n.group(1) if n else round(days / 365, 2)}年"
    if "月" in s:
        n = re.match(r"^(\d+(?:\.\d+)?)", s)
        return f"{n.group(1) if n else round(days / 30, 2)}个月"
    return f"{days}天"


def liquidity_of(open_type: str, min_hold_days: Optional[int]) -> str:
    """归一化流动性标记 —— 排序因子 / 规则引擎依赖它.

    T0  = 每日开放 (当日可赎)
    Tn  = 最短持有 n 天
    ODm = 定期开放 m 个月
    CYm = 投资周期 m 个月
    """
    if open_type == "每日开放":
        return "T0"
    if open_type == "最短持有期" and min_hold_days:
        return f"T{min_hold_days}"
    if open_type == "定期开放":
        return f"OD{max(1, round((min_hold_days or 90) / 30))}"
    if open_type == "投资周期":
        return f"CY{max(1, round((min_hold_days or 30) / 30))}"
    return "T90"


def classify_product(eq_cm: Optional[float], open_type: str,
                     risk_number: int) -> Tuple[str, str]:
    """产品分类 —— **按开放方式归属** (2026-12-10 口径变更)。

    为什么改掉原来的"资产占比推断":
        旧规则是「每日开放 + PR1 + 权益占比≈0 → 现金管理类」。它把"看起来像"
        当成了"就是"—— 一个每日开放的纯债产品同样满足三条, 于是被算成现金管理类。
        实测: 772 款产品里 72 款被这样误判, 而业务上真正的现金管理类产品
        **只有 cash_product 表里那 4 只**。

    现行规则（按 open_type）:
        · 空白                  → **非现金类**
        · 灵活申赎              → **非现金类**
        · 每日开放 / 最短持有期  → 定期开放类
        · 投资周期              → 周期类
        · 定期开放 / 其他       → 定期开放类

    **本函数永远不会返回 cash_management**: 现金管理类只能来自
    ``tools/cash_product_source.py`` 读的那张现金产品表, 产品库里的产品
    没有一只是。这是业务给的硬边界, 不是推断结果。

    ``risk_number`` / ``eq_cm`` 参数保留不用（签名兼容, 调用方还在传）。
    """
    ot = (open_type or "").strip()

    # 1. 空白 → 非现金类（业务口径：开放类别字段为空就归非现金类，不细分资产占比）
    if not ot:
        return "non_cash", PRODUCT_TYPE_CN["non_cash"]

    # 2. 由开放方式直接决定的类别
    mapped = OPEN_TYPE_TO_PRODUCT_TYPE.get(ot)
    if mapped:
        return mapped, PRODUCT_TYPE_CN[mapped]

    # 3. 兜底: 未来新增、这里没认出来的开放方式 → 非现金类
    #
    #    为什么不退回"按资产占比判固收/混合/权益": 那是被废弃的旧口径。
    #    现在类别的主维度就是开放方式, 认不出来的开放方式说明数据有问题,
    #    归到"非现金类"是安全且可解释的（至少不会误标成现金管理类）。
    return "non_cash", PRODUCT_TYPE_CN["non_cash"]


def split_name(name: str) -> Tuple[Optional[str], List[str]]:
    """拆出产品系列 + 名称里的括号标签.

    "邮银财富·鸿锦最短持有60天1号C(安盈款）" → ("邮银财富·鸿锦", ["安盈款"])
    "邮银财富·鸿元两年定开21号"            → ("邮银财富·鸿元", [])
    "邮银财富·债券2018年第185期"           → ("邮银财富·债券", [])
    """
    if not name:
        return None, []
    tags = [t.strip() for t in re.findall(r"[（(]([^（）()]*)[）)]", name)
            if t and t.strip()]
    clean = re.sub(r"[（(][^（）()]*[）)]", "", name).strip()
    brand, tail = (clean.split("·", 1) + [""])[:2] if "·" in clean else ("", clean)
    cut = re.split(
        r"(最短持有|最短投资|定期开放|定开|日开|周期|一年|两年|三年|\d+\s*年|第\d+期)",
        tail, maxsplit=1,
    )[0].strip()
    series = f"{brand}·{cut}" if brand and cut else (brand or cut or clean)
    return series, tags


def split_channels(raw: Any) -> List[str]:
    """销售渠道字符串 → 有序列表 (母行/中邮理财/邮惠万家 优先)."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        parts = [to_text(x) for x in raw]
        parts = [p for p in parts if p]
    else:
        parts = [p.strip() for p in re.split(r"[、,，/|]", str(raw)) if p.strip()]
    head = [c for c in CHANNEL_ORDER if c in parts]
    tail = [c for c in parts if c not in head]
    return head + tail


def normalize_open_type(raw: Any) -> str:
    s = to_text(raw) or "其他"
    return OPEN_TYPE_ALIAS.get(s, s)


# 3. 记录 → 标准产品档案                                                        #
def pick(record: Dict, canonical: str, aliases: Optional[Dict] = None) -> Any:
    """按别名表从上游记录里取值 (显式 aliases 优先于内置表)."""
    keys = []
    if aliases and canonical in aliases:
        keys.extend(aliases[canonical])
    if canonical in (record or {}):
        keys.append(canonical)
    keys.extend(FIELD_ALIASES.get(canonical, ()))
    for k in keys:
        if k in record and record[k] not in (None, ""):
            return record[k]
    return None


def normalize_record(record: Dict,
                     aliases: Optional[Dict[str, List[str]]] = None) -> Dict:
    """上游一行/一条记录 → 标准产品档案 (dict).

    **幂等**: 已归一化的档案再喂进来, 结果与输入逐字段一致.
    这是同步链路的硬要求 —— "导出产品库 → 人工订正 → 回灌"是常见运维动作,
    若这里不幂等, 回灌会把 returns / drawdowns / min_hold_days / sale_channels
    等派生字段整体洗成 None (源记录里它们已是规范嵌套结构, 而派生逻辑只认
    上游扁平字段名). 做法: 上游扁平字段优先, 落空时回读同名规范字段.

    单位约定见模块 docstring; 上游字段名差异由 ``aliases`` / ``FIELD_ALIASES`` 吸收.
    """
    g = lambda c: pick(record, c, aliases)  # noqa: E731
    rec = record or {}

    def canon(key: str) -> Any:
        """取"已是规范格式"的字段 (record 自身可能就是本系统的输出)."""
        v = rec.get(key)
        return None if v in (None, "", [], {}) else v

    def first(*vals: Any) -> Any:
        for v in vals:
            if v not in (None, "", [], {}):
                return v
        return None

    risk_level, risk_number = parse_risk(g("risk_level"))
    open_type = normalize_open_type(g("open_type"))

    # ---- 最短持有期: 上游原文 → 天数; 原文缺失时用规范标签/天数回读 ----
    hold_src = first(g("min_hold_raw"), canon("min_hold_label"),
                     canon("min_hold_days"))
    min_hold_days = norm_min_hold_days(hold_src)
    if min_hold_days is None:
        min_hold_days = to_int(canon("min_hold_days"))

    # ---- 资产配置: 上游分项占比, 落空时回读 asset_allocation ----
    aa = canon("asset_allocation")
    aa = aa if isinstance(aa, dict) else {}

    def _ratio(flat_key: str, canon_key: str) -> Optional[float]:
        v = autoscale_ratio(to_ratio(g(flat_key)))
        if v is None:
            v = autoscale_ratio(to_ratio(aa.get(canon_key)))
        return v

    eq = _ratio("eq_ratio", "equity") or 0.0
    cm = _ratio("cm_ratio", "commodity") or 0.0
    eq_cm = _ratio("eq_cm_ratio", "equity_commodity")
    if eq_cm is None:
        eq_cm = round(eq + cm, 6)

    # ---- 产品分类: 上游显式给出且合法则信它, 否则按监管口径推导 ----
    ptype_flat = to_text(canon("product_type"))
    if ptype_flat in PRODUCT_TYPE_CN:
        ptype, ptype_label = ptype_flat, PRODUCT_TYPE_CN[ptype_flat]
    else:
        ptype, ptype_label = classify_product(eq_cm, open_type, risk_number)

    name = to_text(g("name"))
    series_raw = to_text(g("series")) or to_text(canon("series"))
    if series_raw:
        series = series_raw
        tags = list(canon("tags") or [])
    else:
        series, tags = split_name(name or "")
        tags = list(canon("tags") or tags)

    bench_range = None
    cr = canon("benchmark_range")
    if isinstance(cr, dict):
        lo, hi = to_ratio(cr.get("lower")), to_ratio(cr.get("upper"))
        if lo is not None or hi is not None:
            bench_range = {"lower": lo, "upper": hi}
    if bench_range is None:
        bench_lower = to_ratio(g("benchmark_lower"))
        bench_upper = to_ratio(g("benchmark_upper"))
        if bench_lower is not None or bench_upper is not None:
            bench_range = {"lower": bench_lower, "upper": bench_upper}

    periods = ("current", "m1", "m3", "m6", "m12", "ytd", "since")
    dd_periods = ("m1", "m3", "m6", "m12", "ytd", "since")

    def _periods(prefix: str, keys=periods,
                 canon_key: str = "") -> Dict[str, Optional[float]]:
        src = canon(canon_key) if canon_key else None
        src = src if isinstance(src, dict) else {}
        out: Dict[str, Optional[float]] = {}
        for k in keys:
            v = autoscale_ratio(to_ratio(g(f"{prefix}_{k}")))
            if v is None:
                v = autoscale_ratio(to_ratio(src.get(k)))
            out[k] = v
        return out

    nav = to_float(g("latest_nav"))
    scale = to_float(g("scale"))

    return {
        # ---- 标识 ----
        "product_id": to_text(g("product_id")),
        "parent_code": to_text(g("parent_code")),
        "name": name,
        # ---- 基本要素 ----
        "series": series,
        "tags": tags,
        "issuer": ISSUER,
        "sale_channels": split_channels(first(g("sale_channel"),
                                              canon("sale_channels"))),
        "inception_date": to_iso_date(g("inception_date")),
        "risk_level": risk_level,
        "risk_level_num": risk_number,
        "product_type": ptype,
        "product_type_label": ptype_label,
        "open_type": open_type,
        "min_hold_days": min_hold_days,
        "min_hold_label": min_hold_label(min_hold_days, hold_src),
        "next_open_start": to_iso_date(g("next_open_start")),
        "next_open_end": to_iso_date(g("next_open_end")),
        "liquidity": liquidity_of(open_type, min_hold_days),
        "min_investment": 1,               # 净值型理财 1 元起 (上游不提供)
        "is_principal_guaranteed": False,   # 资管新规后无保本产品
        # ---- 净值 ----
        "nav_date": to_iso_date(g("nav_date")),
        "latest_nav": nav,
        # ---- 业绩比较基准 ----
        "benchmark": to_text(g("benchmark")),
        "benchmark_range": bench_range,
        # ---- 多周期业绩 (小数) ----
        "returns": _periods("ret", periods, "returns"),
        "drawdowns": _periods("dd", dd_periods, "drawdowns"),
        "win_rates": _periods("wr", dd_periods, "win_rates"),
        "recovery_days": to_int(g("recovery_days")),
        # ---- 资产配置 ----
        "asset_allocation": {
            "equity": round(eq, 6),
            "commodity": round(cm, 6),
            "equity_commodity": round(eq_cm, 6),
        },
        # ---- 数据口径 ----
        "data_date": to_iso_date(g("data_date")),
        # ---- 同步流程维护 (尊重上游状态, 缺省视为在售) ----
        "status": parse_status(g("status")),
        **({"scale": scale} if scale is not None else {}),
    }


# 4. 校验                                                                      #
def validate_product(p: Dict) -> Tuple[List[str], List[str]]:
    """单条产品校验 → (errors, warnings).

    errors   = 结构性错误, 该条不入库 (缺主键/缺名称/风险等级非法);
    warnings = 可入库但存疑 (收益率量级离谱/净值异常/收益与成立以来严重背离).
    """
    errors: List[str] = []
    warnings: List[str] = []
    pid = p.get("product_id")

    for f in REQUIRED_FIELDS:
        if p.get(f) in (None, ""):
            errors.append(f"缺必填字段 {f}")

    if pid and not re.match(r"^[A-Za-z0-9_\-]{4,32}$", str(pid)):
        warnings.append(f"产品代码格式可疑: {pid!r}")

    _, n = parse_risk(p.get("risk_level"))
    if not (1 <= n <= 5):
        errors.append(f"风险等级非法: {p.get('risk_level')!r}")

    nav = p.get("latest_nav")
    if nav is not None and not (NAV_SANE_RANGE[0] <= nav <= NAV_SANE_RANGE[1]):
        warnings.append(f"最新净值异常: {nav}")

    returns = p.get("returns") or {}
    for k, v in returns.items():
        if isinstance(v, (int, float)) and abs(v) > RETURN_SANE_BOUND:
            warnings.append(f"年化收益 {k}={v:.2%} 超出合理区间")

    for k, v in (p.get("drawdowns") or {}).items():
        if isinstance(v, (int, float)) and not (0 <= v <= DRAWDOWN_SANE_BOUND):
            warnings.append(f"最大回撤 {k}={v:.2%} 超出合理区间")

    # 典型脏数据: 短周期年化远高于成立以来年化 (e.g. ytd 34% vs since 2.3%)
    def _num(x):
        return x if isinstance(x, (int, float)) else None

    since = _num(returns.get("since"))
    for k in ("ytd", "m12"):
        v = _num(returns.get(k))
        if v is None or since is None:
            continue
        if abs(v) > 3 * max(abs(since), 1e-9) and abs(v - since) > 0.05:
            warnings.append(
                f"展示口径存疑: {k}={v:.2%} 与成立以来={since:.2%} 严重背离, "
                f"建议回源表核对"
            )

    return errors, warnings


def validate_library(products: Dict[str, Dict]) -> Dict[str, List[str]]:
    """整库校验 → {product_id: [问题...]} (含主键重复/缺失)."""
    problems: Dict[str, List[str]] = {}
    for pid, p in products.items():
        errs, warns = validate_product(p)
        if p.get("product_id") != pid:
            errs.append(f"主键不一致: 索引={pid} 档案={p.get('product_id')}")
        if errs or warns:
            problems[pid] = [f"ERROR {e}" for e in errs] + \
                            [f"WARN {w}" for w in warns]
    return problems


# 5. 产品库指纹 (catalog version)                                               #
# 参与指纹计算的"业务字段" —— 只关心这些变了才需要刷新前端/重建索引.
# 故意不含 updated_at / generated_at: 单纯重跑一次同步、数据没变时,
# 指纹不变 → 前端不会被无意义地刷一遍.
_FINGERPRINT_FIELDS: Tuple[str, ...] = (
    "name", "risk_level", "risk_level_num", "product_type", "open_type",
    "min_hold_days", "liquidity", "latest_nav", "nav_date", "benchmark",
    "benchmark_range", "asset_allocation", "sale_channels", "series", "tags",
    "status", "next_open_start", "next_open_end", "parent_code",
)
_FINGERPRINT_GROUPS: Tuple[str, ...] = ("returns", "drawdowns", "win_rates")


def library_fingerprint(products: Dict[str, Dict]) -> str:
    """产品库内容指纹 (12 位十六进制) — 用作 catalog_version.

    同内容永远得到同指纹; 任何一个业务字段变了指纹就变. 前端轮询它来判断
    "产品库是不是更新了, 要不要重新拉数据".
    """
    import hashlib

    h = hashlib.sha1()
    for pid in sorted(products):
        p = products[pid] or {}
        h.update(pid.encode("utf-8"))
        for f in _FINGERPRINT_FIELDS:
            h.update(repr(p.get(f)).encode("utf-8"))
        for grp in _FINGERPRINT_GROUPS:
            g = p.get(grp) or {}
            if isinstance(g, dict):
                for k in sorted(g):
                    h.update(f"{grp}.{k}={g[k]}".encode("utf-8"))
    return h.hexdigest()[:12]


__all__ = [
    "ISSUER", "UPSTREAM_FIELDS", "LOCAL_ONLY_FIELDS", "REQUIRED_FIELDS",
    "DERIVED_ENGINE_FIELDS", "authoritative_fields",
    "STATUS_ACTIVE", "STATUS_INACTIVE",
    "FIELD_ALIASES", "OPEN_TYPE_ALIAS", "CHANNEL_ORDER",
    "to_float", "to_ratio", "autoscale_ratio", "to_int", "to_text", "to_iso_date",
    "parse_risk", "parse_status", "norm_min_hold_days", "min_hold_label",
    "liquidity_of",
    "classify_product", "split_name", "split_channels", "normalize_open_type",
    "pick", "normalize_record", "validate_product", "validate_library",
    "library_fingerprint",
]
