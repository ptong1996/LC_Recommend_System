# _*_ coding : utf-8 _*_
# @Time : 2026/7/30 14:51
# @Author : pengtong
# @File : rule_engine
# @Project : finance_recommendation


"""
规则引擎 - 处理合规约束和业务规则
设计原则: 规则可配置、可热更新、可审计
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Dict, Callable, Optional, Any
from enum import Enum


class RuleSeverity(Enum):
    """规则严重级别"""
    BLOCK = "block"        # 阻断 - 违反则禁止推荐
    WARNING = "warning"    # 警告 - 违反则标记风险
    INFO = "info"          # 信息 - 仅记录


@dataclass
class RuleResult:
    """规则执行结果"""
    rule_id: str
    rule_name: str
    passed: bool
    severity: RuleSeverity
    message: str = ""
    details: Dict = field(default_factory=dict)


@dataclass
class Rule:
    """规则定义"""
    rule_id: str
    name: str
    description: str
    severity: RuleSeverity
    condition: Callable[[Dict[str, Any]], bool]  # 返回True表示通过
    error_message: str = ""
    enabled: bool = True
    effective_from: datetime = field(default_factory=datetime.now)
    effective_until: Optional[datetime] = None

    #: 归一化后的规则参数 (阈值 / 词表) —— 由 ``rule_skeletons.rule_from_row`` 回填.
    #:
    #: 判定逻辑的闭包在构造时已经**捕获**了这些参数, 所以这里再存一份**不影响判定**。
    #: 存它的唯一目的是让**消费方能回读配置**: 例如 ``ComplianceAgent`` 的话术审查
    #: 需要取 NO_GUARANTEE 的 ``forbidden_words`` —— 界面上把词表改严之后, 话术审查
    #: 必须跟着变, 否则就是"保存成功但设了个寂寞"(v0.11.1 / P1-2)。
    params: Dict[str, Any] = field(default_factory=dict)
    #: 判定骨架 key (RISK_MATCH / NO_GUARANTEE / ...) —— 说明这条规则的判定逻辑出处
    skeleton: str = ""

    def evaluate(self, context: Dict[str, Any]) -> RuleResult:
        """执行规则评估"""
        if not self.enabled:
            return RuleResult(
                rule_id=self.rule_id,
                rule_name=self.name,
                passed=True,
                severity=self.severity,
                message="规则已禁用"
            )

        now = datetime.now()
        if now < self.effective_from:
            return RuleResult(self.rule_id, self.name, True, self.severity, "规则未生效")
        if self.effective_until and now > self.effective_until:
            return RuleResult(self.rule_id, self.name, True, self.severity, "规则已过期")

        try:
            passed = self.condition(context)
        except Exception as e:
            # BLOCK 级异常 → passed=False (安全方向: 宁杀错不放过);
            # WARNING/INFO 级异常 → passed=True (降级放行, 避免规则引擎故障
            # 导致假阳性告警——只记 message 不阻断推荐).
            is_block = self.severity == RuleSeverity.BLOCK
            return RuleResult(
                rule_id=self.rule_id,
                rule_name=self.name,
                passed=not is_block,
                severity=self.severity,
                message=f"规则执行异常: {str(e)}"
            )

        return RuleResult(
            rule_id=self.rule_id,
            rule_name=self.name,
            passed=passed,
            severity=self.severity,
            message="" if passed else self.error_message
        )


class RuleEngine:
    """规则引擎"""

    def __init__(self, execution_log_max: int = 2000):
        self._rules: Dict[str, Rule] = {}
        self._execution_log: List[Dict] = []
        # 执行日志上限 — 防止长跑进程内存只增不减 (CODE_REVIEW 内存泄漏).
        # 每次评估都会 append 一条, 不截断的话服务跑几天就几万条堆在内存里.
        self._execution_log_max: int = max(100, int(execution_log_max))

    def register_rule(self, rule: Rule):
        """注册规则"""
        self._rules[rule.rule_id] = rule

    def unregister_rule(self, rule_id: str):
        """注销规则"""
        self._rules.pop(rule_id, None)

    def replace_all(self, rules: List[Rule]) -> int:
        """**原地**替换全部规则, 返回替换后的条数.

        为什么不干脆换一个新 ``RuleEngine``: ``ComplianceAgent`` 在构造时就持有
        引擎引用 (``api/server.py`` 装配时注入), 换实例会让 agent 继续用旧规则 ——
        表现是"规则改了但推荐结果没变", 排查起来很费劲 (同类坑见
        ``tools/vector_store`` 里"重建 collection 而不是换实例")。
        执行日志 ``_execution_log`` 刻意保留, 它记录的是历史, 不该随配置清空。
        """
        new_rules = {r.rule_id: r for r in rules}
        # 原子换引用 —— **不要**写成 ``self._rules.clear()`` + ``update()``:
        # 那两步之间 ``self._rules`` 是一个空 dict, 而 ``evaluate_all()`` 正在
        # 并发迭代它 (``for rule in self._rules.values()``)。若恰好撞上这个窗口,
        # 本次推荐会看到**零规则** → ``has_blocking_violation()`` 恒为 False
        # → 本应被阻断的产品被**静默放行**, 且不留任何痕迹。窗口是微秒级, 但这是
        # 合规闸门, "偶尔放行一次不合规产品"的代价远高于一行代码的复杂度。
        # (换引用后并发读方迭代的是旧 dict —— ``for x in d.values()`` 在进入循环时
        #  就绑定了那个 view, 所以行为等价, 只是不再有空窗。)
        self._rules = new_rules
        return len(self._rules)

    @property
    def rules(self) -> List[Rule]:
        """当前规则的只读快照 (按注册顺序)."""
        return list(self._rules.values())

    @property
    def enabled_count(self) -> int:
        """参与评估的规则条数 —— 为 0 意味着"推荐完全不设防", 必须显式告警."""
        return sum(1 for r in self._rules.values() if r.enabled)

    def params_of(self, rule_id: str,
                  default: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """按标识回读某条规则的参数 (取不到返回 ``default``).

        给**规则库之外的消费方**用: 例如话术审查要取 NO_GUARANTEE 的违规词表,
        不能只依赖骨架内部的闭包 —— 那样"页面改了参数"就只有规则自己知道。
        返回值是浅拷贝, 调用方改它不会污染引擎里的规则。
        """
        rule = self._rules.get(rule_id)
        if rule is None:
            return default
        return dict(rule.params or {})

    def evaluate_all(self, context: Dict[str, Any]) -> List[RuleResult]:
        """执行所有规则评估"""
        results = []
        for rule in self._rules.values():
            result = rule.evaluate(context)
            results.append(result)
            self._execution_log.append({
                "timestamp": datetime.now().isoformat(),
                "rule_id": rule.rule_id,
                "passed": result.passed,
                "context_keys": list(context.keys())
            })
        # 截断: 超过上限就丢掉最旧的, 保留最近 _execution_log_max 条.
        if len(self._execution_log) > self._execution_log_max:
            del self._execution_log[:len(self._execution_log) - self._execution_log_max]
        return results

    def has_blocking_violation(self, results: List[RuleResult]) -> bool:
        """是否存在阻断级违规"""
        return any(
            not r.passed and r.severity == RuleSeverity.BLOCK
            for r in results
        )

    def get_warnings(self, results: List[RuleResult]) -> List[RuleResult]:
        """获取所有警告"""
        return [r for r in results if not r.passed and r.severity == RuleSeverity.WARNING]

    @property
    def rule_count(self) -> int:
        return len(self._rules)


# ============ 预定义金融合规规则 (已迁到规则库) ============ #

def create_default_rules() -> List[Rule]:
    """**内置**默认合规规则集 (5 条) —— 由规则骨架 + 默认参数生成.

    v0.10.0 起规则的**定义**搬到了 ``tools/rule_skeletons.py`` + 数据库
    (``compliance_rule`` 表), 这里退化成一层入口:

    · 连不上规则库 / 库为空 / 库里的规则全认不出来 → 用这份兜底, 并在
      ``/api/runtime_mode`` 的 ``rule_source`` 如实标注 ``builtin-fallback``
      或 ``builtin-empty-guard`` (绝不静默 —— 参考 LLM 降级那套约定);
    · 数据库空表播种也用它, 于是"库里的内置规则"与"代码兜底"不会漂移。

    函数内 import 是为了打破循环: ``rule_skeletons`` 需要 ``Rule`` /
    ``RuleSeverity``, 而本模块只需要它的 ``builtin_rule_rows`` —— 模块级
    互相 import 会在 ``import tools.rule_engine`` 时直接炸掉。
    同款处理见 ``api/deps.py`` 里 ``client_ip`` 的延迟导入。
    """
    from tools.rule_skeletons import builtin_rule_rows, rule_from_row
    return [rule_from_row(row) for row in builtin_rule_rows()]
