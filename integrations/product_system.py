# _*_ coding : utf-8 _*_
"""产品系统接口适配层 — 从"产品系统"拉取产品数据.

背景
产品库目前由业务导出的 Excel 一次性建成 (scripts/build_product_library.py).
后续要改成**每日从产品系统接口拉取**, 自动更新本地产品库.

但接口细节 (地址/鉴权/字段名/分页方式) 还没定. 所以这里做的是**适配层**:

    BaseProductSystemClient          ← 契约 (fetch_products 返回原始记录列表)
      ├─ HttpProductSystemClient     ← 通用 REST 客户端 (地址/鉴权/分页全可配)
      ├─ FileProductSystemClient     ← 本地文件 (xlsx/csv/json), 接口没通时的过渡方案
      └─ MockProductSystemClient     ← 联调/单测用的假数据

接口定下来之后, 通常**不需要改任何代码** —— 只需要:
    1. 在 config.py / 环境变量里填 LC_PS_BASE_URL、LC_PS_PATH、鉴权方式;
    2. 若上游字段名与本地不一致, 在 LC_PS_FIELD_MAP 或 FIELD_ALIASES 里补别名.

返回的记录是"原始上游记录"(dict), 字段归一化交给 tools/product_schema.py, 本层
不关心业务口径 —— 职责边界清晰.

环境变量 (见 config.ProductSystemConfig)
    LC_PS_ENABLED        1/0            是否启用自动同步
    LC_PS_PROVIDER       http|file|mock
    LC_PS_BASE_URL       https://xxx    产品系统地址
    LC_PS_PATH           /api/products  取数路径
    LC_PS_METHOD         GET|POST
    LC_PS_AUTH_TYPE      none|bearer|header|basic|query
    LC_PS_AUTH_TOKEN     令牌
    LC_PS_AUTH_HEADER    X-Api-Key      auth_type=header 时的头名
    LC_PS_USERNAME / LC_PS_PASSWORD     auth_type=basic
    LC_PS_RECORDS_PATH   data.list     JSON 里记录数组的位置 (空=响应本身就是数组)
    LC_PS_PAGE_PARAM / LC_PS_PAGE_SIZE_PARAM / LC_PS_PAGE_SIZE
    LC_PS_MAX_PAGES      200
    LC_PS_TIMEOUT        15
    LC_PS_RETRIES        2
    LC_PS_VERIFY_SSL     1/0
    LC_PS_SINCE_PARAM    updated_since  增量拉取参数名 (空=全量)
    LC_PS_EXTRA_PARAMS   k1=v1&k2=v2   额外查询参数
    LC_PS_FILE_PATH      /path/to.xlsx file 模式的取数文件
    LC_PS_FILE_SHEET      已确认净值
"""
from __future__ import annotations

import csv
import json
import logging
import os
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

log = logging.getLogger("lc_recommend_system.product_system")


class ProductSystemError(RuntimeError):
    """产品系统取数失败 (网络/鉴权/协议/数据格式)."""


# 契约                                                                        #
class BaseProductSystemClient(ABC):
    """产品系统客户端契约.

    实现方只需保证 ``fetch_products()`` 返回**原始记录列表**;
    字段名映射 / 类型转换 / 校验由 tools/product_schema.py + tools/product_sync.py 负责.
    """

    kind: str = "base"

    @abstractmethod
    def fetch_products(self, since: Optional[str] = None) -> List[Dict]:
        """拉取产品记录.

        :param since: 增量拉取的起始时间 (ISO 字符串); None = 全量.
                      不支持的实现可以直接忽略该参数.
        """

    @property
    def name(self) -> str:
        return self.kind

    def describe(self) -> Dict:
        return {"kind": self.kind, "name": self.name}

    def health(self) -> Dict:
        """连通性自检 — 不抛异常, 返回 {ok, detail, elapsed_ms}."""
        t0 = time.time()
        try:
            records = self.fetch_products()
            return {"ok": True, "records": len(records),
                    "elapsed_ms": int((time.time() - t0) * 1000)}
        except Exception as e:                       # noqa: BLE001 — 自检不该炸
            return {"ok": False, "detail": f"{type(e).__name__}: {e}",
                    "elapsed_ms": int((time.time() - t0) * 1000)}


# 1. 通用 HTTP 客户端                                                          #
class HttpProductSystemClient(BaseProductSystemClient):
    """通用 REST 客户端 — 地址/鉴权/分页/响应路径全部可配.

    默认假定一个很常见的形态::

        GET {base_url}{path}?page=1&page_size=500
        Authorization: Bearer <token>
        →
        {"code": 0, "data": {"list": [ {...}, {...} ] }}

    其中记录数组的位置由 ``records_path`` 指定 ("data.list"); 传空字符串则要求
    响应体本身就是数组. 分页靠"返回条数 < page_size 即停止"判断, 同时受
    ``max_pages`` 保护.
    """

    kind = "http"

    def __init__(self,
                 base_url: str,
                 path: str = "/products",
                 method: str = "GET",
                 auth_type: str = "none",
                 auth_token: str = "",
                 auth_header: str = "Authorization",
                 auth_query_key: str = "token",
                 username: str = "",
                 password: str = "",
                 records_path: str = "",
                 page_param: str = "page",
                 page_size_param: str = "page_size",
                 page_size: int = 500,
                 max_pages: int = 200,
                 since_param: str = "",
                 timeout: float = 15.0,
                 retries: int = 2,
                 verify_ssl: bool = True,
                 extra_params: Optional[Dict[str, str]] = None,
                 extra_headers: Optional[Dict[str, str]] = None):
        if not base_url:
            raise ProductSystemError("产品系统地址未配置 (LC_PS_BASE_URL)")
        self.base_url = base_url.rstrip("/")
        self.path = path
        self.method = method.upper()
        self.auth_type = (auth_type or "none").lower()
        self.auth_token = auth_token
        self.auth_header = auth_header
        self.auth_query_key = auth_query_key
        self.username = username
        self.password = password
        self.records_path = (records_path or "").strip()
        self.page_param = page_param
        self.page_size_param = page_size_param
        self.page_size = max(1, int(page_size))
        self.max_pages = max(1, int(max_pages))
        self.since_param = since_param
        self.timeout = float(timeout)
        self.retries = max(0, int(retries))
        self.verify_ssl = bool(verify_ssl)
        self.extra_params = dict(extra_params or {})
        self.extra_headers = dict(extra_headers or {})

    @property
    def name(self) -> str:
        return f"http:{self.base_url}{self.path}"

    def describe(self) -> Dict:
        return {
            "kind": self.kind, "name": self.name,
            "url": f"{self.base_url}{self.path}", "method": self.method,
            "auth_type": self.auth_type,
            "records_path": self.records_path or "(root)",
            "page_param": self.page_param, "page_size": self.page_size,
            "since_param": self.since_param or "(全量)",
            "timeout": self.timeout, "retries": self.retries,
        }

    # ---------------- 内部 ---------------- #
    def _headers(self) -> Dict[str, str]:
        h = {"Accept": "application/json", **self.extra_headers}
        if self.auth_type == "bearer" and self.auth_token:
            h[self.auth_header or "Authorization"] = f"Bearer {self.auth_token}"
        elif self.auth_type == "header" and self.auth_token:
            h[self.auth_header or "X-Api-Key"] = self.auth_token
        return h

    def _params(self, page: int, since: Optional[str]) -> Dict[str, Any]:
        p: Dict[str, Any] = dict(self.extra_params)
        p[self.page_param] = page
        p[self.page_size_param] = self.page_size
        if since and self.since_param:
            p[self.since_param] = since
        if self.auth_type == "query" and self.auth_token:
            p[self.auth_query_key] = self.auth_token
        return p

    def _request(self, page: int, since: Optional[str]) -> Any:
        try:
            import requests
        except ImportError as e:                     # pragma: no cover
            raise ProductSystemError(
                "缺少 requests 依赖 — 请 pip install requests"
            ) from e

        url = f"{self.base_url}{self.path}"
        auth = ((self.username, self.password)
                if self.auth_type == "basic" else None)
        last_err: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            try:
                if self.method == "POST":
                    resp = requests.post(
                        url, json=self._params(page, since), headers=self._headers(),
                        auth=auth, timeout=self.timeout, verify=self.verify_ssl,
                    )
                else:
                    resp = requests.get(
                        url, params=self._params(page, since), headers=self._headers(),
                        auth=auth, timeout=self.timeout, verify=self.verify_ssl,
                    )
                if resp.status_code >= 400:
                    raise ProductSystemError(
                        f"产品系统返回 HTTP {resp.status_code}: {resp.text[:200]}"
                    )
                return resp.json()
            except Exception as e:                   # noqa: BLE001
                last_err = e
                if attempt < self.retries:
                    backoff = 0.6 * (2 ** attempt)
                    log.warning("产品系统取数失败 (第 %d 次), %.1fs 后重试: %s",
                                attempt + 1, backoff, e)
                    time.sleep(backoff)
        raise ProductSystemError(f"产品系统取数失败: {last_err}") from last_err

    @staticmethod
    def extract_records(payload: Any, records_path: str) -> List[Dict]:
        """从响应体里挖出记录数组.

        支持:
            1) 响应本身就是数组                       → records_path=""
            2) {"data": {"list": [...]}}             → records_path="data.list"
            3) {"data": [...]}                       → records_path="data"
            4) {"code":0,"data":{"records":[...]}}   → records_path="data.records"
        ``records_path`` 没配上时, 会依次探测常见的包装键.
        """
        if isinstance(payload, list):
            return [r for r in payload if isinstance(r, dict)]

        def _dig(obj: Any, dotted: str):
            cur = obj
            for part in dotted.split("."):
                if not part:
                    continue
                if isinstance(cur, dict):
                    cur = cur.get(part)
                elif isinstance(cur, list) and part.isdigit():
                    idx = int(part)
                    cur = cur[idx] if idx < len(cur) else None
                else:
                    return None
            return cur

        if records_path:
            found = _dig(payload, records_path)
            if found is None:
                raise ProductSystemError(
                    f"响应里找不到记录数组: records_path={records_path!r}; "
                    f"顶层键={list(payload)[:8] if isinstance(payload, dict) else type(payload)}"
                )
            if not isinstance(found, list):
                raise ProductSystemError(
                    f"records_path={records_path!r} 指向的不是数组 (是 {type(found).__name__})"
                )
            return [r for r in found if isinstance(r, dict)]

        # 自动探测常见包装
        if isinstance(payload, dict):
            for key in ("data", "result", "records", "list", "items", "rows", "products"):
                v = payload.get(key)
                if isinstance(v, list):
                    return [r for r in v if isinstance(r, dict)]
                if isinstance(v, dict):
                    for k2 in ("list", "records", "items", "rows", "products"):
                        if isinstance(v.get(k2), list):
                            return [r for r in v[k2] if isinstance(r, dict)]
            raise ProductSystemError(
                f"响应里找不到记录数组 — 顶层键={list(payload)[:8]}; "
                f"请用 LC_PS_RECORDS_PATH 指定位置"
            )
        raise ProductSystemError(f"无法解析的响应类型: {type(payload).__name__}")

    # ---------------- 对外 ---------------- #
    def fetch_products(self, since: Optional[str] = None) -> List[Dict]:
        out: List[Dict] = []
        for page in range(1, self.max_pages + 1):
            payload = self._request(page, since)
            batch = self.extract_records(payload, self.records_path)
            out.extend(batch)
            if len(batch) < self.page_size:
                break
        log.info("产品系统取数完成: %d 条 (base=%s, since=%s)",
                 len(out), self.base_url, since or "-")
        return out


# 2. 本地文件客户端 (接口没通时的过渡方案)                                       #
class FileProductSystemClient(BaseProductSystemClient):
    """从本地文件取数 — 支持 .xlsx / .csv / .json.

    xlsx 复用 ``scripts/build_product_library.py`` 的列位映射 (业务现用的统计表
    格式), csv/json 则按字段名直读. 这样在产品系统接口还没开通之前, 运维只要把
    每天导出的表丢到约定目录, 定时任务就能照常跑通整条链路.
    """

    kind = "file"

    def __init__(self, file_path: str, sheet: str = "", records_path: str = ""):
        if not file_path:
            raise ProductSystemError("文件模式未配置取数文件 (LC_PS_FILE_PATH)")
        self.file_path = os.path.expanduser(file_path)
        self.sheet = sheet
        self.records_path = records_path

    @property
    def name(self) -> str:
        return f"file:{os.path.basename(self.file_path)}"

    def describe(self) -> Dict:
        return {"kind": self.kind, "name": self.name,
                "file": self.file_path, "sheet": self.sheet or "(首个)",
                "exists": os.path.exists(self.file_path)}

    def fetch_products(self, since: Optional[str] = None) -> List[Dict]:
        if not os.path.exists(self.file_path):
            raise ProductSystemError(f"取数文件不存在: {self.file_path}")
        ext = os.path.splitext(self.file_path)[1].lower()
        if ext in (".xlsx", ".xlsm"):
            return self._read_xlsx()
        if ext == ".csv":
            return self._read_csv()
        if ext == ".json":
            return self._read_json()
        raise ProductSystemError(f"不支持的文件类型: {ext}")

    # ---------------- 各格式 ---------------- #
    def _read_xlsx(self) -> List[Dict]:
        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        import sys
        if _root not in sys.path:
            sys.path.insert(0, _root)
        from scripts.build_product_library import COL, FIRST_DATA_ROW
        from tools.product_schema import to_text

        try:
            from openpyxl import load_workbook
        except ImportError as e:                     # pragma: no cover
            raise ProductSystemError("读取 xlsx 需要 openpyxl — pip install openpyxl") from e

        wb = load_workbook(self.file_path, data_only=True, read_only=True)
        try:
            sheet = self.sheet if (self.sheet and self.sheet in wb.sheetnames) \
                else wb.sheetnames[0]
            ws = wb[sheet]
            rows: List[Dict] = []
            for cells in ws.iter_rows(min_row=FIRST_DATA_ROW, values_only=True):
                if not cells:
                    continue
                row = {k: (cells[c - 1] if c - 1 < len(cells) else None)
                       for k, c in COL.items()}
                if not to_text(row.get("product_id")):
                    continue
                rows.append(row)
            log.info("文件取数 (xlsx): %s[%s] → %d 行", self.file_path, sheet, len(rows))
            return rows
        finally:
            wb.close()

    def _read_csv(self) -> List[Dict]:
        for enc in ("utf-8-sig", "utf-8", "gbk"):
            try:
                with open(self.file_path, newline="", encoding=enc) as f:
                    return [dict(r) for r in csv.DictReader(f)]
            except UnicodeDecodeError:
                continue
        raise ProductSystemError(f"CSV 解码失败 (试过 utf-8/gbk): {self.file_path}")

    def _read_json(self) -> List[Dict]:
        with open(self.file_path, encoding="utf-8") as f:
            payload = json.load(f)
        if isinstance(payload, dict) and "products" in payload:
            v = payload["products"]
            return list(v.values()) if isinstance(v, dict) else list(v)
        return HttpProductSystemClient.extract_records(payload, self.records_path)


# 3. Mock 客户端 (联调 / 单测)                                                 #
class MockProductSystemClient(BaseProductSystemClient):
    """假客户端 — 直接吃一份记录列表, 用于单测与联调."""

    kind = "mock"

    def __init__(self, records: Optional[List[Dict]] = None,
                 fail_times: int = 0, name: str = "mock-product-system"):
        self.records = list(records or [])
        self._fail_times = fail_times
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def describe(self) -> Dict:
        return {"kind": self.kind, "name": self.name, "records": len(self.records)}

    def fetch_products(self, since: Optional[str] = None) -> List[Dict]:
        if self._fail_times > 0:
            self._fail_times -= 1
            raise ProductSystemError("模拟的产品系统故障")
        return [dict(r) for r in self.records]


# 4. 工厂                                                                      #
def create_client(cfg) -> BaseProductSystemClient:
    """按配置造客户端.

    :param cfg: config.ProductSystemConfig (或任何有同名属性的对象)
    """
    provider = (getattr(cfg, "provider", "") or "http").lower()
    if provider == "file":
        return FileProductSystemClient(
            file_path=getattr(cfg, "file_path", ""),
            sheet=getattr(cfg, "file_sheet", ""),
            records_path=getattr(cfg, "records_path", ""),
        )
    if provider == "mock":
        return MockProductSystemClient()
    return HttpProductSystemClient(
        base_url=getattr(cfg, "base_url", ""),
        path=getattr(cfg, "path", "/products"),
        method=getattr(cfg, "method", "GET"),
        auth_type=getattr(cfg, "auth_type", "none"),
        auth_token=getattr(cfg, "auth_token", ""),
        auth_header=getattr(cfg, "auth_header", "Authorization"),
        auth_query_key=getattr(cfg, "auth_query_key", "token"),
        username=getattr(cfg, "username", ""),
        password=getattr(cfg, "password", ""),
        records_path=getattr(cfg, "records_path", ""),
        page_param=getattr(cfg, "page_param", "page"),
        page_size_param=getattr(cfg, "page_size_param", "page_size"),
        page_size=getattr(cfg, "page_size", 500),
        max_pages=getattr(cfg, "max_pages", 200),
        since_param=getattr(cfg, "since_param", ""),
        timeout=getattr(cfg, "timeout", 15.0),
        retries=getattr(cfg, "retries", 2),
        verify_ssl=getattr(cfg, "verify_ssl", True),
        extra_params=getattr(cfg, "extra_params", None),
        extra_headers=getattr(cfg, "extra_headers", None),
    )


__all__ = [
    "ProductSystemError", "BaseProductSystemClient",
    "HttpProductSystemClient", "FileProductSystemClient",
    "MockProductSystemClient", "create_client",
]
