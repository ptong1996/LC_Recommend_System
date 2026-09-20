# _*_ coding : utf-8 _*_
"""合规规则的**判定骨架**与参数规范 —— 规则库里"可编辑"的那一半.

为什么要有"骨架"这一层
----------------------
规则原先写死在 ``rule_engine.create_default_rules()`` 里, 5 个 lambda 里混着
两样性质完全不同的东西: **判定逻辑** 和 **阈值**。要做成可编辑的规则库, 就得拆开:

    骨架 (skeleton) = 判定逻辑, 代码里的白名单, **不可编辑**
    参数 (params)   = 阈值 / 词表, 存 DB, **可编辑**

好处是两头都拿到了: "把 30 天改成 60 天"不用改代码重启; 而"配出一条语义错误的
规则"在**结构上**不可能 —— 数据库里压根没有存放判定逻辑的地方。这就是选
"参数化编辑"而不是"条件表达式编辑器"的核心理由 (前者配不错, 后者能把自己
配成不设防, 而界面上还显示"5 条规则已生效")。

语义约定 (极易搞反, 务必看清)
--------------------------
``Rule.condition(ctx) -> True`` 表示**通过** —— 与迁移前的 5 个 lambda 完全一致。
骨架自己负责把"违规条件"取反, 不在这一层制造第二套语义。
``tools/rule_store`` / 前端表单只说"参数", 从不说"通过/不通过"。

来源标注 (``source``)
--------------------
每条规则带一个 `source` 字段, 写清它的依据出处。这是刻意的: 原先 5 条规则并排
显示, 界面上完全看不出**哪些有监管出处、哪些是开发时拍脑袋定的**。种子数据里
如实区分"监管口径 (文号待确认)"与"内部经验值 (无监管出处)" ——
**不编造文号**, 拿不到确切文号的写"待合规部门确认"。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from tools.rule_engine import Rule, RuleSeverity

#: 规则"没有生效起始时间"时用的哨兵 —— ``Rule.evaluate`` 会拿它跟 now 比,
#: 早于 now 即视为已生效。用 epoch 而不是 ``datetime.now()``: 后者在规则从 DB
#: 读出的那一刻恰好等于 now, 边界上会闪一下"规则未生效"。
_EPOCH = datetime(1970, 1, 1, 0, 0, 0)

#: 严重级别取值 —— 与 ``RuleSeverity`` 的 value 对齐, 用于 DB 列与接口出入参
SEVERITIES: Tuple[str, ...] = tuple(s.value for s in RuleSeverity)

#: 规则标识格式 —— 大写字母开头, 后接大写字母/数字/下划线
RULE_ID_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,47}$")

#: 单个字符串列表参数的上限 (防"粘一整篇文章进词表")
MAX_LIST_ITEMS = 50
MAX_LIST_ITEM_LEN = 32

#: 参数/文案类字段的长度上限
MAX_NAME_LEN = 64
MAX_DESC_LEN = 255
MAX_SOURCE_LEN = 128


class ParamError(ValueError):
    """参数不合法 —— **不要静默收敛**, 调用方应转成 400 让编辑者看见."""


# 参数规范                                                                      #
@dataclass(frozen=True)
class ParamSpec:
    """一个可编辑参数的规范 (前端据此渲染表单, 后端据此校验).

    :param kind: ``int`` / ``ratio`` / ``str_list``
    :param min/max: 数值型闭区间; 比例为开区间下界 (必须 > 0)
    """

    name: str
    label: str
    kind: str
    default: Any
    help: str = ""
    min: Optional[float] = None
    max: Optional[float] = None
    unit: str = ""

    def normalize(self, raw: Any) -> Any:
        """把任意输入收敛成合法值; 不合法就抛 ``ParamError`` (绝不猜)."""
        if self.kind == "int":
            return self._normalize_int(raw)
        if self.kind == "ratio":
            return self._normalize_ratio(raw)
        if self.kind == "str_list":
            return self._normalize_str_list(raw)
        raise ParamError(f"参数 {self.name} 的类型 {self.kind!r} 不受支持")

    def _normalize_int(self, raw: Any) -> int:
        # 缺省 (None / 空串) → 用默认值, 让"没填"和"填了默认值"等价
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return int(self.default)
        try:
            # 先 float 再 int: JSON 里 30.0 与 30 都是合法输入, 但 30.7 不是
            fv = float(raw)
        except (TypeError, ValueError):
            raise ParamError(f"{self.label} 必须是整数, 收到 {raw!r}") from None
        if fv != int(fv):
            raise ParamError(f"{self.label} 必须是整数, 收到 {raw!r}")
        iv = int(fv)
        if self.min is not None and iv < self.min:
            raise ParamError(f"{self.label} 不能小于 {int(self.min)}{self.unit}")
        if self.max is not None and iv > self.max:
            raise ParamError(f"{self.label} 不能大于 {int(self.max)}{self.unit}")
        return iv

    def _normalize_ratio(self, raw: Any) -> float:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return float(self.default)
        try:
            fv = float(raw)
        except (TypeError, ValueError):
            raise ParamError(f"{self.label} 必须是数字, 收到 {raw!r}") from None
        # 下界必须是开区间: 0 会让"占比不超过 0%"这条警告恒触发, 无意义;
        # 负数同理。上界 1 = 100%, 超过 1 的占比没有业务含义。
        if not (fv > 0):
            raise ParamError(f"{self.label} 必须大于 0, 收到 {raw!r}")
        if fv > (self.max if self.max is not None else 1.0):
            raise ParamError(f"{self.label} 不能超过 {int((self.max or 1.0) * 100)}%")
        return round(fv, 4)

    def _normalize_str_list(self, raw: Any) -> List[str]:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return list(self.default)
        if isinstance(raw, str):
            # 允许前端/命令行用逗号分隔的字符串, 但**不做花式切分歧义处理**
            raw = [x for x in re.split(r"[,\n]", raw) if x.strip()]
        if not isinstance(raw, (list, tuple)):
            raise ParamError(f"{self.label} 必须是字符串列表, 收到 {raw!r}")
        out: List[str] = []
        for item in raw:
            s = str(item).strip()
            if not s:
                # 空串是**必须**拦的: NO_GUARANTEE 里空词 `in` 任何文本都成立,
                # 一条空词会让"禁止承诺收益"变成"禁止一切话术"
                raise ParamError(f"{self.label} 里不能有空白项")
            if len(s) > MAX_LIST_ITEM_LEN:
                raise ParamError(
                    f"{self.label} 单项不能超过 {MAX_LIST_ITEM_LEN} 字: {s[:12]}…")
            if s not in out:
                out.append(s)
        if not out:
            # 空列表不是"这一项不检查", 而是**静默失效** —— 宁可报错让人显式填
            raise ParamError(f"{self.label} 至少要有 1 项 (留空等于这项检查失效)")
        if len(out) > MAX_LIST_ITEMS:
            raise ParamError(f"{self.label} 最多 {MAX_LIST_ITEMS} 项")
        return out

    def to_api(self) -> Dict[str, Any]:
        """给前端的表单描述 —— 字段名与接口入参一致."""
        d = {"name": self.name, "label": self.label, "kind": self.kind,
             "default": self.default, "help": self.help, "unit": self.unit}
        if self.min is not None:
            d["min"] = self.min
        if self.max is not None:
            d["max"] = self.max
        return d


#: 骨架的构造签名: 归一化后的参数 → 判定函数
Builder = Callable[[Dict[str, Any]], Callable[[Dict[str, Any]], bool]]


@dataclass(frozen=True)
class Skeleton:
    """一条判定骨架 —— 逻辑固定, 参数可编辑."""

    key: str
    label: str
    description: str
    default_severity: str
    params: Tuple[ParamSpec, ...]
    build: Builder
    message_template: str
    summary_template: str
    default_source: str = ""
    #: 内置规则的默认标识 —— 5 个内置骨架直接用 key, 保持与迁移前一致的 rule_id
    builtin_rule_id: str = ""
    sort_order: int = 100

    def defaults(self) -> Dict[str, Any]:
        return {p.name: p.default for p in self.params}

    def normalize_params(self, raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """校验并归一化参数; 未知参数名**报错**而不是忽略.

        忽略未知参数会造出"界面保存成功但值没生效"这种最难查的问题 ——
        前端字段名与骨架参数名一旦不同步, 必须当场炸出来。
        """
        raw = raw or {}
        if not isinstance(raw, dict):
            raise ParamError(f"规则 {self.key} 的参数必须是对象")
        known = {p.name for p in self.params}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ParamError(
                f"规则 {self.key} 不认识参数: {', '.join(unknown)} "
                f"(可用: {', '.join(sorted(known)) or '无'})")
        return {p.name: p.normalize(raw.get(p.name, p.default)) for p in self.params}

    def message_for(self, params: Dict[str, Any]) -> str:
        return _render(self.message_template, params)

    def summary_for(self, params: Dict[str, Any]) -> str:
        return _render(self.summary_template, params)

    def to_api(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "description": self.description,
            "default_severity": self.default_severity,
            "params": [p.to_api() for p in self.params],
            "default_source": self.default_source,
            "builtin_rule_id": self.builtin_rule_id,
            "message_template": self.message_template,
        }


def _render(template: str, params: Dict[str, Any]) -> str:
    """把 ``{param}`` 占位替换成参数值; 列表渲染成中文顿号连接."""
    out = template
    for key, value in (params or {}).items():
        if isinstance(value, (list, tuple)):
            shown = "、".join(str(v) for v in value)
        elif isinstance(value, float) and 0 < value <= 1:
            # 比例显示成百分比, 别让人读 "0.3"
            shown = f"{value * 100:g}%"
        else:
            shown = str(value)
        out = out.replace("{" + key + "}", shown)
    return out


# ============ 5 个内置骨架 ============ #
# ⚠️ 每个 build() 的表达式都是**逐字照抄**迁移前的 lambda, 只把字面量换成参数。
#    改动这里的比较运算符/默认兜底值 = 悄悄改变了合规判定, 必须配回归用例。
#    尤其是 `ctx.get(字段, 兜底)` 的兜底值: 它决定"上下文缺字段"时的松紧方向,
#    历史上 PR 值缺失时按 5 (最严) 处理是有意为之, 不要"顺手"改成 0。

def _build_risk_match(params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
    # 无参数骨架: 判定就是"客户等级 >= 产品等级", 没有阈值可调
    return lambda ctx: (ctx.get("user_risk_level_num", 0)
                        >= ctx.get("product_risk_level_num", 5))


def _build_conservative_protection(
        params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
    level = params["protected_level"]

    def condition(ctx):
        return not (ctx.get("user_risk_level_num", 0) <= level
                    and ctx.get("product_risk_level_num", 5) > level)
    return condition


def _build_liquidity_match(
        params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
    max_days = params["max_hold_days"]
    open_types = tuple(params["blocked_open_types"])
    prefixes = tuple(params["blocked_liquidity_prefixes"])

    def condition(ctx):
        return not (
            ctx.get("has_emergency_need", False)
            and (
                (ctx.get("product_min_hold_days") or 0) > max_days
                or ctx.get("product_open_type") in open_types
                or str(ctx.get("product_liquidity") or "").startswith(prefixes)
            )
        )
    return condition


def _build_concentration_limit(
        params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
    max_ratio = params["max_ratio"]
    return lambda ctx: ctx.get("recommended_ratio", 0) <= max_ratio


def _build_no_guarantee(
        params: Dict[str, Any]) -> Callable[[Dict[str, Any]], bool]:
    forbidden = tuple(params["forbidden_words"])
    return lambda ctx: not any(
        word in ctx.get("recommendation_text", "") for word in forbidden)


SKELETONS: Dict[str, Skeleton] = {s.key: s for s in (
    Skeleton(
        key="RISK_MATCH",
        label="风险等级匹配",
        description="用户风险等级必须 >= 产品风险等级",
        default_severity="block",
        params=(),
        build=_build_risk_match,
        message_template="产品风险等级超出用户承受范围，禁止推荐",
        summary_template="客户风险等级 >= 产品风险等级",
        default_source="监管口径：投资者适当性（风险承受能力与产品风险等级匹配）；"
                       "文号待合规部门确认",
        builtin_rule_id="RISK_MATCH",
        sort_order=10,
    ),
    Skeleton(
        key="CONSERVATIVE_PROTECTION",
        label="谨慎型客户保护",
        description="低风险承受客户仅可配置同档产品（不得跨档）",
        default_severity="block",
        params=(
            ParamSpec(
                name="protected_level", label="受保护档位", kind="int",
                default=1, min=1, max=5,
                help="该档及以下的客户不允许购买更高风险等级的产品。"
                     "1=PR1(谨慎型)", unit="档"),
        ),
        build=_build_conservative_protection,
        message_template="谨慎型 (PR{protected_level}) 客户仅可配置 "
                         "PR{protected_level} 产品",
        summary_template="PR{protected_level} 客户不得超过 PR{protected_level} 档",
        default_source="监管口径：投资者适当性（不得向低风险承受能力客户"
                       "销售高风险等级产品）；文号待合规部门确认",
        builtin_rule_id="CONSERVATIVE_PROTECTION",
        sort_order=20,
    ),
    Skeleton(
        key="LIQUIDITY_MATCH",
        label="流动性匹配",
        description="应急资金需求客户不应被推荐锁定期过长的产品",
        default_severity="warning",
        params=(
            ParamSpec(
                name="max_hold_days", label="最长可接受锁定期", kind="int",
                default=30, min=0, max=3650,
                help="客户有应急资金需求时，最短持有天数超过该值即告警", unit="天"),
            ParamSpec(
                name="blocked_open_types", label="受限运作方式", kind="str_list",
                default=["定期开放", "投资周期"],
                help="命中这些运作方式的产品视为锁定期较长"),
            ParamSpec(
                name="blocked_liquidity_prefixes", label="受限流动性编码前缀",
                kind="str_list",
                default=["OD", "CY"],
                help="T0=每日开放 / T{n}=最短持有 n 天 / OD{m}=定期开放 m 月 / "
                     "CY{m}=投资周期 m 月；前缀命中即视为定期类"),
        ),
        build=_build_liquidity_match,
        message_template="客户有应急资金需求，但产品锁定期较长",
        summary_template="应急需求客户 + 最短持有 > {max_hold_days} 天，"
                         "或运作方式 ∈ {blocked_open_types}，"
                         "或流动性编码前缀 ∈ {blocked_liquidity_prefixes}",
        default_source="内部经验值（无监管出处，阈值由业务自定）",
        builtin_rule_id="LIQUIDITY_MATCH",
        sort_order=30,
    ),
    Skeleton(
        key="CONCENTRATION_LIMIT",
        label="持仓集中度限制",
        description="单一产品推荐占比不得超过总资产的指定比例",
        default_severity="warning",
        params=(
            ParamSpec(
                name="max_ratio", label="单一产品占比上限", kind="ratio",
                default=0.3, min=0.0, max=1.0,
                help="按总资产计的单一产品推荐占比上限，超过即告警", unit="%"),
        ),
        build=_build_concentration_limit,
        message_template="推荐金额占比过高，建议分散配置",
        summary_template="单一产品占比 <= {max_ratio}",
        default_source="内部经验值（无监管出处，阈值由业务自定）",
        builtin_rule_id="CONCENTRATION_LIMIT",
        sort_order=40,
    ),
    Skeleton(
        key="NO_GUARANTEE",
        label="禁止承诺收益",
        description="推荐话术中不得包含保本保收益表述",
        default_severity="block",
        params=(
            ParamSpec(
                name="forbidden_words", label="违规话术词表", kind="str_list",
                default=["保证收益", "保本保息", "稳赚", "零风险"],
                help="推荐话术中出现任一即阻断。留空会报错——"
                     "空词表等于这条闸门失效"),
        ),
        build=_build_no_guarantee,
        message_template="推荐内容包含违规承诺收益表述",
        summary_template="话术不得包含：{forbidden_words}",
        default_source="监管口径：禁止承诺保本保收益（资管新规后无保本产品）；"
                       "文号待合规部门确认",
        builtin_rule_id="NO_GUARANTEE",
        sort_order=50,
    ),
)}

#: 内置规则的展示顺序 —— 代码兜底与 DB 播种**共用这一份**数据
BUILTIN_SKELETON_ORDER: Tuple[str, ...] = (
    "RISK_MATCH", "CONSERVATIVE_PROTECTION", "LIQUIDITY_MATCH",
    "CONCENTRATION_LIMIT", "NO_GUARANTEE",
)


# 规则的规范形态                                                                #
def builtin_rule_rows() -> List[Dict[str, Any]]:
    """内置 5 条的规范形态 (dict) —— **单一事实来源**.

    代码兜底 (``create_default_rules()``) 与数据库空表播种都用它, 于是
    "DB 里的内置规则"和"连不上库时用的内置规则"结构上不可能漂移。
    """
    rows: List[Dict[str, Any]] = []
    for key in BUILTIN_SKELETON_ORDER:
        sk = SKELETONS[key]
        rows.append({
            "rule_id": sk.builtin_rule_id or sk.key,
            "name": sk.label,
            "description": sk.description,
            "skeleton": sk.key,
            "params": sk.defaults(),
            "severity": sk.default_severity,
            "enabled": True,
            "source": sk.default_source,
            "builtin": True,
            "sort_order": sk.sort_order,
            "effective_from": None,
            "effective_until": None,
            "updated_by": "",
            "updated_at": None,
        })
    return rows


def rule_from_row(row: Dict[str, Any]) -> Rule:
    """DB 行 / 规范 dict → ``Rule`` (condition 由骨架按参数现场构建).

    骨架被删掉 (代码回滚了但 DB 还留着新骨架的规则) 时抛 ``KeyError`` ——
    由调用方决定跳过还是整库降级, 不在这一层吞掉。
    """
    skeleton = SKELETONS[str(row.get("skeleton") or "")]
    params = skeleton.normalize_params(row.get("params") or {})
    return Rule(
        rule_id=str(row["rule_id"]),
        name=str(row.get("name") or skeleton.label),
        description=str(row.get("description") or ""),
        severity=_severity_of(row.get("severity"), skeleton.default_severity),
        condition=skeleton.build(params),
        error_message=str(row.get("error_message")
                          or skeleton.message_for(params)),
        enabled=bool(row.get("enabled", True)),
        effective_from=row.get("effective_from") or _EPOCH,
        effective_until=row.get("effective_until") or None,
        # 回填参数与骨架 key —— 判定逻辑已由上面的闭包捕获, 这两个字段是给
        # **规则库之外的消费方**回读配置用的 (见 Rule.params 的注释)。
        params=params,
        skeleton=skeleton.key,
    )


def validate_rule_id(rule_id: Any) -> str:
    """规则标识合法性 —— 同时也是它能否安全出现在 URL 路径里的保证.

    **不自动转大写**: 静默把 ``my_rule`` 存成 ``MY_RULE`` 会让人对不上号
    (列表里显示的名字和刚才输入的不一样)。宁可当场报错让人改。
    """
    rid = str(rule_id or "").strip()
    if not RULE_ID_RE.match(rid):
        raise ParamError(
            "规则标识需为大写字母开头、仅含大写字母/数字/下划线，长度 3~48 "
            f"（收到 {rid or '空值'!r}）")
    return rid


def _severity_of(raw: Any, fallback: str) -> RuleSeverity:
    """级别取值校验 —— 认不出来就**报错**, 不静默降级成 warning.

    静默降级会把一条本该 BLOCK 的规则变成可放行, 属于"闸门悄悄松开"。
    """
    key = str(raw or "").strip().lower()
    if not key:
        return RuleSeverity(fallback)
    if key not in SEVERITIES:
        raise ParamError(f"级别只能是 {' / '.join(SEVERITIES)}，收到 {raw!r}")
    return RuleSeverity(key)


def normalize_rule_payload(payload: Dict[str, Any], *,
                           rule_id: Optional[str] = None,
                           require_id: bool = False) -> Dict[str, Any]:
    """校验并归一化一条规则的写入载荷 (新增/修改共用).

    只接受白名单字段; 未知字段**报错**——静默忽略会造出"保存成功了但没生效"。
    """
    if not isinstance(payload, dict):
        raise ParamError("规则载荷必须是对象")
    allowed = {"rule_id", "name", "description", "skeleton", "params",
               "severity", "enabled", "source", "sort_order",
               "effective_from", "effective_until", "error_message"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ParamError(f"不认识的字段: {', '.join(unknown)}")

    skey = str(payload.get("skeleton") or "").strip()
    if skey not in SKELETONS:
        raise ParamError(
            f"判定骨架 {skey!r} 不存在。可用骨架: {', '.join(SKELETONS)}")
    skeleton = SKELETONS[skey]

    out: Dict[str, Any] = {"skeleton": skey}

    rid = rule_id or payload.get("rule_id")
    if rid or require_id:
        out["rule_id"] = validate_rule_id(rid)
    elif rid is None and require_id:
        raise ParamError("缺少规则标识")

    name = str(payload.get("name") or "").strip() or skeleton.label
    if len(name) > MAX_NAME_LEN:
        raise ParamError(f"规则名称最多 {MAX_NAME_LEN} 字")
    out["name"] = name

    desc = str(payload.get("description") or "").strip()
    if len(desc) > MAX_DESC_LEN:
        raise ParamError(f"规则说明最多 {MAX_DESC_LEN} 字")
    out["description"] = desc

    src = str(payload.get("source") or "").strip()
    if len(src) > MAX_SOURCE_LEN:
        raise ParamError(f"依据出处最多 {MAX_SOURCE_LEN} 字")
    out["source"] = src

    out["params"] = skeleton.normalize_params(payload.get("params"))
    out["severity"] = _severity_of(payload.get("severity"),
                                   skeleton.default_severity).value
    out["enabled"] = bool(payload.get("enabled", True))

    out["sort_order"] = _normalize_sort_order(
        payload.get("sort_order", skeleton.sort_order))

    out["effective_from"], out["effective_until"] = _normalize_window(
        payload.get("effective_from"), payload.get("effective_until"))

    # 违规提示**默认留空**, 空 = "按骨架用当前参数渲染".
    # 不留存渲染结果: 否则把 protected_level 从 1 改成 2 之后, 提示文案还停在
    # "PR1 客户仅可配置 PR1 产品" —— 界面上看着像规则没生效。只有管理员**显式**
    # 写了自定义文案才落库。
    msg = str(payload.get("error_message") or "").strip()
    if len(msg) > MAX_DESC_LEN:
        raise ParamError(f"违规提示最多 {MAX_DESC_LEN} 字")
    out["error_message"] = msg
    return out


def _normalize_sort_order(raw: Any) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 100
    try:
        iv = int(float(raw))
    except (TypeError, ValueError):
        raise ParamError(f"排序值必须是整数，收到 {raw!r}") from None
    if not (0 <= iv <= 9999):
        raise ParamError("排序值需在 0~9999 之间")
    return iv


def _normalize_window(from_raw: Any, until_raw: Any):
    """生效窗口 —— 两者可空; 都填时必须 起 <= 止."""
    start = _parse_dt(from_raw, "生效起")
    end = _parse_dt(until_raw, "生效止")
    if start and end and start > end:
        raise ParamError("生效起时间不能晚于生效止时间")
    return start, end


def _parse_dt(raw: Any, label: str):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if hasattr(raw, "year") and hasattr(raw, "hour"):
        return raw
    text = str(raw).strip().replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ParamError(f"{label}时间格式无法识别，请用 2026-09-17 18:00 这样的写法")


def skeleton_catalog() -> List[Dict[str, Any]]:
    """骨架清单 —— 前端"新增规则"表单据此渲染."""
    return [SKELETONS[k].to_api() for k in BUILTIN_SKELETON_ORDER]


def get_skeleton(key: Any) -> Optional[Skeleton]:
    return SKELETONS.get(str(key or "").strip())
