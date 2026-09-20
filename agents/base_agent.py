# _*_ coding : utf-8 _*_
# @Time : 2026/7/30 14:52
# @Author : pengtong
# @File : base_agent
# @Project : finance_recommendation


"""
Agent基类 - 定义智能体的标准接口和生命周期
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Any, Optional, List
from enum import Enum


class AgentStatus(Enum):
    """Agent状态"""
    IDLE = "idle"
    PROCESSING = "processing"
    COMPLETED = "completed"
    ERROR = "error"


@dataclass
class AgentContext:
    """Agent执行上下文 - 在Agent间传递"""
    session_id: str
    user_id: str
    input_data: Dict[str, Any] = field(default_factory=dict)
    shared_state: Dict[str, Any] = field(default_factory=dict)  # 共享状态
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=datetime.now)


@dataclass
class AgentOutput:
    """Agent输出"""
    agent_name: str
    status: AgentStatus
    result: Dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    reasoning: str = ""
    errors: List[str] = field(default_factory=list)
    execution_time_ms: float = 0.0


class BaseAgent(ABC):
    """智能体抽象基类.

    合约属性:
        READS    子类需要从 shared_state 读到的 key (用于 self._check_reads)
        WRITES   子类会写入 shared_state 的 key 列表 (声明式)

    子类实现 execute() 时应通过 self.Contract.on_write(key, value)
    自动登记写入 — 但这对性能有影响, 在生产环境通过 enable_contract=False 关掉.
    """

    # 默认合同: 子类应该覆盖
    READS: List[str] = []
    WRITES: List[str] = []

    def __init__(self, name: str, config: Optional[Dict] = None,
                 enable_contract: bool = True):
        self.name = name
        self.config = config or {}
        self.status = AgentStatus.IDLE
        self._execution_count = 0
        self.enable_contract = enable_contract
        # 记录实际写到 shared_state 的 key (供事后审计 / 前端展示)
        self.last_written: List[str] = []

    def _check_reads(self, state: Dict[str, Any]):
        """运行时读入校验: 声明的 READS 必须都在 state 里.

        缺失时不抛错, 只打 logger; 真正依赖缺失 key 的代码自然会 KeyError.
        """
        import logging
        log = logging.getLogger("lc_recommend_system.contract")
        missing = [k for k in self.READS if k not in state]
        if missing:
            log.warning("[Contract:%s] READS missing keys: %s", self.name, missing)

    def record_write(self, state: Dict[str, Any], key: str, value: Any):
        """标准化写入 - 自动记入 self.last_written, 便于事后审计."""
        state[key] = value
        if key not in self.last_written:
            self.last_written.append(key)

    @abstractmethod
    def execute(self, context: AgentContext) -> AgentOutput:
        """执行Agent逻辑 - 子类必须实现"""
        pass

    def pre_execute(self, context: AgentContext) -> bool:
        """前置检查 - 返回False则跳过执行"""
        return True

    def post_execute(self, context: AgentContext, output: AgentOutput):
        """后置处理"""
        pass

    def run(self, context: AgentContext) -> AgentOutput:
        """标准执行流程"""
        import time
        start = time.time()
        self._execution_count += 1
        # 重置审计
        self.last_written = []

        # 声明式 contract 校验
        if self.enable_contract:
            self._check_reads(context.shared_state)

        # 前置检查
        if not self.pre_execute(context):
            return AgentOutput(
                agent_name=self.name,
                status=AgentStatus.COMPLETED,
                result={},
                reasoning="前置检查未通过，跳过执行"
            )

        self.status = AgentStatus.PROCESSING
        try:
            output = self.execute(context)
            output.execution_time_ms = (time.time() - start) * 1000
            self.status = AgentStatus.COMPLETED
        except Exception as e:
            output = AgentOutput(
                agent_name=self.name,
                status=AgentStatus.ERROR,
                errors=[str(e)],
                execution_time_ms=(time.time() - start) * 1000
            )
            self.status = AgentStatus.ERROR

        # 后置处理
        self.post_execute(context, output)
        return output

    @property
    def execution_count(self) -> int:
        return self._execution_count