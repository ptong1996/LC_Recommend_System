# _*_ coding : utf-8 _*_
# @Time : 2026/7/30 14:50
# @Author : pengtong
# @File : vector_store
# @Project : finance_recommendation


"""
向量检索工具 - 支持产品语义召回
"""
import logging
from abc import ABC, abstractmethod
from typing import List, Dict, Optional, Any
from dataclasses import dataclass
import numpy as np

log = logging.getLogger("lc_recommend_system.vector_store")


@dataclass
class SearchResult:
    """检索结果"""
    item_id: str
    score: float
    metadata: Dict = None


class BaseVectorStore(ABC):
    """向量存储抽象基类"""

    @abstractmethod
    def add(self, item_id: str, embedding: List[float], metadata: Dict = None):
        """添加向量"""
        pass

    @abstractmethod
    def search(self, query_embedding: List[float],
               top_k: int = 10,
               filter_expr: Optional[Dict] = None) -> List[SearchResult]:
        """相似度检索"""
        pass

    @abstractmethod
    def delete(self, item_id: str):
        """删除向量"""
        pass

    def clear(self) -> None:
        """清空全部向量 — 产品库重建后重新灌库用.

        非抽象方法: 老的自定义实现不带 clear 也能实例化, 由调用方兜底.
        """
        raise NotImplementedError

    def has(self, item_id: str) -> bool:
        """该 item_id 是否已在库内.

        存在的理由: 验收脚本原先用 ``getattr(store, "_store")`` 判断成员,
        那是 InMemory 的私有结构 —— 一旦 Chroma 真能持久化(没有 _store),
        校验就直接误报失败。把成员判断提到基类, 后端各自实现。
        """
        raise NotImplementedError

    def reset_and_index(self, items) -> int:
        """清空后重新灌库 → 返回写入条数.

        :param items: [(item_id, embedding, metadata), ...]
        """
        self.clear()
        n = 0
        for item_id, embedding, metadata in items:
            self.add(item_id, embedding, metadata)
            n += 1
        return n


class InMemoryVectorStore(BaseVectorStore):
    """内存向量存储 - 用于 Demo 和测试.

    数据全部驻内存, 进程退出即丢失. 适合单元测试和小规模 demo.
    生产环境请使用 ChromaVectorStore (持久化).
    """

    def __init__(self, dimension: Optional[int] = None):
        """``dimension=None`` 表示**自适应** —— 用第一条写入向量的实际长度.

        以前默认写死 256/1536, 换真实 embedding (1024 维) 后"宣称的维度"和实际
        不符, 排查时会被这个字段误导. 注意本字段只作记录, 不参与校验
        (真正需要严格校验的是 ChromaVectorStore, 它会 raise).
        """
        self.dimension = dimension
        self._store: Dict[str, Dict] = {}  # {item_id: {"embedding": [...], "metadata": {...}}}

    def add(self, item_id: str, embedding: List[float], metadata: Dict = None):
        if self.dimension is None:
            self.dimension = len(embedding)
        self._store[item_id] = {
            "embedding": np.array(embedding),
            "metadata": metadata or {}
        }

    def search(self, query_embedding: List[float],
               top_k: int = 10,
               filter_expr: Optional[Dict] = None) -> List[SearchResult]:
        """余弦相似度检索.

        当 query_embedding 是零向量 (mock embed 场景) 时, 不返回空,
        而是把所有通过 filter 的产品按 item_id 字典序返回, 分数都标 0.0 —
        让上层 (semantic/rule recall) 不至于完全空, 由 graph/rule 通道加权.
        """
        query_vec = np.array(query_embedding)
        query_norm = np.linalg.norm(query_vec)

        if query_norm == 0:
            results = []
            for item_id, data in sorted(self._store.items()):
                if filter_expr and not self._match_filter(data["metadata"], filter_expr):
                    continue
                results.append(SearchResult(item_id=item_id, score=0.0, metadata=data["metadata"]))
            return results[:top_k]

        results = []
        for item_id, data in self._store.items():
            if filter_expr and not self._match_filter(data["metadata"], filter_expr):
                continue

            item_vec = data["embedding"]
            item_norm = np.linalg.norm(item_vec)
            if item_norm == 0:
                # 真实 LLM query 但产品嵌入还是 mock 零向量 — 兜底: 仍返回, score=0
                # 避免整个 semantic 通道因为嵌入维度混合而全军覆没.
                results.append(SearchResult(
                    item_id=item_id, score=0.0, metadata=data["metadata"]
                ))
                continue

            similarity = np.dot(query_vec, item_vec) / (query_norm * item_norm)
            results.append(SearchResult(
                item_id=item_id,
                score=float(similarity),
                metadata=data["metadata"]
            ))

        results.sort(key=lambda x: x.score, reverse=True)
        return results[:top_k]

    def delete(self, item_id: str):
        self._store.pop(item_id, None)

    def clear(self) -> None:
        """清空全部向量 — 产品库重建后重新灌库用."""
        self._store.clear()

    def has(self, item_id: str) -> bool:
        return item_id in self._store

    def _match_filter(self, metadata: Dict, filter_expr: Dict) -> bool:
        """简单过滤匹配"""
        for key, value in filter_expr.items():
            if key not in metadata:
                return False
            if isinstance(value, list):
                if metadata[key] not in value:
                    return False
            elif metadata[key] != value:
                return False
        return True

    @property
    def size(self) -> int:
        return len(self._store)


class ChromaVectorStore(BaseVectorStore):
    """Chroma 向量库 (持久化到本地). 启动需 `pip install chromadb`.

    Chroma 自动提供:
        - 持久化 (PersistentClient)
        - 距离度量 (默认 cosine)
        - 内置 metadata 过滤 (where=...)

    若 chromadb 不可用, 在 init 时打印 WARNING 并可在 server 层降级到 InMemory.
    """

    def __init__(self, collection_name: str = "lc_recommend",
                 persist_directory: str = "./vector_db",
                 dimension: Optional[int] = None):
        try:
            import chromadb                                # type: ignore
        except ImportError:
            raise ImportError(
                "ChromaVectorStore 需要 chromadb 包: pip install chromadb"
            )
        self.dimension = dimension
        #: collection 名与持久化目录 —— 重建 (维度变化) 与索引清单都要用
        self.collection_name = collection_name
        self.persist_directory = persist_directory
        self._client = chromadb.PersistentClient(path=persist_directory)
        self._coll = self._client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    @property
    def size(self) -> int:
        return self._coll.count()

    def add(self, item_id: str, embedding: List[float], metadata: Optional[Dict] = None):
        dim = len(embedding)
        if self.dimension is None:
            self.dimension = dim
        elif dim != self.dimension:
            # 维度不符: 旧向量对该模型无意义, 但**绝不整库清空** —— 整库清空会把
            # 其它已正确写入的产品向量一起丢掉, 造成召回静默失效. 这里只跳过该条
            # 并留痕, 让调用方 (验收 / 全量重灌) 能感知"这批输入混了维度".
            log.error(
                "嵌入维度不符 (%d ≠ %d) — 跳过 %s, 不重建向量库",
                dim, self.dimension, item_id)
            return
        # Chroma 不允许 collection metadata 里有 list, 序列化掉
        sanitized = self._sanitize(metadata)
        # upsert 行为 — 同 id 覆盖
        try:
            self._coll.add(
                ids=[item_id], embeddings=[embedding], metadatas=[sanitized],
            )
        except Exception as e:
            if self._is_dim_error(e):
                # 库里已有向量的真实维度与本次不符 (例如上个模型留下的残库):
                # 同样只跳过该条, 不整库清空. 需要换模型时由上层 reset_and_index
                # 显式 clear() 后再重灌.
                log.error(
                    "Chroma 拒绝写入 %s (视为维度不符) — 跳过该条, 不重建向量库: %s",
                    item_id, e)
                return
            # 已存在时改用 update
            self._coll.update(
                ids=[item_id], embeddings=[embedding], metadatas=[sanitized],
            )

    def _recreate_collection(self, reason: str) -> None:
        """删掉并重建 collection —— 换嵌入模型后旧向量本来就该丢.

        2026-09-17 修复: 此前维度不符直接 ``raise ValueError``, 而调用链上层
        (``catalog_manager._reindex`` 的 except) 把异常吞了 → 向量库 size=0
        **且没有任何提示**, 召回静默失效 (从 text-embedding-3-small 1536 切到
        text-embedding-v4 1024 就会踩到)。自动重建比留一个空库合理得多。
        """
        try:
            self._client.delete_collection(self.collection_name)
        except Exception as e:                                 # noqa: BLE001
            log.warning("删除旧 collection 失败 (直接建新的顶上): %s", e)
        self._coll = self._client.get_or_create_collection(
            name=self.collection_name, metadata={"hnsw:space": "cosine"})
        self.dimension = None
        log.warning("向量库 collection 已重建 (%s) — 需要重新灌库", reason)

    @staticmethod
    def _is_dim_error(err: Exception) -> bool:
        """判断 Chroma 的报错是不是"维度不符" (它抛 InvalidDimensionException)."""
        name = type(err).__name__.lower()
        return "dimension" in name or "dimension" in str(err).lower()

    def search(self, query_embedding: List[float],
               top_k: int = 10,
               filter_expr: Optional[Dict] = None) -> List[SearchResult]:
        kwargs: Dict = {
            "query_embeddings": [query_embedding],
            "n_results": min(top_k, self.size or 1),
        }
        where = self._to_chroma_where(filter_expr)
        if where:
            kwargs["where"] = where
        # 防止空 collection 报错
        if self.size == 0:
            return []
        res = self._coll.query(**kwargs)
        ids   = res.get("ids", [[]])[0]
        dists = res.get("distances", [[]])[0]
        metas = res.get("metadatas", [[]])[0]
        out: List[SearchResult] = []
        for i, item_id in enumerate(ids):
            # cosine distance: 1 - similarity => similarity = 1 - dist
            score = 1.0 - float(dists[i]) if i < len(dists) else 0.0
            meta = metas[i] if i < len(metas) else {}
            out.append(SearchResult(item_id=item_id, score=score, metadata=meta))
        return out

    def delete(self, item_id: str):
        try:
            self._coll.delete(ids=[item_id])
        except Exception as e:
            log.warning("chroma delete failed: %s", e)

    def clear(self) -> None:
        """清空 collection 内的全部向量 — 产品库重建后重新灌库用."""
        try:
            got = self._coll.get()
            ids = got.get("ids") or []
            if ids:
                self._coll.delete(ids=ids)
        except Exception as e:
            log.warning("chroma clear failed: %s", e)
        # 维度标记一并清空: 让重灌时由第一条写入的向量重新确定维度,
        # 否则换模型重灌会被 add 的"维度不符跳过"整批丢 (召回静默失效).
        self.dimension = None

    def has(self, item_id: str) -> bool:
        """Chroma 侧没有 _store 这类内存字典, 直接按 id 查 collection."""
        try:
            got = self._coll.get(ids=[item_id])
        except Exception as e:                                 # noqa: BLE001
            log.warning("chroma has failed: %s", e)
            return False
        return bool(got and got.get("ids"))

    # 内部辅助                                                            #
    @staticmethod
    def _sanitize(meta: Optional[Dict]) -> Dict:
        """Chroma metadata 只接受 str/int/float/bool, 去掉 list/datetime."""
        if not meta:
            return {}
        out: Dict[str, Any] = {}
        for k, v in meta.items():
            if v is None:
                continue
            if isinstance(v, (str, int, float, bool)):
                out[k] = v
            else:
                out[k] = str(v)
        return out

    @staticmethod
    def _to_chroma_where(filter_expr: Optional[Dict]) -> Optional[Dict]:
        """把 {risk_level_num: [1,2]} 翻译成 Chroma where 语法:
        {'risk_level_num': {'$in': [1,2]}}.
        Chroma 要求 scalar 比较, 用 $in / $eq / $gte 等运算符.
        """
        if not filter_expr:
            return None
        out: Dict = {}
        for k, v in filter_expr.items():
            if isinstance(v, list):
                out[k] = {"$in": v}
            else:
                out[k] = v
        return out