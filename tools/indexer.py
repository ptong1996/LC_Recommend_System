# _*_ coding : utf-8 _*_
"""产品向量索引器 — 把产品档案灌进向量库 (语义召回的语料来源).

为什么单独抽一个模块
`main.py`(CLI Demo) 与 `api/server.py`(Web 服务) 都要做同一件事: 把产品库灌进
向量库. 之前两处各写一遍, 结果就是**两边慢慢漂移**——server 侧按 `risk_level_num`
正确落库, main 侧却用一张 `{"R1":1,...}` 的旧映射表查 `"PR2"` 查不到, 于是
147 个产品的 `risk_level_num` 全被兜底成 3; 语义/规则召回按 `risk_level_num`
过滤时, PR2 客户 (allowed=[1,2]) 一个产品都召不回来 —— 表层看是"推荐为空",
根因是两处重复逻辑不同步.

所以这里收敛成唯一入口, 两边都调它.

写入向量库的文档文本 (embed 的输入) 决定了语义召回的质量, 因此把产品经理
选品时会看的维度都写进去:
    名称 / 系列 / 产品分类 / 风险档位 / 开放方式 / 最短持有期 / 流动性 /
    主题标签 / 多周期收益与回撤 / 该产品在知识图谱上挂到的概念名
这样即便是 mock 的哈希词袋 embed, 意图里的"教育储备 / 本金保护 / 短期"
也能跟产品文档对上词面.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple

from models.risk_level import risk_num
from tools.llm_client import BaseLLMClient
from tools.vector_store import BaseVectorStore

log = logging.getLogger("lc_recommend_system.indexer")

# 语义检索文档里出现的收益周期 (键 → 中文标签)
_RETURN_LABELS = (
    ("m1", "近一月年化"),
    ("m3", "近三月年化"),
    ("m6", "近六月年化"),
    ("m12", "近一年年化"),
    ("ytd", "今年以来年化"),
    ("since", "成立以来年化"),
)


def product_document(product: Dict, concept_labels: Optional[Iterable[str]] = None) -> str:
    """产品档案 → 一段可被 embed 的中文描述."""
    returns = product.get("returns") or {}
    drawdowns = product.get("drawdowns") or {}

    parts: List[str] = [
        str(product.get("name") or ""),
        str(product.get("series") or ""),
        str(product.get("product_type_label") or product.get("product_type") or ""),
        f"风险等级{product.get('risk_level')}" if product.get("risk_level") else "",
        str(product.get("open_type") or ""),
        f"最短持有{product['min_hold_label']}" if product.get("min_hold_label") else "",
        f"流动性{product.get('liquidity')}" if product.get("liquidity") else "",
        " ".join(product.get("tags") or []),
        " ".join(product.get("sale_channels") or []),
    ]

    for key, label in _RETURN_LABELS:
        v = returns.get(key)
        if isinstance(v, (int, float)):
            parts.append(f"{label}{v:.2%}")

    dd = drawdowns.get("m12")
    if isinstance(dd, (int, float)):
        parts.append(f"近一年最大回撤{dd:.2%}")

    wr = (product.get("win_rates") or {}).get("m12")
    if isinstance(wr, (int, float)):
        parts.append(f"近一年区间胜率{wr:.0%}")

    if concept_labels:
        parts.append(" ".join(concept_labels))

    return " ".join(p for p in parts if p)


def index_products(store: BaseVectorStore,
                   llm_client: BaseLLMClient,
                   products: List[Dict],
                   kg=None,
                   batch_size: Optional[int] = None,
                   progress_cb=None) -> int:
    """把产品灌进向量库, 返回写入条数.

    Args:
        store:       向量库 (InMemory / Chroma)
        llm_client:  embed 用的客户端
        products:    产品档案 (LocalJSONDataSource.get_products())
        kg:          可选. 传了就把产品在图谱上挂到的概念名一并写进文档,
                     让"教育储备/本金保护"这类抽象意图也能命中产品.
        batch_size:  单次 embed 的文本条数, 默认取 LC_LLM_EMBED_BATCH 或 10.
        progress_cb: 可选回调 ``fn(done: int, total: int)``, 每批嵌入完成后调用.
                     大数据量导入时用来给前端报进度 (3000 只要发 300 次请求,
                     不给进度用户只能干等)。回调抛异常会被吞掉并把该回调摘除,
                     绝不能让"报进度失败"把整次导入带崩。

    为什么要先把文档收集齐再批量 embed
    原先是对每个产品单独调 ``llm_client.embed([text])``. 用 mock 时无所谓 (纯内存),
    但接上真实 embedding 后, 这等于**发 147 次 HTTP 请求**, 启动要等好几分钟.
    服务商对单次条数有上限 (通义千问 text-embedding-v3/v4 是 10), 所以按批切.
    """
    if kg is not None:
        from tools.kg_builder import concepts_of            # 局部导入避免环依赖

    # ---- 1. 先算出所有待嵌入文档 ---- #
    ids: List[str] = []
    docs: List[str] = []
    metas: List[Dict] = []
    for product in products:
        labels: List[str] = []
        if kg is not None:
            labels = [c["concept"] for c in concepts_of(kg, product["product_id"])]

        ids.append(product["product_id"])
        docs.append(product_document(product, labels))
        metas.append({
            "risk_level":      product.get("risk_level"),
            # 统一走 models.risk_level: 兼容 PRn / Rn, 不再各处造映射表
            "risk_level_num":  product.get("risk_level_num")
                               or risk_num(product.get("risk_level")),
            "product_type":    product.get("product_type"),
            "open_type":       product.get("open_type"),
            "liquidity":       product.get("liquidity"),
            "min_hold_days":   product.get("min_hold_days"),
            "is_principal_guaranteed": product.get("is_principal_guaranteed", False),
            "name":            product.get("name"),
        })

    if not docs:
        return 0

    # ---- 2. 分批 embed 并落库 ---- #
    # 注意: 这里不再自己切一批出去, 交给 llm_client.embed 内部按它的 batch 上限切.
    # 两层都切的话容易切出半批, 反而更难排查. batch_size 显式给了才在这里切.
    step = batch_size or len(docs)
    written = 0
    total = len(docs)
    cb = progress_cb
    for start in range(0, len(docs), step):
        chunk_docs = docs[start:start + step]
        vectors = llm_client.embed(chunk_docs)
        if len(vectors) != len(chunk_docs):
            log.error("embed 返回 %d 条, 期望 %d 条 — 该批跳过, 避免向量与产品错配",
                      len(vectors), len(chunk_docs))
            continue
        for offset, embedding in enumerate(vectors):
            i = start + offset
            store.add(item_id=ids[i], embedding=embedding, metadata=metas[i])
            written += 1
        # 进度回调 —— 失败不能影响主流程, 否则"报进度"会把导入带崩
        if cb is not None:
            try:
                cb(written, total)
            except Exception as e:                           # noqa: BLE001
                log.warning("索引进度回调异常, 已停用该回调: %s", e)
                cb = None
    return written


# 索引清单 (manifest) —— "库里的向量是哪一版产品库灌出来的"
# --------------------------------------------------------------------------- #
# 存在的理由: 服务每次启动都**无条件**把全部产品重新 embed 一遍。
# 147 只产品 = 15 次真实嵌入请求, 改一次代码 / 崩一次 / 重启一次就付一次钱,
# 而且把就绪时间拖长十几秒。
# 清单文件把"库里的就是当前的"这件事变成可判定的: 产品库指纹 + 嵌入模型 + 维度 +
# 条数四项全对得上, 才跳过灌库; 任何一项对不上 (改了产品库 / 换了模型) 就重灌。
# 宁可多花一次钱, 也不能拿过期向量去召回 —— 所以判据全部取"与"。
# --------------------------------------------------------------------------- #
INDEX_MANIFEST_NAME = "index_manifest.json"


def manifest_path(vector_dir: str) -> str:
    return os.path.join(vector_dir, INDEX_MANIFEST_NAME)


def read_manifest(vector_dir: str) -> Dict:
    """读索引清单 — 缺失/损坏一律当"没有", 即触发重新灌库."""
    if not vector_dir:
        return {}
    try:
        with open(manifest_path(vector_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_manifest(vector_dir: str, catalog_version: str = "", count: int = 0,
                   embed_model: str = "", embed_dim: Optional[int] = None,
                   collection: str = "") -> None:
    """记下"这次灌库灌的是什么" — 写失败只影响下次是否跳过, 不抛异常."""
    if not vector_dir:
        return
    try:
        os.makedirs(vector_dir, exist_ok=True)
        tmp = manifest_path(vector_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "catalog_version": catalog_version,
                "count":           count,
                "embed_model":     embed_model,
                "embed_dim":       embed_dim,
                "collection":      collection,
                "updated_at":      datetime.now().isoformat(timespec="seconds"),
            }, f, ensure_ascii=False, indent=2)
        os.replace(tmp, manifest_path(vector_dir))
    except OSError as e:                                       # pragma: no cover
        log.warning("索引清单写入失败 (只影响下次启动能否跳过灌库): %s", e)


def index_is_current(vector_dir: str, store: BaseVectorStore,                     catalog_version: str, product_count: int,
                     embed_model: str = "",
                     embed_dim: Optional[int] = None) -> Tuple[bool, str]:
    """向量库是否已经是"当前产品库 + 当前模型"灌出来的 → ``(可跳过, 原因)``.

    原因字符串同时用于日志和 ``/api/runtime_mode``, 所以写成人话。
    """
    if not vector_dir:
        return False, "未使用持久化向量库"
    manifest = read_manifest(vector_dir)
    if not manifest:
        return False, "没有索引清单 (首次启动或清单被删)"
    if manifest.get("catalog_version") != catalog_version:
        return False, (f"产品库已变更 ({manifest.get('catalog_version')} → "
                       f"{catalog_version})")
    if embed_model and manifest.get("embed_model") not in ("", embed_model):
        return False, (f"嵌入模型已变更 ({manifest.get('embed_model')} → "
                       f"{embed_model})")
    if embed_dim and manifest.get("embed_dim") not in (None, embed_dim):
        return False, (f"嵌入维度已变更 ({manifest.get('embed_dim')} → {embed_dim})")
    if manifest.get("count") != product_count:
        return False, f"条数不符 (清单 {manifest.get('count')} ≠ 在售 {product_count})"
    try:
        size = store.size
    except Exception as e:                                     # noqa: BLE001
        return False, f"向量库不可读 ({e})"
    if size != product_count:
        return False, f"库内条数不符 ({size} ≠ 在售 {product_count})"
    return True, f"索引与产品库一致 (catalog={catalog_version})"


def manifest_for_store(store: BaseVectorStore, llm_client, catalog_version: str) -> None:
    """按 store / llm 的当前状态回写索引清单.

    启动灌库后 (api/server.py) 与产品库刷新后 (tools/catalog_manager.py) 共用
    这一处 —— 免得两边的字段顺序与取值慢慢漂移, 最后"跳过重嵌"判断失真。
    InMemory 库没有 ``persist_directory``, 直接跳过 (本来也无从落盘)。
    """
    vector_dir = getattr(store, "persist_directory", "")
    if not vector_dir:
        return
    embed_model = ""
    describe = getattr(llm_client, "describe", None)
    if callable(describe):
        embed_model = str((describe() or {}).get("embed_model") or "")
    write_manifest(vector_dir, catalog_version=catalog_version,
                   count=getattr(store, "size", 0),
                   embed_model=embed_model,
                   embed_dim=getattr(store, "dimension", None),
                   collection=getattr(store, "collection_name", ""))
