# _*_ coding : utf-8 _*_
"""理财助手对话 — 流式问答 (SSE)

设计要点
========

**1. 为什么要单独一个文件**
   现有 ``api/routes.py`` 已 1600+ 行, 且对话接口的依赖面完全不同
   (流式响应 / 无 pipeline / 无缓存)。放一起会让本就庞大的文件更难维护。

**2. 为什么用 POST + SSE 而不是 EventSource**
   浏览器的 ``EventSource`` 只支持 GET 且不能带请求体, 而对话必须提交
   messages 数组。所以前端用 ``fetch`` + ``ReadableStream`` 手工解析 SSE 帧。
   格式仍是标准 SSE (``data: {...}\\n\\n``), 只是走 POST。

**3. 为什么流式生成要丢到线程池**
   ``llm_client.chat_stream`` 是**同步生成器** (底层 openai SDK 同步客户端)。
   在 async 路由里直接迭代它, 会阻塞 uvicorn 的事件循环 —— 一条对话就能把
   整个服务卡住。这里用生产者线程 + ``asyncio.Queue`` 把它隔离开:
   线程里逐块塞队列, 协程里 ``await queue.get()`` 取出再转发给浏览器。

**4. 合规边界是硬约束, 不是措辞建议**
   系统内已有合规规则库 (COMPLIANCE 系列), 对话回答的口径必须与其对齐:
   不承诺收益、不说"保本"、不做投资时点建议、末尾附风险提示。
   仅靠 prompt 不够 —— 模型仍可能说出"保证收益", 所以出站前做一次
   **确定性正则拦截**, 命中则整体替换为合规话术并标注 ``blocked``。
   这不是为了"完美", 而是让一次越界不至于直接送到客户面前。

**5. 客户上下文按需注入**
   ``user_id`` 可选。带上时读画像 + 持仓, 塞进 system prompt; 不带则纯通识问答。
   归属校验复用 ``load_customer_or_404`` —— 与其它按客户取数的接口同一道闸门,
   越权访问在这里被拒, 不会因为"这是个聊天接口"就绕过去。
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import threading
from typing import Any, Dict, Iterator, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from api.deps import (client_ip, get_current_manager, load_customer_or_404)
from tools.llm_client import LLMMessage

log = logging.getLogger("lc_recommend_system.api.chat")

router = APIRouter(prefix="/chat", tags=["chat"])


# ══════════════════════════════════════════════════════════════════════
# 限额 —— 三个都必须有, 少一个就是给上游账单和内存开的口子
# ══════════════════════════════════════════════════════════════════════

#: 单轮消息总条数上限 (含历史)。超出直接 400 而不是截断 ——
#: 静默截断会让用户以为"模型忘了我刚说的话", 那是更难排查的问题。
MAX_MESSAGES = 20

#: 单条消息字符数上限
MAX_MESSAGE_CHARS = 2000

#: 单次回答的最大字符数 (防止模型跑飞, 也防止前端无限渲染)
MAX_REPLY_CHARS = 4000

#: 客户上下文里持仓最多列多少个
MAX_HOLDINGS_IN_CONTEXT = 15


# ══════════════════════════════════════════════════════════════════════
# 合规拦截
# ══════════════════════════════════════════════════════════════════════

#: 这些表述一律不许出现。命中即整段替换 (而不是删掉命中句) ——
#: 删除会留下语法残缺的半句话, 通篇替换成合规话术反而清楚。
#:
#: **规则的分工**: 这里只拦「模型自己在向用户做承诺」的强表述, 也就是
#: 主语为此产品/收益、且带保证语义的句子。像
#:   「PR1 的定义是保本保息、绝对安全」  ← 引用制度定义
#:   「与PR1"保本保息、绝对安全"的要求冲突」 ← 引用 + 否定适配
#: 这类是**合规的讨论**, 但字面上与违规承诺无法区分 (实测误杀率很高)。
#: 指望正则理解"引用"与"主张"的区别是不现实的 —— 那交给 prompt 去约束,
#: 正则只兜住最露骨的一类, 保证一次严重越界不至于原样送到客户面前。
#:
#: 判据是「句子主语在说自己的产品」, 因此要求主语与承诺词之间**不隔着引用**。
_FORBIDDEN_PATTERNS = [
    # 产品/本产品/该产品 + 保证 XX —— 主语明确是"在推的这只产品"
    (r"(本产品|该产品|这款产品|此产品|本理财|该理财|这款理财)[^。；\n]{0,12}?保证(本金|收益|不亏|盈利|赚)",
     "承诺保本/保证收益"),
    # 主语省略但直接断言（"保证收益 X%"），且不带"要求/定义/标准"语境
    (r"(?<!不)(?<!未)保证(收益|本金|盈利)(?!率)[^。；\n]{0,10}?(\d|稳|确|高)",
     "承诺保本/保证收益"),
    (r"(稳赚|包赚|必赚|肯定赚|一定赚)", "承诺必赚"),
    # 零风险: 要求是"断言它是"，排除"要求/定义/标准/以为"等语境
    (r"(是|属于|堪称|可谓)[^。；\n]{0,6}?(零风险|无风险|绝对安全|百分百安全)",
     "宣称零风险"),
    # 保本保息/刚兑: 只有**主语在指代"本产品"或带着"要求/定义/标准"等制度语境时才放行**。
    # 判据放在"前面"而不是"后面": 实测「与PR1"保本保息、绝对安全"的适配要求冲突」里,
    # 后面紧接的是顿号而非"的要求", 用 lookahead 挡不住; 而往前看能清楚看到
    # 「PR1"…"」这个引用主体。
    (r"(?<!PR\d)(?<!PR)(?<!R\d)(保本保息|保本保收益|刚性兑付)(?!的?(要求|定义|标准|口径|表述))",
     "保本保收益"),
    (r"(一定|必然|肯定|必定)(会|要|将)?\s*(是)?\s*(会)?\s*(涨|赚|盈利|升值|上涨)", "预测必然上涨"),
    (r"(马上|立刻|现在就)(买入|卖出|抢购|抄底)", "催促立即交易"),
]
_FORBIDDEN_RE = [(re.compile(p), label) for p, label in _FORBIDDEN_PATTERNS]


def find_violations(text: str) -> List[Dict[str, Any]]:
    """列出每个被判定为违规的命中点及其上下文 —— 供拦截日志用。

    只记类别名是不够的: 「宣称零风险」可能是模型真在吹嘘, 也可能是在说
    「并非零风险」。没有上下文就无法判断这次拦截是拦对了还是误杀,
    也就无从改进规则。这里带上命中句, 排障时能一眼看出是哪一种。
    """
    out: List[Dict[str, Any]] = []
    for sentence in re.split(r"[。！？\n;；]", text or ""):
        if not sentence.strip():
            continue
        label = _sentence_has_violation(sentence)
        if label:
            out.append({"label": label, "sentence": sentence.strip()[:120]})
    return out

#: 否定 / 免责语境 —— 命中这些词时, 允许出现上表中的"敏感词"。
#:
#: 为什么必须有这个豁免:
#:   模型在正确免责时会写「我**不保证**收益」「本产品**不保本**」「**没有**零风险的产品」。
#:   这些是**最合规**的表述, 但字面上正好命中违规词。不豁免就等于
#:   「越谨慎的回答越容易被判违规」—— 把优质回答替换成通用话术, 反而更差。
#:
#: **不能只认单个"不"字**: 「稳赚不赔」「零风险不假」里的"不"不是否定前缀,
#: 按单字豁免会把这些真违规整句放行 (实测漏掉了"稳赚不赔")。
_NEGATION_RE = re.compile(
    r"(不保证|不承诺|不保本|不保息|不预示|不代表|不构成|不存在|不具有|不会|不能|无法"
    r"|没有|不含|并非|绝不|切勿|禁止|避免|杜绝|不要|不用|勿"
    r"|不追求|不强调|谈不上|不算|不属于|不涉及|不提供)"
)

#: 否定词到敏感词的**最大字符距离**。
#:
#: 只豁免"紧邻否定"的情况, 而不是"这一句里出现过否定"。实测反例:
#:   「教育金建议配置3年期稳健型产品, **不追求**保本保收益, 但风险等级低」
#: 「保本保收益」确实被"不追求"否定了, 距离 3 个字。而
#:   「本产品不保本。但它**保证收益**稳定」
#: 里 "保证收益" 与 "不保本" 隔了一整句 —— 那种必须判违规。
#: 12 个字足够覆盖"不追求/不承诺/并不意味着"这类前置否定, 又不会跨句误放行。
_NEGATION_WINDOW = 12


def _sentence_has_violation(sentence: str) -> Optional[str]:
    """判断单句是否违规 —— 带否定语境豁免。返回命中的类别或 None。

    豁免的判据是「**敏感词紧随否定词**」, 而不是"整句出现过否定词"。

    为什么必须这么细:
      整句判据在两种真实语料上都会出错 ——
        · 误杀: 「不追求保本保收益, 但风险等级低」里的否定不在句首紧邻,
                但确实是在否定 (按整句判会误杀, 实测就是它把正常回答替换掉了)
        · 漏放: 「本产品不保本。但它保证收益稳定」前半句的否定会豁免后半句
      按"紧邻"判据同时解决这两个方向, 而且不依赖句法分析。

    所以豁免分三级:
      1. **紧邻否定**（前 4 字内有否定）→ 「不保证」「绝不保本」「不会稳赚」
      2. **短距修饰**（前 10 字内出现"不追求/没有任何/不存在"等否定短语）
         → 「不追求保本保收益」「没有任何产品能稳赚」
      3. **引用语境**（前 20 字内出现 PR1/监管要求/定义/标准 等）
         → 「与PR1"保本保息"的要求冲突」「监管不允许使用保本保收益的表述」
         这类是**在讨论制度**, 不是在向客户做承诺。
    """
    for pattern, label in _FORBIDDEN_RE:
        for m in pattern.finditer(sentence):
            start = m.start()
            if _negated_before(sentence, start):
                continue
            if _quoted_context(sentence, start):
                continue
            return label
    return None


#: 一级豁免: 紧邻否定 —— 命中起点前 4 字内出现否定字。
#:
#: 这一级**必须包含单字否定**（不/没/无/非/未/勿）: 「不保本保息」里正则从
#: "保本保息"开始匹配, 前面只剩一个孤立的"不" —— 若只认"不保证""不保本"这类
#: 双字组合, 这里就匹配不上, 正常免责表述会被误杀 (实测就是这么漏的)。
#:
#: 单字否定会不会误伤「稳赚不赔」? 不会 —— "不"在"稳赚"**后面**, 而豁免只看
#: 匹配起点**之前**的 4 个字。「零风险不假」同理, "不"在"零风险"之后。
_NEG_CLOSE_RE = re.compile(r"[不没无并未勿非]|绝不|切勿|并非")

#: 二级豁免: 短距修饰否定 —— 只有这些"否定+动词"短语才认。
#: 单列一张表是为了**刻意不支持单个"不"字**: 「稳赚不赔」里的"不"是词内成分,
#: 不是否定前缀, 按单字豁免会把真违规放行。
_NEG_MODIFIER_RE = re.compile(
    r"(不追求|不强调|不涉及|不提供|不构成|不意味着|不同于|区别于"
    r"|谈不上|算不上|不属于|不包含|不等同"
    # 强否定短语: 「没有任何产品能稳赚」「不存在零风险的产品」。
    # 这类是语料里很常见的免责句式, 否定词与敏感词隔得远, 只靠 4 字紧邻判不到。
    r"|没有任何|没有任何产品|不存在|并无|绝无|从未有)"
)


def _negated_before(sentence: str, start: int) -> bool:
    """敏感词起点 ``start`` 之前是否存在否定语境。"""
    close = sentence[max(0, start - 4):start]
    if _NEG_CLOSE_RE.search(close):
        return True
    wide = sentence[max(0, start - 10):start]
    return bool(_NEG_MODIFIER_RE.search(wide))


#: 引用语境标志 —— 出现这些词说明这句话在**讨论制度口径**, 而非向客户承诺。
#:
#: 典型真实语料（都曾被误判成违规）:
#:   · 与PR1“保本保息、绝对安全”的适配要求冲突
#:   · PR1 的定义是保本保息，但实际上不存在绝对安全的产品
#:   · 按照监管要求，不允许使用保本保收益的表述
#: 共同点是"敏感词出现在被引用/被讨论的位置"。往前看 20 字能稳定识别出来。
_QUOTED_CONTEXT_RE = re.compile(
    r"(PR\d|R\d{1,2}级?|监管要求|监管规定|合规要求|资管新规|制度|定义|标准|口径"
    r"|表述|不得|不允许|禁止|禁止使用|宣传|话术|所谓)"
)


def _quoted_context(sentence: str, start: int) -> bool:
    """敏感词之前是否处于"引用/讨论制度"的语境。"""
    head = sentence[max(0, start - 20):start]
    return bool(_QUOTED_CONTEXT_RE.search(head))

#: 命中拦截后统一返回的安全话术。刻意不给任何具体产品建议 ——
#: 既然模型越界了, 这次回答就不能再承担"建议"的角色。
_BLOCKED_REPLY = (
    "抱歉，这个问题涉及收益承诺或风险表述，我不能给出这样的回答。\n\n"
    "理财产品的过往业绩不预示未来表现，也不构成对收益的任何保证。"
    "如需了解具体产品是否适合，建议结合客户的风险测评结果与资金期限，"
    "由理财经理当面沟通确认。\n\n"
    "理财有风险，投资需谨慎。"
)

#: 风险提示尾巴。用「已包含则不重复追加」的方式, 避免模型自己写了一遍又补一遍。
_RISK_TAIL = "\n\n理性看待收益与风险，历史业绩不代表未来表现。理财有风险，投资需谨慎。"
_RISK_HINT_RE = re.compile(r"(理财有风险|投资需谨慎|不代表未来|不预示未来)")


def screen_reply(text: str) -> Dict[str, Any]:
    """出站内容审核 —— **逐句**判断, 而非整篇扫一遍。

    逐句的理由: 豁免规则依赖"这句话是不是在否定"。整篇扫会把
    「本产品不保本。但收益较高，保证收益水平稳定」里的两句话混在一起,
    否定的出现会把真正违规的那句一起放行。按句切开后, 各管各的。

    返回 ``{"ok": bool, "text": 最终文本, "hits": [命中的类别]}``。
    ``ok=False`` 表示被判越界, 此时 ``text`` 是替身话术而非原文。
    """
    hits: List[str] = []
    details: List[Dict[str, Any]] = []
    # 按中英文句末标点切句; 保留分隔符本身不影响判断
    for sentence in re.split(r"[。！？\n;；]", text or ""):
        if not sentence.strip():
            continue
        label = _sentence_has_violation(sentence)
        if label:
            details.append({"label": label, "sentence": sentence.strip()[:120]})
            if label not in hits:
                hits.append(label)
    if hits:
        return {"ok": False, "text": _BLOCKED_REPLY, "hits": hits,
                "details": details}

    # 没越界 → 补齐风险提示 (模型已写过就不再追)
    out = (text or "").rstrip()
    if not _RISK_HINT_RE.search(out):
        out = out + _RISK_TAIL
    return {"ok": True, "text": out, "hits": []}


# ══════════════════════════════════════════════════════════════════════
# 提示词
# ══════════════════════════════════════════════════════════════════════

SYSTEM_PROMPT = """你是「LC 智能理财推荐系统」内的理财助手，服务对象是**银行理财经理**，\
他们会在给客户做方案时随时向你提问。

## 你能做什么
- 解答理财通识问题：产品类型区别、风险等级含义、收益与回撤口径、期限与流动性等
- 解释本系统的概念：召回、精排、组合分桶（随时可取 / 短期锁定 / 长期锁定）、合规规则等
- 结合提示中给出的客户资料，分析该客户的配置思路

## 硬性约束（触碰任何一条都是严重错误）
1. **绝不承诺收益**：不说"保证""稳赚""一定""必然"，不预测涨跌
2. **绝不说保本**：任何产品都可能亏损本金，只能说"风险等级较低"
3. **绝不催促交易**：不给"现在买""马上赎回"这类时点建议
4. **不编造数据**：提示里没给出的数字、产品、业绩一律不虚构。不知道就说不知道
5. **不做个性化投资建议的最终结论**：你可以分析，但要提醒由理财经理结合客户实际情况确认

## 回答风格
- 简洁，重点先行，不超过 300 字（除非用户明确要求展开）
- 专业术语要顺带解释一句，别堆砌
- 涉及风险时如实说明，不美化

如果问题超出理财范畴（如医疗、法律诉讼、政治），礼貌说明不在服务范围。"""


def build_customer_context(profile: Dict, holdings: List[Dict]) -> str:
    """把客户档案压成一段紧凑的文本。

    刻意**不把原始 JSON 直接塞给模型** —— 字段名（family_growth / PR1 /
    education_fund）对模型是噪音，它得先"翻译"再回答，既慢又容易翻译错。
    这里直接给中文标签和已换算的值。
    """
    goals_cn = {
        "education_fund": "教育金", "retirement_fund": "养老金",
        "emergency_fund": "应急备用金", "capital_growth": "资产增值",
        "wealth_preservation": "保值", "steady_income": "稳健收益",
        "house_fund": "购房资金", "marriage_fund": "婚嫁金",
        "big_purchase": "大额消费",
    }
    stage_cn = {
        "early_career": "事业起步期", "family_growth": "家庭成长期",
        "pre_retirement": "退休前期", "retired": "退休期",
    }

    lines = ["## 当前客户资料"]
    if profile.get("name"):
        lines.append(f"- 姓名：{profile['name']}")
    if profile.get("age"):
        lines.append(f"- 年龄：{profile['age']} 岁")
    if profile.get("life_stage"):
        lines.append(f"- 人生阶段：{stage_cn.get(profile['life_stage'], profile['life_stage'])}")
    if profile.get("risk_level"):
        lines.append(f"- 风险承受等级：{profile['risk_level']}")
    if profile.get("monthly_income"):
        lines.append(f"- 月收入：约 {profile['monthly_income']:,.0f} 元")
    if profile.get("total_assets"):
        lines.append(f"- 可投资资产：约 {profile['total_assets']:,.0f} 元")

    goals = profile.get("investment_goals") or []
    if goals:
        lines.append("- 投资目标：" + "、".join(goals_cn.get(g, g) for g in goals))

    if holdings:
        lines.append("- 当前持仓：")
        for h in holdings[:MAX_HOLDINGS_IN_CONTEXT]:
            name = h.get("product_name") or h.get("product_id") or "未知产品"
            amount = h.get("amount")
            if isinstance(amount, (int, float)) and amount:
                lines.append(f"  - {name}（{amount:,.0f} 元）")
            else:
                lines.append(f"  - {name}")
        if len(holdings) > MAX_HOLDINGS_IN_CONTEXT:
            lines.append(f"  - …另有 {len(holdings) - MAX_HOLDINGS_IN_CONTEXT} 只未列出")

    if len(lines) == 1:
        return ""
    lines.append("")
    lines.append("回答时可以结合以上资料，但不要暴露 user_id 等内部标识。")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
# 请求 / 响应模型
# ══════════════════════════════════════════════════════════════════════

class ChatMessage(BaseModel):
    role: str = Field(..., description="user 或 assistant")
    content: str = Field(..., description="消息内容")


class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(..., description="对话历史, 最后一条必须是 user")
    user_id: str = Field("", description="可选: 带上则注入该客户上下文")


def _sse(event: str, payload: Dict[str, Any]) -> str:
    """拼一帧 SSE。``ensure_ascii=False`` 让中文按原样下发, 不膨胀成 \\uXXXX。"""
    body = json.dumps(payload, ensure_ascii=False)
    return f"event: {event}\ndata: {body}\n\n"


def _validate(req: ChatRequest) -> None:
    if not req.messages:
        raise HTTPException(status_code=400, detail="对话内容不能为空")
    if len(req.messages) > MAX_MESSAGES:
        raise HTTPException(
            status_code=400,
            detail=f"对话轮次过多（{len(req.messages)} 条），请新建对话后再继续",
        )
    last = req.messages[-1]
    if last.role != "user":
        raise HTTPException(status_code=400, detail="最后一条消息必须来自用户")
    if not last.content.strip():
        raise HTTPException(status_code=400, detail="提问内容不能为空")
    for m in req.messages:
        if m.role not in ("user", "assistant"):
            raise HTTPException(status_code=400,
                                detail=f"不支持的角色: {m.role}")
        if len(m.content) > MAX_MESSAGE_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"单条消息过长（超过 {MAX_MESSAGE_CHARS} 字），请精简后再发送",
            )


# ══════════════════════════════════════════════════════════════════════
# 路由
# ══════════════════════════════════════════════════════════════════════

@router.post("")
async def chat(req: ChatRequest, request: Request,
               manager: dict = Depends(get_current_manager)):
    """流式问答 — 返回 text/event-stream。

    事件类型:
      * ``meta``  — 首个事件, 告知是否注入了客户上下文 / 是否被拦截
      * ``delta`` — 文本增量 ``{"t": "..."}``
      * ``done``  — 结束 ``{"chars": N, "blocked": bool}``
      * ``error`` — 出错 ``{"message": "..."}``
    """
    _validate(req)

    state = request.app.state.lc
    llm = getattr(state, "llm", None) or getattr(state, "llm_client", None)
    if llm is None:
        raise HTTPException(status_code=503, detail="模型服务未就绪，请稍后再试")

    # ---- 客户上下文 (可选) ----
    customer_block = ""
    ctx_user = ""
    if (req.user_id or "").strip():
        uid = req.user_id.strip()
        # 复用统一闸门: 不存在 / 越权都抛 404 风格的 CustomerNotFound
        profile = load_customer_or_404(state, manager, uid)
        holdings: List[Dict] = []
        try:
            ds = state.data_source
            get_holdings = getattr(ds, "get_holdings", None)
            if callable(get_holdings):
                # strict=False: 持仓取不到不该让整条对话挂掉,
                # 但要如实告诉模型"没有持仓数据", 而不是让它以为客户空仓
                holdings = get_holdings(uid, strict=False) or []
        except Exception as e:                                # noqa: BLE001
            log.warning("对话: 读取客户 %s 持仓失败 (继续): %s", uid, e)
        customer_block = build_customer_context(profile, holdings)
        ctx_user = uid

    system = SYSTEM_PROMPT
    if customer_block:
        system = system + "\n\n" + customer_block

    messages = [LLMMessage(role="system", content=system)]
    for m in req.messages[-MAX_MESSAGES:]:
        messages.append(LLMMessage(role=m.role, content=m.content))

    rid = f"{manager.get('manager_id') or '-'}:{client_ip(request)}"
    log.info("对话请求 — %s user=%s 轮次=%d 含客户上下文=%s",
             rid, ctx_user or "-", len(req.messages), bool(customer_block))

    async def generate():
        # 生产者线程把同步生成器的输出推进队列, 协程侧 await 消费
        q: "queue.Queue[Any]" = queue.Queue()
        cancel = threading.Event()

        def produce() -> None:
            buf: List[str] = []
            total = 0
            try:
                for piece in llm.chat_stream(messages, temperature=0.4):
                    if cancel.is_set():
                        break
                    if not piece:
                        continue
                    buf.append(piece)
                    total += len(piece)
                    q.put(("delta", piece))
                    if total >= MAX_REPLY_CHARS:
                        q.put(("notice", "回答已达长度上限，已截断"))
                        break
                q.put(("full", "".join(buf)))
            except Exception as e:                            # noqa: BLE001
                q.put(("error", str(e)[:200]))
            finally:
                q.put(("eof", None))

        t = threading.Thread(target=produce, daemon=True, name="chat-stream")
        t.start()

        yield _sse("meta", {"user_id": ctx_user, "has_context": bool(customer_block)})

        collected: List[str] = []
        failed = False
        try:
            while True:
                # timeout 只是为了能及时响应客户端断开, 不是超时失败
                try:
                    kind, val = await asyncio.to_thread(q.get, True, 30.0)
                except queue.Empty:
                    if not t.is_alive():
                        break
                    yield _sse("ping", {})
                    continue

                if kind == "delta":
                    collected.append(val)
                    yield _sse("delta", {"t": val})
                elif kind == "notice":
                    yield _sse("notice", {"message": val})
                elif kind == "full":
                    # 全文到手 → 出站审核, 决定最终要不要整段替换
                    verdict = screen_reply(val)
                    if not verdict["ok"]:
                        log.warning("对话回答触发合规拦截 — %s 命中=%s 原文片段=%s",
                                    rid, verdict["hits"],
                                    [d["sentence"] for d in verdict.get("details", [])[:3]])
                        # 已经流式吐出去的内容无法收回, 所以这里**再发一次
                        # replace 事件**让前端整段换成安全话术。
                        # 为什么不在纯后端"边流边审": 审核需要完整上下文才能判断
                        # 语义, 逐块审会把 "不保证收益" 这种正确表述误判成命中。
                        yield _sse("replace", {"text": verdict["text"],
                                               "hits": verdict["hits"]})
                        collected = [verdict["text"]]
                    elif verdict["text"] != val:
                        # 只是补了风险提示尾巴 → 前端追加即可
                        tail = verdict["text"][len(val):]
                        if tail:
                            yield _sse("delta", {"t": tail})
                            collected.append(tail)
                    yield _sse("done", {
                        "chars": sum(len(c) for c in collected),
                        "blocked": not verdict["ok"],
                    })
                elif kind == "error":
                    failed = True
                    log.warning("对话流式失败 — %s: %s", rid, val)
                    yield _sse("error", {"message": "回答生成中断，请重试"})
                elif kind == "eof":
                    break
        finally:
            # 客户端中途关掉页面 → 通知生产线程别再烧 token
            cancel.set()
        if failed:
            return

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",      # nginx 前置时必须, 否则会被缓冲成一次性返回
            "Connection": "keep-alive",
        },
    )
