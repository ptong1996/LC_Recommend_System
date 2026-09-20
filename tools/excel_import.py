# _*_ coding : utf-8 _*_
"""从业务表《开放式产品业绩表现统计》导入产品库 —— **表头自适应**解析.

定位
只做"Excel 读表 + 表头识别"这一件事; 字段口径 (风险等级 / 最短持有期 / 流动性 /
产品分类 / 系列拆分 / 基准区间) 全部委托 ``tools/product_schema.normalize_record``
—— 与 ``tools/product_sync.py`` (从产品系统接口同步) 共用同一套规则.

调用方
- ``api/routes.py`` 的 ``POST /api/products/import``  (界面「📥 导入产品库」)
- ``scripts/build_product_library.py``                  (命令行建库)

### 为什么不在代码里写死列位
早期 ``build_product_library.py`` 用的是固定列位表 (``COL``: 第 3 列=子代码…)。
列位一旦写死, 上游"多加一列 / 调一下顺序"就会**静默错位** —— 比如把"近1个月年化"
的数据读进"近3个月年化", 没有任何报错, 产品库里全是错的数, 而且看不出来。
现在改成: **读表头文本 → 用 ``product_schema.FIELD_ALIASES`` 反查列**。列序变了
照样认得, 新增列自动忽略。只有整张表连"产品子代码/产品名称/风险等级"都认不出来时,
才退回固定列位 (并在报告里明确标出来, 见 ``HeaderMap.sources``)。

### 表结构约定
第 1 行是备注; **第 2 行是大类 (产品基本要素/估值系统/风险系统/投研风控),
第 3 行是真正的列名** (第 4 行是合并单元格的延续, 无内容); 数据从第 5 行起。

### 匹配顺序 (踩过坑)
**精确匹配优先 → 再最长别名包含匹配**。原因是表里同时存在
"成立以来最大回撤" 与 "成立以来最大回撤修复天数", 前者是后者的子串 ——
只做包含匹配会把修复天数当成回撤幅度写进档案。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field as dc_field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tools.product_schema import (
    FIELD_ALIASES, REQUIRED_FIELDS, normalize_record, to_iso_date, to_text,
)

log = logging.getLogger("lc_recommend_system.excel_import")

# 表头行 / 首个数据行 (1-based)
HEADER_ROWS: Tuple[int, ...] = (2, 3)
FIRST_DATA_ROW = 5

DEFAULT_SHEET = "已确认净值"

# 固定列位兜底 —— 仅当表头识别不出关键列时启用 (见模块 docstring)
FALLBACK_COLUMNS: Dict[str, int] = {
    "data_date": 1, "parent_code": 2, "product_id": 3, "name": 4,
    "inception_date": 5, "sale_channel": 6, "risk_level": 7, "open_type": 8,
    "next_open_start": 9, "next_open_end": 10, "min_hold_raw": 11,
    "benchmark": 12, "benchmark_lower": 13, "benchmark_upper": 14,
    "nav_date": 15, "latest_nav": 16,
    "ret_current": 17, "ret_m1": 18, "ret_m3": 19, "ret_m6": 20,
    "ret_m12": 21, "ret_ytd": 22, "ret_since": 23,
    "dd_m1": 24, "dd_m3": 25, "dd_m6": 26, "dd_m12": 27,
    "dd_ytd": 28, "dd_since": 29, "recovery_days": 30,
    "wr_m1": 31, "wr_m3": 32, "wr_m6": 33, "wr_m12": 34,
    "wr_ytd": 35, "wr_since": 36,
    "eq_ratio": 37, "cm_ratio": 38, "eq_cm_ratio": 39,
}


# 表头文本归一化                                                               #
_PUNCT_RE = re.compile(r"[（(][^)）]*[)）]")
_SPACE_RE = re.compile(r"[\s\u3000]+")
_SEP_RE = re.compile(r"[·・\-—_/／\\:：,，.。;；]+")


def norm_header(text: Any) -> str:
    """表头文本 → 匹配用的规范化形式.

    全角转半角 (``unicodedata.NFKC``)、去掉括号及其中内容 (``（天）``/``(元)``)、
    去掉空白与分隔符。于是 "客户最短投资周期（天）" → "客户最短投资周期",
    正好与 ``FIELD_ALIASES`` 里的写法对上。
    """
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text))
    s = _PUNCT_RE.sub("", s)
    s = _SPACE_RE.sub("", s)
    s = _SEP_RE.sub("", s)
    return s.strip().lower()


# 别名反向索引: 归一化别名 → 规范字段名                                         #
def _build_alias_index() -> Tuple[Dict[str, str], List[Tuple[str, str]], Dict[str, List[str]]]:
    """→ (精确索引, 按长度降序的 (别名, 规范名) 列表, 冲突表)."""
    exact: Dict[str, str] = {}
    conflicts: Dict[str, List[str]] = {}
    for canonical, aliases in FIELD_ALIASES.items():
        for a in aliases:
            key = norm_header(a)
            if not key:
                continue
            prev = exact.get(key)
            if prev is not None and prev != canonical:
                # 同一个写法指向两个字段 —— 匹配必然出歧义, 暴露出来而不是默默取一个
                conflicts.setdefault(key, sorted({prev, canonical}))
                continue
            exact[key] = canonical
    by_len = sorted(((k, v) for k, v in exact.items()), key=lambda kv: -len(kv[0]))
    return exact, by_len, conflicts


_EXACT_INDEX, _ALIAS_BY_LEN, ALIAS_CONFLICTS = _build_alias_index()

# 太短的别名不参与"包含匹配" —— 否则 "中" / "低" 这种会到处误命中
MIN_CONTAINS_LEN = 3


def match_header(texts: Sequence[Any]) -> Tuple[Optional[str], str]:
    """一组候选表头文本 → (规范字段名, 命中方式).

    :param texts: 同一列的候选文本, **叶子行在前** (第 3 行 → 第 2 行).
    :returns: ``(字段名, "exact"/"contains"/"ambiguous:<a>/<b>"/"")``
    """
    cands = [norm_header(t) for t in texts]
    cands = [c for c in cands if c]
    if not cands:
        return None, ""

    for c in cands:                                  # 1. 精确
        hit = _EXACT_INDEX.get(c)
        if hit:
            return hit, "exact"

    hits: List[Tuple[int, str]] = []                 # 2. 最长别名包含
    for c in cands:
        for alias, canonical in _ALIAS_BY_LEN:
            if len(alias) < MIN_CONTAINS_LEN:
                break                                # 已按长度降序, 后面的更短
            if alias in c:
                hits.append((len(alias), canonical))
                break
    if not hits:
        return None, ""
    hits.sort(key=lambda h: -h[0])
    best_len = hits[0][0]
    top = {canon for ln, canon in hits if ln == best_len}
    if len(top) > 1:
        return None, "ambiguous:" + "/".join(sorted(top))
    return hits[0][1], "contains"


@dataclass
class HeaderMap:
    """列识别结果 —— 让"哪一列是怎么来的"可追溯 (报告里会展示)."""

    columns: Dict[str, int] = dc_field(default_factory=dict)     # 规范名 → 列号
    sources: Dict[str, str] = dc_field(default_factory=dict)     # 规范名 → header/fallback
    labels: Dict[str, str] = dc_field(default_factory=dict)      # 规范名 → 原表头文本
    unknown: List[str] = dc_field(default_factory=list)          # 未识别的列 (含列号)
    warnings: List[str] = dc_field(default_factory=list)
    mode: str = "header"                                         # header / fallback

    @property
    def recognized(self) -> int:
        return len(self.columns)

    @property
    def missing_required(self) -> List[str]:
        return [f for f in REQUIRED_FIELDS if f not in self.columns]

    def to_dict(self) -> Dict:
        return {
            "mode": self.mode,
            "recognized": self.recognized,
            "missing_required": self.missing_required,
            "fallback_fields": sorted(k for k, v in self.sources.items() if v == "fallback"),
            "unknown": self.unknown[:20],
            "warnings": self.warnings,
            "columns": {k: self.columns[k] for k in sorted(self.columns, key=self.columns.get)},
        }


def map_columns(ws, *, header_rows: Sequence[int] = HEADER_ROWS) -> HeaderMap:
    """读表头 → ``HeaderMap``.

    逐列收集第 2/3 行的文本 (叶子行在前), 用 ``FIELD_ALIASES`` 反查。
    整表认不出关键列 (product_id/name/risk_level) 时退回固定列位。
    """
    hm = HeaderMap()
    header_cells = {r: list(next(ws.iter_rows(min_row=r, max_row=r, values_only=True), ()) or ())
                    for r in header_rows}
    widths = [len(v) for v in header_cells.values()]
    max_col = max(widths) if widths else 0

    for col in range(1, max_col + 1):
        texts = []
        for r in reversed(header_rows):              # 叶子行优先
            row_vals = header_cells[r]
            texts.append(row_vals[col - 1] if col - 1 < len(row_vals) else None)
        canonical, how = match_header(texts)
        label = next((to_text(t) for t in texts if to_text(t)), "")
        if canonical and how in ("exact", "contains"):
            if canonical in hm.columns:
                hm.warnings.append(
                    f"第 {col} 列「{label}」与第 {hm.columns[canonical]} 列重复映射到 "
                    f"{canonical} — 采用靠前的一列")
                continue
            hm.columns[canonical] = col
            hm.sources[canonical] = "header"
            hm.labels[canonical] = label
            continue
        if how.startswith("ambiguous"):
            hm.warnings.append(f"第 {col} 列「{label}」表头有歧义 ({how.split(':', 1)[1]}) — 已忽略")
        elif label:
            hm.unknown.append(f"第 {col} 列「{label}」")
        else:
            # 空表头: 第 2 行的大类标题跨列合并, 除首列外都是空 —— 不算"未识别"
            continue

    if hm.missing_required:
        # 表头认不出关键列 → 整表退回固定列位 (老表/无表头的表)
        hm.mode = "fallback"
        hm.columns = dict(FALLBACK_COLUMNS)
        hm.sources = {k: "fallback" for k in hm.columns}
        hm.labels = dict(FALLBACK_COLUMNS)
        hm.warnings.insert(0,
            "未能从表头识别出 " + "/".join(hm.missing_required)
            + " — 已按固定列位解析 (若表结构与模板不同, 请核对结果)")
    return hm


# 读数据行                                                                     #
def read_rows(ws, columns: Dict[str, int], *,
              first_data_row: int = FIRST_DATA_ROW) -> List[Dict]:
    """按列号映射把数据行读成 ``[{规范列名: 原值}]`` (不做类型转换).

    缺主键的行直接跳过 —— 表尾常有"合计"之类的空行。
    """
    out: List[Dict] = []
    for cells in ws.iter_rows(min_row=first_data_row, values_only=True):
        if not cells or not any(c is not None and str(c).strip() for c in cells):
            continue
        row = {key: (cells[col - 1] if col - 1 < len(cells) else None)
               for key, col in columns.items()}
        if not to_text(row.get("product_id")):
            continue
        out.append(row)
    return out


@dataclass
class ParseResult:
    """一次 Excel 解析的完整结果 (含"怎么读出来的", 便于界面如实展示)."""

    sheet: str = ""
    sheet_names: List[str] = dc_field(default_factory=list)
    header: HeaderMap = dc_field(default_factory=HeaderMap)
    rows: List[Dict] = dc_field(default_factory=list)
    data_date: Optional[str] = None
    warnings: List[str] = dc_field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def to_dict(self) -> Dict:
        return {
            "sheet": self.sheet,
            "sheet_names": self.sheet_names,
            "row_count": self.row_count,
            "data_date": self.data_date,
            "header": self.header.to_dict(),
            "warnings": self.warnings,
        }

    def summary(self) -> str:
        h = self.header
        head = f"读取 sheet「{self.sheet}」{self.row_count} 行数据"
        how = f"表头识别 {h.recognized} 列" if h.mode == "header" else f"固定列位 {h.recognized} 列"
        if self.data_date:
            return f"{head} (数据日期 {self.data_date}); {how}"
        return f"{head}; {how}"


def pick_sheet(wb, preferred: Optional[str] = None) -> str:
    """选工作表: 优先指定的 → 常用名 → 第一个."""
    names = list(wb.sheetnames)
    if preferred and preferred in names:
        return preferred
    if DEFAULT_SHEET in names:
        return DEFAULT_SHEET
    if not names:
        raise ValueError("工作簿里没有任何工作表")
    return names[0]


def parse_workbook(source, *, sheet: Optional[str] = None,
                   header_rows: Sequence[int] = HEADER_ROWS,
                   first_data_row: int = FIRST_DATA_ROW) -> ParseResult:
    """Excel (路径或 file-like) → ``ParseResult``.

    读表失败一律抛 ``ValueError`` 并带上可读原因 —— 调用方直接把消息给用户看。
    """
    try:
        from openpyxl import load_workbook
    except ImportError as e:                          # pragma: no cover - 依赖缺失
        raise ValueError(f"缺少 openpyxl 依赖, 无法解析 Excel: {e}") from e

    try:
        wb = load_workbook(source, data_only=True, read_only=True)
    except Exception as e:                            # noqa: BLE001
        raise ValueError(
            f"无法打开该文件 (需为 .xlsx/.xlsm 格式的 Excel 工作簿): "
            f"{type(e).__name__}: {e}") from e

    try:
        names = list(wb.sheetnames)
        name = pick_sheet(wb, sheet)
        ws = wb[name]
        hm = map_columns(ws, header_rows=header_rows)
        rows = read_rows(ws, hm.columns, first_data_row=first_data_row)
    finally:
        try:
            wb.close()
        except Exception:                             # noqa: BLE001
            pass

    res = ParseResult(sheet=name, sheet_names=names, header=hm, rows=rows)
    res.warnings.extend(hm.warnings)
    if sheet and sheet != name:
        res.warnings.append(f"指定 sheet「{sheet}」不存在, 已改用「{name}」")
    if not rows:
        res.warnings.append(
            f"该 sheet 第 {first_data_row} 行起没有读到任何带产品代码的数据 "
            f"— 请确认表头结构与模板一致")
    for r in rows:
        dd = to_iso_date(r.get("data_date"))
        if dd:
            res.data_date = dd
            break
    return res


def build_products(rows: Sequence[Dict]) -> Tuple[Dict[str, Dict], List[str], List[str]]:
    """数据行 → ``(products, 重复主键, 缺必填被丢弃的主键)``.

    归一化委托 ``product_schema.normalize_record`` —— 与接口同步同一套口径。
    """
    products: Dict[str, Dict] = {}
    duplicated: List[str] = []
    dropped: List[str] = []
    for row in rows:
        p = normalize_record(row)
        pid = p.get("product_id")
        if not pid:
            continue
        if any(p.get(f) in (None, "") for f in REQUIRED_FIELDS):
            dropped.append(pid)
            continue
        if pid in products:
            duplicated.append(pid)
        products[pid] = p
    return products, duplicated, dropped


def load_products(source, *, sheet: Optional[str] = None, **kw) -> Tuple[Dict[str, Dict], ParseResult]:
    """一步到位: Excel → ``(products, ParseResult)``.

    调用方拿到 ``ParseResult`` 就能如实告诉用户"读了哪个 sheet / 认了几列 /
    哪些列没认出来", 而不是只报一个产品数。
    """
    res = parse_workbook(source, sheet=sheet, **kw)
    products, duplicated, dropped = build_products(res.rows)
    if duplicated:
        res.warnings.append(
            f"表内有重复产品子代码 {len(duplicated)} 个 (后一条覆盖前一条): "
            f"{sorted(set(duplicated))[:5]}")
    if dropped:
        res.warnings.append(
            f"缺必填字段 (产品代码/名称/风险等级) 被丢弃 {len(dropped)} 条: "
            f"{dropped[:5]}")
    log.info("Excel 解析完成: %s; 有效产品 %d 只", res.summary(), len(products))
    return products, res


__all__ = [
    "HEADER_ROWS", "FIRST_DATA_ROW", "DEFAULT_SHEET", "FALLBACK_COLUMNS",
    "ALIAS_CONFLICTS", "HeaderMap", "ParseResult",
    "norm_header", "match_header", "map_columns", "read_rows", "pick_sheet",
    "parse_workbook", "build_products", "load_products",
]
