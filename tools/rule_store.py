# _*_ coding : utf-8 _*_
"""合规规则库的持久化层与加载策略.

规则从"代码里的 5 个 lambda"迁到 ``lc_recommend.compliance_rule`` 表。
``tools/rule_skeletons`` 提供固定的判定骨架, 本模块负责: 建表 / 播种 / 增删改查 /
以及**最要紧的**"读不到规则时怎么办"。

降级策略 (与 LLM 降级同一套约定: 绝不静默)
------------------------------------------
``load_rules()`` 明确回四种来源之一, 由 ``/api/runtime_mode.rule_source`` 透出:

    mysql               正常: 用的是库里的规则
    builtin             显式关闭规则库 (``LC_RULE_SOURCE=builtin``), 或测试环境
    builtin-fallback    **读库失败** (连不上 / 表坏了) → 回落内置 5 条
    builtin-empty-guard 库读得到但**一条可用的都没有** → 回落内置 5 条

为什么要有 ``builtin-empty-guard``: "规则表被清空"与"规则表里恰好没有规则"在
代码里都是"0 条", 但两者的后果是**推荐完全不设防**。把它和"读库失败"一样当成
必须告警的事件, 而不是让服务安安静静地不带任何合规检查地跑下去。

孤儿规则 (代码回滚留下的)
------------------------
库里某条规则引用了当前代码已不存在的骨架时, 它既不能参与评估, 也不能被静默
丢弃 —— ``list_all()`` 会把这类行标成 ``recognized=False`` 一并返回, 于是管理
界面上能看见它、能删掉它, 而不是"看不见但一直在库里"。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from tools.rule_engine import Rule, RuleEngine
from tools.rule_skeletons import (ParamError, SKELETONS, builtin_rule_rows,
                                  get_skeleton, normalize_rule_payload,
                                  rule_from_row, validate_rule_id)

log = logging.getLogger("lc_recommend_system.tools.rule_store")

RULE_TABLE = "compliance_rule"

#: 规则条数上限 —— 评估是"每条规则 × 每个候选产品", 放开条数等于放开耗时
MAX_RULES = 50

#: 来源标记
RULE_SOURCE_MYSQL = "mysql"
RULE_SOURCE_BUILTIN = "builtin"
RULE_SOURCE_FALLBACK = "builtin-fallback"
RULE_SOURCE_EMPTY_GUARD = "builtin-empty-guard"

#: 判定为"降级"的来源标记 —— 前端据此显示显式告警条
DEGRADED_RULE_SOURCES = (RULE_SOURCE_FALLBACK, RULE_SOURCE_EMPTY_GUARD)

#: 写库时用到的列
_COLUMNS = ("rule_id", "name", "description", "skeleton", "params", "severity",
            "enabled", "source", "builtin", "sort_order",
            "effective_from", "effective_until", "error_message", "updated_by")

#: 允许出现在写入载荷里的字段 (与 ``normalize_rule_payload`` 的白名单一致)
_PAYLOAD_KEYS = {"rule_id", "name", "description", "skeleton", "params",
                 "severity", "enabled", "source", "sort_order",
                 "effective_from", "effective_until", "error_message"}

#: 更新时**只读**的列 —— rule_id 是主键; builtin 是"出身标记", 建行时定死.
#: 让它可写等于开了两个后门: 自建规则被"洗"成内置(从此删不掉)、
#: 内置规则被降级成可删的(合规闸门可以被删空).
_UPDATE_READONLY = ("rule_id", "builtin")

RULE_DDL = f"""CREATE TABLE IF NOT EXISTS `{RULE_TABLE}` (
  `rule_id`         VARCHAR(48)  NOT NULL                  COMMENT '规则标识(内置沿用 RISK_MATCH 等原名)',
  `name`            VARCHAR(64)  NOT NULL                  COMMENT '规则名称',
  `description`     VARCHAR(255) NOT NULL DEFAULT ''       COMMENT '一句话说明',
  `skeleton`        VARCHAR(48)  NOT NULL                  COMMENT '判定骨架(代码白名单, 决定逻辑)',
  `params`          JSON         NOT NULL                  COMMENT '骨架参数(可编辑的阈值/词表)',
  `severity`        VARCHAR(8)   NOT NULL DEFAULT 'warning' COMMENT 'block/warning/info',
  `enabled`         TINYINT      NOT NULL DEFAULT 1        COMMENT '1=参与评估',
  `source`          VARCHAR(128) NOT NULL DEFAULT ''       COMMENT '依据出处; 空=内部经验值',
  `builtin`         TINYINT      NOT NULL DEFAULT 0        COMMENT '1=内置(可禁用,不可删除)',
  `sort_order`      INT          NOT NULL DEFAULT 100       COMMENT '展示顺序',
  `effective_from`  DATETIME     NULL                      COMMENT '生效起(NULL=立即)',
  `effective_until` DATETIME     NULL                      COMMENT '生效止(NULL=长期)',
  `error_message`   VARCHAR(255) NOT NULL DEFAULT ''       COMMENT '违规提示文案(空=按骨架渲染)',
  `updated_by`      VARCHAR(32)  NOT NULL DEFAULT ''       COMMENT '最后修改人工号',
  `updated_at`      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                                 ON UPDATE CURRENT_TIMESTAMP COMMENT '最后修改时间',
  PRIMARY KEY (`rule_id`),
  KEY `idx_rule_enabled` (`enabled`),
  KEY `idx_rule_skeleton` (`skeleton`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='合规规则库(骨架固定,参数可编辑)'"""

_SELECT = ("SELECT `rule_id`, `name`, `description`, `skeleton`, `params`, "
           "`severity`, `enabled`, `source`, `builtin`, `sort_order`, "
           "`effective_from`, `effective_until`, `error_message`, `updated_by`, "
           "`updated_at` "
           f"FROM `{RULE_TABLE}`")


class RuleStoreError(RuntimeError):
    """规则库不可用 (连不上 / 表损坏 / 未配置) —— 调用方应回落内置."""


class RuleNotFound(KeyError):
    """规则不存在."""


class RuleConflict(RuntimeError):
    """规则标识重复 / 条数超限."""


class BuiltinProtected(RuntimeError):
    """内置规则不允许删除 —— 只能禁用.

    理由: 删空之后规则库页面只会显示"无规则", 界面上分辨不出是"本来就没有"
    还是"被人删光了", 而后果是推荐完全不设防。
    """


# ============ 存储 ============ #
class MySQLRuleStore:
    """``compliance_rule`` 表的读写 (MySQL).

    :param conn_factory: 无参可调用, 返回 pymysql 连接 —— 复用客户域的
        ``MySQLDataSource.connect``, 免得"客户库改了密码、规则库还连老库"。
        **构造时绝不抛异常**: 初始化失败只记 ``last_error`` 并置 ``_broken``,
        后续读写抛 ``RuleStoreError`` 让上层回落内置。服务不能因为规则库
        连不上就起不来 (同 ``_build_vector_store`` 的 Chroma 兜底)。

    幂等建表 + 空表播种: 表不存在就建; 表**空**着就播 5 条内置规则。播种只在
    空表时做 —— 否则每次启动都会把管理员调过的阈值刷回默认值。
    """

    kind = RULE_SOURCE_MYSQL

    def __init__(self, conn_factory=None, auto_create: bool = True,
                 seed_if_empty: bool = True):
        self._connect = conn_factory
        self.last_error = ""
        self._broken = conn_factory is None
        self._queries = 0
        self._skipped = 0
        self.seeded = 0
        if conn_factory is None:
            self.last_error = "未提供数据库连接工厂"
            return
        if not auto_create:
            return
        try:
            self.ensure_table()
            if seed_if_empty:
                self.seeded = self.seed_builtins()
        except Exception as e:                                # noqa: BLE001
            self._broken = True
            self.last_error = f"规则库初始化失败: {e}"
            log.error("规则库初始化失败 — 合规规则将回落内置兜底。原因: %s", e)

    # ---- 底层 ---- #
    def _run(self, sql: str, args: Tuple = (), *, fetch: bool = False) -> List[Dict]:
        if self._broken:
            raise RuleStoreError(self.last_error or "规则库不可用")
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, args)
                rows = list(cur.fetchall() or []) if fetch else []
            if not fetch:
                # autocommit 连接上 commit 是空操作; 注入的假连接则靠它生效
                try:
                    conn.commit()
                except Exception:                             # noqa: BLE001
                    log.debug("commit 失败 (可能已是 autocommit)", exc_info=True)
            self._queries += 1
            return [dict(r) for r in rows]
        finally:
            try:
                conn.close()
            except Exception:                                 # noqa: BLE001
                pass

    def ensure_table(self) -> None:
        self._run(RULE_DDL)

    # ---- 读 ---- #
    def list_all(self) -> List[Dict]:
        """全部规则 —— **含**骨架已不存在的孤儿规则 (标 ``recognized=False``)."""
        rows = self._run(f"{_SELECT} ORDER BY `sort_order`, `rule_id`", fetch=True)
        out: List[Dict] = []
        for raw in rows:
            try:
                row = _row_to_dict(raw)
            except Exception as e:                            # noqa: BLE001
                self._skipped += 1
                log.warning("规则行解析失败, 已跳过: %s", e)
                continue
            if get_skeleton(row.get("skeleton")) is None:
                self._skipped += 1
                row["recognized"] = False
                log.warning("规则 %s 引用了不存在的骨架 %r —— 已排除在评估之外, "
                            "请在规则库页面确认删除 (代码与库不同步?)",
                            row.get("rule_id"), row.get("skeleton"))
            else:
                row["recognized"] = True
            out.append(row)
        return out

    def get(self, rule_id: str) -> Dict:
        rid = validate_rule_id(rule_id)
        rows = self._run(f"{_SELECT} WHERE `rule_id` = %s", (rid,), fetch=True)
        if not rows:
            raise RuleNotFound(rid)
        row = _row_to_dict(rows[0])
        row["recognized"] = get_skeleton(row.get("skeleton")) is not None
        return row

    def count(self) -> int:
        rows = self._run(f"SELECT COUNT(*) AS n FROM `{RULE_TABLE}`", fetch=True)
        return _as_int((rows[0] if rows else {}).get("n"), 0)

    # ---- 写 ---- #
    def seed_builtins(self, force: bool = False) -> int:
        """播种内置 5 条. 只在空表 (或 ``force``) 时动手, 返回新增条数."""
        existing = self.count()
        if existing and not force:
            return 0
        added = 0
        for row in builtin_rule_rows():
            if self._exists(row["rule_id"]):
                continue
            # 种子也走一遍校验: 内置默认值一旦写错, 应该在**启动时**就炸出来,
            # 而不是等某天有人在界面上点了"恢复默认"才发现
            # (必须先投影成载荷 —— 见 _payload_of 里记的那次播种失败)
            payload = normalize_rule_payload(_payload_of(row),
                                             rule_id=row["rule_id"])
            payload["builtin"] = True
            self._insert(payload, actor="")
            added += 1
        if added:
            log.info("规则库空表 — 已播种 %d 条内置合规规则", added)
        return added

    def _exists(self, rule_id: str) -> bool:
        rows = self._run(f"SELECT 1 AS x FROM `{RULE_TABLE}` WHERE `rule_id` = %s",
                         (rule_id,), fetch=True)
        return bool(rows)

    def create(self, payload: Dict, actor: str = "") -> Dict:
        data = normalize_rule_payload(payload, require_id=False)
        total = self.count()
        if total >= MAX_RULES:
            raise RuleConflict(f"规则条数已达上限 {MAX_RULES} 条")
        rid = data.get("rule_id") or self._next_rule_id(data["skeleton"])
        if self._exists(rid):
            raise RuleConflict(f"规则标识 {rid} 已存在")
        data["rule_id"] = rid
        data["builtin"] = False
        self._insert({**data, "params": data["params"]}, actor=actor)
        return self.get(rid)

    def update(self, rule_id: str, patch: Dict, actor: str = "") -> Dict:
        """局部更新 —— 先用现有行补全, 再整体校验 (校验口径与新增一致)."""
        rid = validate_rule_id(rule_id)
        current = self.get(rid)
        merged = _payload_of(current)
        for key, value in (patch or {}).items():
            if key in _PAYLOAD_KEYS and key != "rule_id":
                merged[key] = value
        data = normalize_rule_payload(merged, rule_id=rid)
        self._update_row(rid, data, actor=actor)
        return self.get(rid)

    def set_enabled(self, rule_id: str, enabled: bool, actor: str = "") -> Dict:
        return self.update(rule_id, {"enabled": bool(enabled)}, actor=actor)

    def delete(self, rule_id: str, actor: str = "") -> Dict:
        rid = validate_rule_id(rule_id)
        current = self.get(rid)
        if current.get("builtin"):
            raise BuiltinProtected(
                f"{rid} 是内置规则, 只能禁用不能删除 —— 删空规则库等于推荐不设防")
        self._run(f"DELETE FROM `{RULE_TABLE}` WHERE `rule_id` = %s", (rid,))
        return current

    def reset_rule(self, rule_id: str, actor: str = "") -> Dict:
        """把一条规则恢复成**骨架默认参数** (保留 rule_id 与 builtin 标记)."""
        rid = validate_rule_id(rule_id)
        current = self.get(rid)
        skeleton = get_skeleton(current.get("skeleton"))
        if skeleton is None:
            raise ParamError(f"规则 {rid} 的骨架 {current.get('skeleton')!r} 已不存在，"
                             f"无法恢复默认值，请删除该规则")
        defaults = _skeleton_defaults(skeleton)
        data = normalize_rule_payload({**defaults, "rule_id": rid}, rule_id=rid)
        self._update_row(rid, data, actor=actor)
        return self.get(rid)

    def reset_all(self, actor: str = "") -> Dict:
        """整库恢复: 删掉全部自建规则 + 内置规则恢复默认参数."""
        rows = self.list_all()
        removed, restored = [], []
        for row in rows:
            rid = row.get("rule_id") or ""
            if row.get("builtin"):
                restored.append(rid)
            else:
                removed.append(rid)
        if removed:
            placeholders = ", ".join(["%s"] * len(removed))
            self._run(f"DELETE FROM `{RULE_TABLE}` WHERE `rule_id` IN ({placeholders})",
                      tuple(removed))
        for rid in restored:
            try:
                self.reset_rule(rid, actor=actor)
            except Exception as e:                            # noqa: BLE001
                log.warning("恢复内置规则 %s 失败 (已跳过): %s", rid, e)
        return {"removed": removed, "restored": restored}

    # ---- 内部写入 ---- #
    def _next_rule_id(self, skeleton_key: str) -> str:
        """自建规则缺省标识: ``<骨架>_2`` / ``_3`` … (内置的 _1 已被占用)."""
        for n in range(2, MAX_RULES + 2):
            candidate = f"{skeleton_key}_{n}"
            if not self._exists(candidate):
                return candidate
        raise RuleConflict("无法分配规则标识, 请手工指定")

    def _insert(self, data: Dict, actor: str = "") -> None:
        values = _db_values(data, actor=actor, include_builtin=True)
        cols = ", ".join(f"`{c}`" for c in _COLUMNS)
        marks = ", ".join(["%s"] * len(_COLUMNS))
        self._run(f"INSERT INTO `{RULE_TABLE}` ({cols}) VALUES ({marks})",
                  tuple(values[c] for c in _COLUMNS))

    def _update_row(self, rule_id: str, data: Dict, actor: str = "") -> None:
        """改一行.

        两个坑 (2026-09-17 一次踩全, 由 ``tests/test_rule_store.py`` 抓出):

        · **SET 列与值必须同源**。原先是 SET 列走 ``_COLUMNS``、值走
          ``_db_values(include_builtin=False)`` —— 后者不含 ``builtin``, 于是
          ``values["builtin"]`` 直接 ``KeyError``。后果不是"少改一列", 而是
          **所有编辑操作全部失败** (改阈值/启用禁用/恢复默认), 接口回 400 且
          detail 只有一个 ``'builtin'``, 排查时完全看不出在说什么。
        · ``builtin`` 是"出身标记", 建行时定死 —— 可写就意味着能把自己建的规则
          洗成内置(从此删不掉)、或把内置降级成可删的, 都是绕过保护的口子。
        """
        values = _db_values(data, actor=actor, include_builtin=False)
        cols = [c for c in _COLUMNS if c not in _UPDATE_READONLY]
        missing = [c for c in cols if c not in values]
        if missing:
            # 加了新列却没在 _db_values 里给值 → 明确说是哪列, 别让人去猜 KeyError
            raise RuleStoreError(
                f"更新规则 {rule_id} 时缺少列值: {', '.join(missing)} "
                f"(新加了 {RULE_TABLE} 的列? 请同步 _db_values)")
        sets = ", ".join(f"`{c}` = %s" for c in cols)
        args = tuple(values[c] for c in cols) + (rule_id,)
        self._run(f"UPDATE `{RULE_TABLE}` SET {sets} WHERE `rule_id` = %s", args)

    # ---- 自证 ---- #
    def health(self) -> Dict[str, Any]:
        info: Dict[str, Any] = {
            "kind": self.kind,
            "available": not self._broken,
            "seeded": self.seeded,
            "queries": self._queries,
            "skipped": self._skipped,
            "last_error": self.last_error,
        }
        if not self._broken:
            try:
                rows = self.list_all()
                info["rules"] = len(rows)
                info["enabled"] = sum(1 for r in rows if r.get("enabled"))
                info["builtin"] = sum(1 for r in rows if r.get("builtin"))
                info["orphan"] = sum(1 for r in rows if not r.get("recognized"))
            except Exception as e:                            # noqa: BLE001
                info["available"] = False
                info["last_error"] = str(e)
        return info


# ============ 行 / 值 转换 ============ #
def _as_int(value: Any, default: int = 0) -> int:
    """把 DB 回来的值收敛成 int.

    MySQL 的 ``DECIMAL``/``BIGINT`` 经 pymysql 会变成 ``Decimal``, 直接塞进
    JSON 响应会让 FastAPI 的编码器报错 —— 客户域踩过这个坑, 这里统一收敛。
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _row_to_dict(raw: Dict) -> Dict:
    params = raw.get("params")
    if isinstance(params, (bytes, bytearray)):
        params = params.decode("utf-8", "replace")
    if isinstance(params, str):
        try:
            params = json.loads(params or "{}")
        except ValueError:
            # 参数 JSON 坏了不能当成"用默认值" —— 那会静默改变阈值。
            # 交给调用方: 这里返回空 dict, rule_from_row 会用骨架默认值补齐,
            # 同时 list_all 的解析不会炸掉整张表。
            log.error("规则 %s 的参数不是合法 JSON, 按骨架默认值处理",
                      raw.get("rule_id"))
            params = {}
    if not isinstance(params, dict):
        params = {}
    return {
        "rule_id": str(raw.get("rule_id") or ""),
        "name": str(raw.get("name") or ""),
        "description": str(raw.get("description") or ""),
        "skeleton": str(raw.get("skeleton") or ""),
        "params": params,
        "severity": str(raw.get("severity") or "").strip().lower(),
        "enabled": bool(_as_int(raw.get("enabled"), 1)),
        "source": str(raw.get("source") or ""),
        "builtin": bool(_as_int(raw.get("builtin"), 0)),
        "sort_order": _as_int(raw.get("sort_order"), 100),
        "effective_from": raw.get("effective_from"),
        "effective_until": raw.get("effective_until"),
        "error_message": str(raw.get("error_message") or ""),
        "updated_by": str(raw.get("updated_by") or ""),
        "updated_at": raw.get("updated_at"),
    }


def _payload_of(row: Dict) -> Dict:
    """把一"行"投影成**写入载荷** —— 只留白名单里的可编辑字段.

    为什么必须有这一步: ``builtin_rule_rows()`` 返回的是**行**形态 (带 ``builtin``
    / ``updated_at`` 这类由服务端维护的列), 而 ``normalize_rule_payload`` 的
    白名单只认可编辑字段, 多一个键就报"不认识的字段"。直接把它喂进
    ``normalize_rule_payload`` 的后果不是报错那么简单 —— 播种发生在
    ``MySQLRuleStore.__init__`` 里, 一抛就把 ``_broken`` 置上, 于是
    **首次指向空库时整库永远回落 ``builtin-fallback``**: 页面上 5 条规则整整齐齐,
    改了半天没人读, 编辑接口一律 503。

    这个 bug 在 2026-09-17 由 ``tests/test_rule_store.py`` 抓出来 —— 此前所有手工
    验证都在 ``LC_RULE_SOURCE=builtin`` 下做 (store=None), 播种路径从未被执行。
    新增列的同事注意: 服务端维护的列不要塞进 ``_PAYLOAD_KEYS``。
    """
    return {k: v for k, v in (row or {}).items() if k in _PAYLOAD_KEYS}


def _db_values(data: Dict, *, actor: str, include_builtin: bool) -> Dict[str, Any]:
    values: Dict[str, Any] = {
        "rule_id": data.get("rule_id"),
        "name": data.get("name") or "",
        "description": data.get("description") or "",
        "skeleton": data.get("skeleton"),
        "params": json.dumps(data.get("params") or {}, ensure_ascii=False),
        "severity": data.get("severity") or "warning",
        "enabled": 1 if data.get("enabled", True) else 0,
        "source": data.get("source") or "",
        "sort_order": _as_int(data.get("sort_order"), 100),
        "effective_from": data.get("effective_from"),
        "effective_until": data.get("effective_until"),
        "error_message": str(data.get("error_message") or "")[:255],
        "updated_by": str(actor or "")[:32],
    }
    if include_builtin:
        values["builtin"] = 1 if data.get("builtin") else 0
    return values


def _skeleton_defaults(skeleton) -> Dict[str, Any]:
    """某骨架的默认载荷 —— 优先取内置定义 (名称/文案/出处都对齐), 否则用骨架默认."""
    for row in builtin_rule_rows():
        if row["skeleton"] == skeleton.key:
            return _payload_of(row)
    return {
        "skeleton": skeleton.key,
        "name": skeleton.label,
        "description": skeleton.description,
        "params": skeleton.defaults(),
        "severity": skeleton.default_severity,
        "source": skeleton.default_source,
        "sort_order": skeleton.sort_order,
        "enabled": True,
    }


# ============ 加载策略 ============ #
@dataclass
class RuleLoadResult:
    """一次规则加载的结果 —— 显式区分"行"与"能用的规则".

    ``rows`` 是给界面看的 (含骨架已失效的孤儿规则, 便于人工删除);
    ``rules`` 是**真正能参与评估**的那些。两者刻意不是同一份:
    参数坏掉的行如果混进 ``rules``, 装配时就会抛异常 —— 一个坏参数会把
    整个服务带下来, 或者(更糟)被 try/except 吞掉后静默少一条 BLOCK 规则。
    """

    rules: List[Rule]
    rows: List[Dict]
    source: str
    invalid: List[str] = field(default_factory=list)

    @property
    def degraded(self) -> bool:
        return self.source in DEGRADED_RULE_SOURCES

    def brief(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "degraded": self.degraded,
            "total": len(self.rules),
            "enabled": sum(1 for r in self.rules if r.enabled),
            "disabled": sum(1 for r in self.rules if not r.enabled),
            "invalid": list(self.invalid),
            "orphan": sum(1 for r in self.rows if not r.get("recognized", True)),
        }


def load_rules(store=None) -> RuleLoadResult:
    """决定本次用哪一套规则 —— 引擎可达状态里唯一的分支点."""
    if store is None:
        return _from_rows(builtin_rule_rows(), RULE_SOURCE_BUILTIN)

    try:
        rows = store.list_all()
    except Exception as e:                                    # noqa: BLE001
        log.error("规则库读取失败 — 本次回落内置 %d 条合规规则。原因: %s "
                  "(排查: MySQL 是否在跑 / 表 %s 是否可读 / LC_MYSQL_*)",
                  len(builtin_rule_rows()), e, RULE_TABLE)
        return _from_rows(builtin_rule_rows(), RULE_SOURCE_FALLBACK)

    usable = [r for r in rows if r.get("recognized", True)]
    orphans = len(rows) - len(usable)
    if orphans:
        log.warning("规则库有 %d 条规则的骨架在当前代码里已不存在 —— 已排除在"
                    "评估之外, 请在规则库页面确认删除", orphans)

    if not usable:
        log.error("规则库为空 (或全部无法识别) —— **这是静默失效高危场景**: "
                  "等于推荐完全不做合规拦截。本次回落内置 %d 条并显式标注 %s",
                  len(builtin_rule_rows()), RULE_SOURCE_EMPTY_GUARD)
        return _from_rows(builtin_rule_rows(), RULE_SOURCE_EMPTY_GUARD)

    result = _from_rows(usable, RULE_SOURCE_MYSQL)
    if not result.rules:
        log.error("规则库里所有规则都无法构建 —— 回落内置兜底 "
                  "(库里这 %d 条规则请逐条修参数或删除)", len(usable))
        fallback = _from_rows(builtin_rule_rows(), RULE_SOURCE_EMPTY_GUARD)
        fallback.invalid = result.invalid
        return fallback
    return result


def _from_rows(rows: List[Dict], source: str) -> RuleLoadResult:
    """把行逐条转成 ``Rule``; 转不了的单条跳过并记进 ``invalid`` (不抛)."""
    rules: List[Rule] = []
    invalid: List[str] = []
    for row in rows:
        try:
            rules.append(rule_from_row(row))
        except Exception as e:                                # noqa: BLE001
            rid = str(row.get("rule_id") or "")
            invalid.append(rid)
            log.error("规则 %s 无法构建 (参数与骨架不匹配?) —— 本条未参与评估, "
                      "**推荐会因此少一道检查**: %s", rid, e)
    return RuleLoadResult(rules=rules, rows=rows, source=source, invalid=invalid)


def reload_into(engine: RuleEngine, store=None) -> RuleLoadResult:
    """把规则库最新内容**原地**搬到常驻引擎上, 返回加载结果.

    为什么原地搬而不是换引擎: ``ComplianceAgent`` 在构造时就持有引擎引用
    (``api/server.py`` 装配时注入), 换实例会让 agent 继续用旧规则 ——
    表现是"规则改了但推荐结果没变"。见 ``RuleEngine.replace_all``。
    """
    result = load_rules(store)
    engine.replace_all(result.rules)
    if result.invalid:
        log.warning("有 %d 条规则因参数无效未生效 (%s) —— 规则库页面会标红",
                    len(result.invalid), "、".join(result.invalid))
    return result


def build_rule_engine(store=None) -> Tuple[RuleEngine, RuleLoadResult]:
    """装配一个**新**引擎 (启动期用) —— 连同加载结果一起返回."""
    result = load_rules(store)
    engine = RuleEngine()
    engine.replace_all(result.rules)
    return engine, result


def rule_to_api(row: Dict, *, include_schema: bool = False) -> Dict[str, Any]:
    """规则行 → 接口出参 (给前端的展示形态)."""
    skeleton = get_skeleton(row.get("skeleton"))
    out: Dict[str, Any] = {
        "rule_id": row.get("rule_id"),
        "name": row.get("name"),
        "description": row.get("description"),
        "severity": row.get("severity"),
        "enabled": bool(row.get("enabled", True)),
        "skeleton": row.get("skeleton"),
        "skeleton_label": skeleton.label if skeleton else "",
        "source": row.get("source") or "",
        "builtin": bool(row.get("builtin")),
        "sort_order": _as_int(row.get("sort_order"), 100),
        "updated_by": row.get("updated_by") or "",
        "recognized": bool(skeleton) and bool(row.get("recognized", True)),
        "params": row.get("params") or {},
        "error_message": row.get("error_message") or "",
    }
    if skeleton:
        try:
            params = skeleton.normalize_params(row.get("params"))
            out["params"] = params
            out["summary"] = skeleton.summary_for(params)
            # 空 = 按骨架渲染; 有值 = 管理员显式写的自定义文案
            out["message"] = (row.get("error_message")
                              or skeleton.message_for(params))
            out["custom_message"] = bool(row.get("error_message"))
        except ParamError as e:
            out["summary"] = f"参数无效：{e}"
            out["message"] = ""
            out["custom_message"] = False
            out["invalid"] = str(e)
    else:
        out["summary"] = ""
        out["message"] = ""
        out["custom_message"] = False
    for key in ("effective_from", "effective_until", "updated_at"):
        value = row.get(key)
        out[key] = (value.isoformat(sep=" ", timespec="seconds")
                    if hasattr(value, "isoformat") else (value or ""))
    if include_schema:
        out["params_schema"] = ([p.to_api() for p in skeleton.params]
                                if skeleton else [])
    return out


def rules_for_api(rows: List[Dict]) -> List[Dict]:
    """列表出参 —— 顺带把骨架参数说明带上 (前端编辑表单要用)."""
    return [rule_to_api(r, include_schema=True) for r in rows]


__all__ = [
    "RULE_TABLE", "MAX_RULES", "SKELETONS",
    "RULE_SOURCE_MYSQL", "RULE_SOURCE_BUILTIN", "RULE_SOURCE_FALLBACK",
    "RULE_SOURCE_EMPTY_GUARD", "DEGRADED_RULE_SOURCES",
    "RULE_DDL", "RuleStoreError", "RuleNotFound", "RuleConflict",
    "BuiltinProtected", "MySQLRuleStore", "RuleLoadResult",
    "load_rules", "reload_into", "build_rule_engine",
    "rule_to_api", "rules_for_api",
]
