# _*_ coding : utf-8 _*_
"""市场指数行情 — 沪深核心指数 + 银行/债券指数 (真实数据, 带缓存与降级).

数据来源
按 ``MarketIndexConfig.provider`` 选择, 默认 ``auto`` = 依次尝试:

    1. **腾讯行情**  http://qt.gtimg.cn/q=sh000001          (实时快照, 免 key)
                    https://web.ifzq.gtimg.cn/.../fqkline   (日线, 用于走势)
    2. **新浪行情**  http://hq.sinajs.cn/list=s_sh000001     (实时快照, 免 key)
    3. **本地缓存**  data/market_indices_cache.json          (上次成功的行情)
    4. **内置快照**  INDEX_SNAPSHOT                          (纯离线演示数据)

任何一步失败都**自动降级**到下一步, 并且返回值里的 ``source`` 字段会如实标注
数据到底来自哪里 —— 前端顶部展示条据此打标签, 不会把演示数据伪装成实时行情.
也可以设 ``LC_INDEX_OFFLINE=1`` 直接锁死在离线模式 (内网演示/无外网环境).

关于"银行指数"
- ``399986 中证银行`` 是**银行股**指数 (权益类) —— 适合给含权产品做参照;
- ``000012 上证国债指数`` 是**债券**指数 —— 固定收益类/现金管理类产品拿它当
  业绩参照才合理 (库内 130/147 只是固收类). 所以固收类产品的同类基准改用国债
  指数, 见 tools/product_performance.py 的 BENCHMARK_BY_TYPE.
"""
from __future__ import annotations

import json
import logging
import math
import random
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("lc_recommend_system.market_index")

# 指数清单 (唯一口径: code 为 6 位代码, symbol 为行情接口用的带市场前缀代码)     #
INDEX_UNIVERSE: List[Dict] = [
    {"code": "000001", "symbol": "sh000001", "name": "上证指数", "market": "SH",
     "category": "index", "show": True},
    {"code": "399001", "symbol": "sz399001", "name": "深证成指", "market": "SZ",
     "category": "index", "show": True},
    {"code": "000300", "symbol": "sh000300", "name": "沪深300", "market": "SH",
     "category": "index", "show": True},
    {"code": "399006", "symbol": "sz399006", "name": "创业板指", "market": "SZ",
     "category": "index", "show": True},
    {"code": "000016", "symbol": "sh000016", "name": "上证50", "market": "SH",
     "category": "index", "show": True},
    {"code": "399986", "symbol": "sz399986", "name": "中证银行", "market": "SZ",
     "category": "sector", "show": True},
    {"code": "000012", "symbol": "sh000012", "name": "上证国债指数", "market": "SH",
     "category": "bond", "show": True},
]

# 业绩对比用的基准指数
BENCHMARK_EQUITY = "000300"     # 沪深300 — 含权类
BENCHMARK_BANK = "399986"       # 中证银行 — 银行股 (权益)
BENCHMARK_BOND = "000012"       # 上证国债指数 — 固收类

# 离线兜底快照 (仅在"缓存也没有"时使用) —— 前端会标注为演示数据
SNAPSHOT_DATE = "2026-09-15"
SNAPSHOT_SOURCE = "local-snapshot"
INDEX_SNAPSHOT: List[Dict] = [
    {"code": "000001", "name": "上证指数", "market": "SH", "category": "index",
     "close": 3428.62, "change_pct": 0.0042, "vol": 0.0085},
    {"code": "399001", "name": "深证成指", "market": "SZ", "category": "index",
     "close": 10865.31, "change_pct": 0.0068, "vol": 0.0105},
    {"code": "000300", "name": "沪深300", "market": "SH", "category": "index",
     "close": 3998.75, "change_pct": 0.0035, "vol": 0.0092},
    {"code": "399006", "name": "创业板指", "market": "SZ", "category": "index",
     "close": 2276.45, "change_pct": -0.0021, "vol": 0.0150},
    {"code": "000016", "name": "上证50", "market": "SH", "category": "index",
     "close": 2760.18, "change_pct": 0.0028, "vol": 0.0080},
    {"code": "399986", "name": "中证银行", "market": "SZ", "category": "sector",
     "close": 7124.60, "change_pct": -0.0012, "vol": 0.0078},
    {"code": "000012", "name": "上证国债指数", "market": "SH", "category": "bond",
     "close": 230.48, "change_pct": 0.0001, "vol": 0.0006},
]

_BY_CODE = {i["code"]: i for i in INDEX_UNIVERSE}
_BY_SYMBOL = {i["symbol"]: i for i in INDEX_UNIVERSE}


# 配置 (延迟读取, 允许运行期改环境变量)                                          #
def _cfg():
    """读 MarketIndexConfig (每次读, 便于测试/运行期切换)."""
    try:
        from config import MarketIndexConfig
        return MarketIndexConfig.from_env()
    except Exception:                                  # pragma: no cover
        from config import MarketIndexConfig
        return MarketIndexConfig()


def _pure_local() -> bool:
    """``provider=local`` = 只用内置快照, **连缓存也不看**.

    与 ``offline=True`` 的区别:
        offline=True   不联网, 但允许用上次成功的真实缓存 (真实但可能过期)
        provider=local 完全确定性, 永远返回内置快照 —— 单测/离线演示用这个
    """
    return _cfg().provider == "local"


def visible_universe() -> List[Dict]:
    """要展示的指数清单 (受 LC_INDEX_SYMBOLS 过滤)."""
    cfg = _cfg()
    if not cfg.symbols:
        return [i for i in INDEX_UNIVERSE if i.get("show", True)]
    wanted = set(cfg.symbols)
    out = [i for i in INDEX_UNIVERSE if i["code"] in wanted or i["symbol"] in wanted]
    return out or [i for i in INDEX_UNIVERSE if i.get("show", True)]


# 缓存                                                                        #
class IndexCache:
    """行情缓存 — 落盘到 data/market_indices_cache.json.

    作用: (1) 避免高频请求打爆上游; (2) 断网时仍能看到"上次成功的行情".
    """

    _lock = threading.Lock()

    def __init__(self, path: Optional[str] = None):
        cfg = _cfg()
        root = Path(__file__).resolve().parent.parent
        self.path = Path(path or cfg.cache_file
                         or (root / "data" / "market_indices_cache.json"))
        self._data: Optional[Dict] = None

    # ---------------- IO ---------------- #
    def load(self) -> Dict:
        if self._data is not None:
            return self._data
        try:
            with open(self.path, encoding="utf-8") as f:
                self._data = json.load(f)
        except (OSError, json.JSONDecodeError):
            self._data = {}
        self._data.setdefault("quotes", {})
        self._data.setdefault("kline", {})
        return self._data

    def save(self) -> None:
        if self._data is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            with self._lock:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._data, f, ensure_ascii=False)
                tmp.replace(self.path)
        except OSError as e:
            log.warning("指数缓存写入失败: %s", e)

    # ---------------- 读写 ---------------- #
    def get_quotes(self, ttl: int) -> Optional[Tuple[Dict, float, str]]:
        """取报价缓存 → (数据, 时间戳, 原始来源); 超过 ttl 返回 None.

        ttl<0 = 不限有效期 (断网兜底用).
        """
        q = self.load().get("quotes") or {}
        ts, data, src = q.get("fetched_at"), q.get("data"), q.get("source", "cache")
        if not data or not ts:
            return None
        if ttl >= 0 and (time.time() - ts) > ttl:
            return None
        return data, ts, src

    def put_quotes(self, data: Dict, source: str) -> None:
        self.load()
        self._data["quotes"] = {"fetched_at": time.time(), "source": source,
                                "data": data}
        self.save()

    def get_kline(self, symbol: str, count: int,
                  ttl: int) -> Optional[Tuple[List[List], str]]:
        """取日线缓存 → (bars, 原始来源); 数据不足或超期返回 None."""
        entry = (self.load().get("kline") or {}).get(symbol)
        if not entry:
            return None
        bars = entry.get("bars") or []
        if ttl >= 0 and (time.time() - (entry.get("fetched_at") or 0)) > ttl:
            return None
        if len(bars) < count:
            return None
        return bars[-count:], entry.get("source", "cache")

    def put_kline(self, symbol: str, bars: List[List], source: str) -> None:
        self.load()
        kline = self._data.setdefault("kline", {})
        old = (kline.get(symbol) or {}).get("bars") or []
        # 合并新旧, 按日期去重排序 — 避免每次只拉 N 根就把更长的历史覆盖掉
        merged = {b[0]: b for b in old}
        merged.update({b[0]: b for b in bars})
        kline[symbol] = {
            "fetched_at": time.time(), "source": source,
            "bars": [merged[d] for d in sorted(merged)],
        }
        self.save()

    def clear(self) -> None:
        self._data = {"quotes": {}, "kline": {}}
        self.save()


_CACHE = IndexCache()


def invalidate_cache() -> None:
    """清空行情缓存 (调试 / 强制刷新用)."""
    _CACHE.clear()


# 数据提供方                                                                    #
class BaseQuoteProvider:
    name = "base"

    def fetch_quotes(self, symbols: List[str]) -> Dict[str, Dict]:
        raise NotImplementedError

    def fetch_kline(self, symbol: str, count: int) -> List[List]:
        raise NotImplementedError


def _http_get(url: str, timeout: float, headers: Optional[Dict] = None,
              encoding: str = "utf-8") -> str:
    """极简 GET → 文本 (延迟导入 requests, 缺失时回落 urllib)."""
    h = {"User-Agent": "Mozilla/5.0 (compatible; LCRecommendSystem/0.7)"}
    h.update(headers or {})
    try:
        import requests
        r = requests.get(url, timeout=timeout, headers=h)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        r.encoding = encoding
        return r.text
    except ImportError:
        import urllib.request
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310
            return resp.read().decode(encoding, errors="replace")


class TencentProvider(BaseQuoteProvider):
    """腾讯行情 — 免 key, 覆盖沪深指数 / 板块指数 / 债券指数.

    报价格式 (``~`` 分隔, GBK):
        1=名称 2=代码 3=当前点位 4=昨收 5=今开 …
        30=时间 31=涨跌 32=涨跌幅% 33=最高 34=最低 …
    日线格式: data[symbol].day = [[日期, 开, 收, 高, 低, 量], ...]
    """

    name = "tencent"
    QUOTE_URL = "http://qt.gtimg.cn/q={symbols}"
    KLINE_URL = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
                 "?param={symbol},day,,,{count},qfq")

    def fetch_quotes(self, symbols: List[str]) -> Dict[str, Dict]:
        if not symbols:
            return {}
        cfg = _cfg()
        text = _http_get(self.QUOTE_URL.format(symbols=",".join(symbols)),
                         timeout=cfg.timeout, encoding="gbk")
        out: Dict[str, Dict] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("v_") or "=" not in line:
                continue
            key, _, payload = line.partition("=")
            symbol = key[2:]
            parts = payload.strip().strip(";").strip('"').split("~")
            if len(parts) < 33:
                continue
            try:
                close = float(parts[3])
                prev = float(parts[4]) or close
                change = float(parts[31])
                change_pct = float(parts[32]) / 100.0
            except (ValueError, IndexError):
                continue
            stamp = parts[30] if len(parts) > 30 else ""
            out[symbol] = {
                "symbol": symbol,
                "name": parts[1],
                "close": round(close, 4),
                "prev_close": round(prev, 4),
                "change": round(change, 4),
                "change_pct": round(change_pct, 6),
                "high": float(parts[33]) if len(parts) > 33 and parts[33] else None,
                "low": float(parts[34]) if len(parts) > 34 and parts[34] else None,
                "quote_time": self._fmt_time(stamp),
                "source": self.name,
            }
        return out

    @staticmethod
    def _fmt_time(stamp: str) -> str:
        """20260916110800 → 2026-09-16 11:08:00"""
        if len(stamp) >= 14 and stamp.isdigit():
            return (f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} "
                    f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}")
        return stamp

    def fetch_kline(self, symbol: str, count: int) -> List[List]:
        cfg = _cfg()
        # 腾讯单次上限约 320 根; 需要更长历史时用 end 参数往前接续.
        # 关键保护: 每轮必须**真的新增**了更早的日期, 否则立即退出 ——
        # 否则上游若忽略 count/end 参数, 这里会变成死循环.
        bars: Dict[str, List] = {}
        remaining = max(2, min(count, 2000))
        end = ""
        for _ in range(12):                      # 最多 12 轮 (≈3800 根日线)
            if remaining <= 0:
                break
            chunk = min(320, remaining)
            url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
                   f"?param={symbol},day,,{end},{chunk},qfq")
            text = _http_get(url, timeout=cfg.timeout)
            payload = json.loads(text)
            node = (payload.get("data") or {}).get(symbol) or {}
            rows = node.get("day") or node.get("qfqday") or []
            if not rows:
                break
            fresh = {}
            for r in rows:
                try:
                    fresh[str(r[0])[:10]] = [str(r[0])[:10], float(r[2])]
                except (ValueError, IndexError):
                    continue
            if not fresh:
                break
            earliest = min(fresh)
            before = len(bars)
            bars.update(fresh)
            if len(bars) == before:              # 没有任何新日期 → 上游没在配合
                break
            if earliest >= end and end:          # 时间轴没往前推 → 停止
                break
            remaining = count - len(bars)
            end = earliest
            if len(fresh) < chunk:               # 已经到头了 (上市初期)
                break
        ordered = [bars[d] for d in sorted(bars)]
        return ordered[-count:] if count else ordered


class SinaProvider(BaseQuoteProvider):
    """新浪行情 — 备用通道. 报价需带 Referer.

    简版格式: ``var hq_str_s_sh000001="上证指数,当前点位,涨跌,涨跌幅%,成交量,成交额";``
    """

    name = "sina"
    QUOTE_URL = "http://hq.sinajs.cn/list={symbols}"
    KLINE_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/"
                 "CN_MarketDataService.getKLineData"
                 "?symbol={symbol}&scale=240&ma=no&datalen={count}")
    _REFERER = {"Referer": "https://finance.sina.com.cn"}

    def fetch_quotes(self, symbols: List[str]) -> Dict[str, Dict]:
        if not symbols:
            return {}
        cfg = _cfg()
        query = ",".join(f"s_{s}" for s in symbols)
        text = _http_get(self.QUOTE_URL.format(symbols=query),
                         timeout=cfg.timeout, headers=self._REFERER, encoding="gbk")
        out: Dict[str, Dict] = {}
        for line in text.splitlines():
            if "=" not in line:
                continue
            key, _, payload = line.partition("=")
            symbol = key.strip().replace("var hq_str_s_", "")
            parts = payload.strip().strip(";").strip('"').split(",")
            if len(parts) < 4:
                continue
            try:
                close = float(parts[1])
                change = float(parts[2])
                change_pct = float(parts[3]) / 100.0
            except ValueError:
                continue
            out[symbol] = {
                "symbol": symbol, "name": parts[0],
                "close": round(close, 4),
                "prev_close": round(close - change, 4),
                "change": round(change, 4),
                "change_pct": round(change_pct, 6),
                "high": None, "low": None,
                "quote_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": self.name,
            }
        return out

    def fetch_kline(self, symbol: str, count: int) -> List[List]:
        cfg = _cfg()
        text = _http_get(self.KLINE_URL.format(symbol=symbol, count=count),
                         timeout=cfg.timeout, headers=self._REFERER)
        try:
            rows = json.loads(text)
        except json.JSONDecodeError:
            return []
        bars: List[List] = []
        for r in rows or []:
            try:
                bars.append([str(r["day"])[:10], float(r["close"])])
            except (KeyError, ValueError, TypeError):
                continue
        bars.sort(key=lambda x: x[0])
        return bars[-count:]


class AkshareProvider(TencentProvider):
    """akshare 数据源 (可选 — 需 pip install akshare). 失败即抛, 由上层降级."""

    name = "akshare"
    _MAP = {
        "sh000001": "sh000001", "sz399001": "sz399001", "sh000300": "sh000300",
        "sz399006": "sz399006", "sh000016": "sh000016", "sz399986": "sz399986",
        "sh000012": "sh000012",
    }

    def fetch_quotes(self, symbols: List[str]) -> Dict[str, Dict]:
        import akshare as ak                        # noqa: PLC0415 — 可选依赖
        out: Dict[str, Dict] = {}
        for s in symbols:
            code = self._MAP.get(s, s)
            df = ak.stock_zh_index_daily(symbol=code)
            if df is None or df.empty:
                continue
            last, prev = df.iloc[-1], df.iloc[-2]
            close, prev_close = float(last["close"]), float(prev["close"])
            change = close - prev_close
            out[s] = {
                "symbol": s, "name": _BY_SYMBOL.get(s, {}).get("name", code),
                "close": round(close, 4), "prev_close": round(prev_close, 4),
                "change": round(change, 4),
                "change_pct": round(change / prev_close, 6) if prev_close else 0.0,
                "high": float(last.get("high") or close),
                "low": float(last.get("low") or close),
                "quote_time": str(last["date"]),
                "source": self.name,
            }
        return out

    def fetch_kline(self, symbol: str, count: int) -> List[List]:
        import akshare as ak                        # noqa: PLC0415
        df = ak.stock_zh_index_daily(symbol=self._MAP.get(symbol, symbol))
        if df is None or df.empty:
            return []
        return [[str(r["date"])[:10], float(r["close"])]
                for _, r in df.tail(count).iterrows()]


def _providers() -> List[BaseQuoteProvider]:
    """按配置给出提供方实例的尝试顺序."""
    cfg = _cfg()
    table = {
        "tencent": TencentProvider, "sina": SinaProvider,
        "akshare": AkshareProvider,
    }
    if cfg.offline or cfg.provider == "local":
        return []
    if cfg.provider in table:
        # 指定了就用它优先, 后面再挂一个别的作为兜底
        rest = [v for k, v in table.items() if k != cfg.provider]
        return [table[cfg.provider](), rest[0]()]
    return [TencentProvider(), SinaProvider()]


# 熔断 (连续失败后短时间内不再打上游, 避免每次请求都卡 timeout)                   #
class _Breaker:
    def __init__(self, threshold: int = 3, cooldown: float = 300.0):
        self.threshold, self.cooldown = threshold, cooldown
        self._fails = 0
        self._open_until = 0.0
        # RLock(可重入): status() 持锁时还会调 allow(), 普通.Lock 会同线程二次获取死锁
        self._lock = threading.RLock()

    def allow(self) -> bool:
        with self._lock:
            return time.time() >= self._open_until

    def ok(self) -> None:
        with self._lock:
            self._fails = 0
            self._open_until = 0.0

    def fail(self) -> None:
        with self._lock:
            self._fails += 1
            if self._fails >= self.threshold:
                self._open_until = time.time() + self.cooldown
                log.warning("行情接口连续失败 %d 次 — 熔断 %.0fs, 暂用缓存/快照",
                            self._fails, self.cooldown)

    def status(self) -> Dict:
        with self._lock:
            return {"fail_count": self._fails,
                    "open": not self.allow(),
                    "reopen_in": max(0, int(self._open_until - time.time()))}


_BREAKER = _Breaker()


# 取数 (带缓存)                                                                 #
def _fetch_quotes(symbols: List[str],
                  force: bool = False) -> Tuple[Dict[str, Dict], str, float]:
    """取实时报价 → (数据, 来源, 数据时间戳).

    ``来源`` 的语义:
        tencent / sina / akshare  —— 本次真的联网拿到的新行情
        同上的名字但走缓存(< TTL) —— 仍是真实行情, 只是 60s 内不重复请求
        cache                     —— 已过期, 联网失败, 拿上次成功的旧行情兜底
        local-snapshot            —— 连缓存都没有, 用内置演示快照
    """
    cfg = _cfg()
    if _pure_local():
        return {}, SNAPSHOT_SOURCE, 0.0          # 调用方会退回 _snapshot_quotes()

    if not force:
        fresh = _CACHE.get_quotes(cfg.quote_ttl)
        if fresh:
            data, ts, src = fresh
            return data, src, ts

    if not cfg.offline and _BREAKER.allow():
        for provider in _providers():
            try:
                data = provider.fetch_quotes(symbols)
                if data:
                    _BREAKER.ok()
                    _CACHE.put_quotes(data, provider.name)
                    return data, provider.name, time.time()
                log.warning("%s 未返回任何报价", provider.name)
            except Exception as e:                          # noqa: BLE001
                log.warning("行情源 %s 取数失败: %s: %s", provider.name,
                            type(e).__name__, e)
        _BREAKER.fail()

    stale = _CACHE.get_quotes(ttl=-1)
    if stale:
        log.info("行情降级: 使用本地缓存 (原始来源=%s)", stale[2])
        return stale[0], "cache", stale[1]
    return {}, SNAPSHOT_SOURCE, 0.0


def _fetch_kline(symbol: str, count: int,
                 force: bool = False) -> Tuple[List[List], str]:
    """取日线 → ([[日期, 收盘], ...], 来源). 来源语义同上."""
    cfg = _cfg()
    if _pure_local():
        return [], SNAPSHOT_SOURCE                # 调用方会退回合成曲线

    if not force:
        cached = _CACHE.get_kline(symbol, count, cfg.kline_ttl)
        if cached:
            return cached

    if not cfg.offline and _BREAKER.allow():
        for provider in _providers():
            try:
                bars = provider.fetch_kline(symbol, count)
                if bars:
                    _BREAKER.ok()
                    _CACHE.put_kline(symbol, bars, provider.name)
                    return bars, provider.name
            except Exception as e:                          # noqa: BLE001
                log.warning("日线源 %s 取数失败 (%s): %s: %s", provider.name,
                            symbol, type(e).__name__, e)

    cached = _CACHE.get_kline(symbol, count, ttl=-1)
    if cached:
        return cached[0], "cache"
    return [], SNAPSHOT_SOURCE


# 离线快照 (兜底)                                                               #
def _trading_days(end: date, count: int) -> List[date]:
    """从 end 往前取 count 个交易日 (只跳周末, 不含节假日 — 兜底够用)."""
    days: List[date] = []
    cur = end
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    return list(reversed(days))


def _snapshot_row(code: str) -> Optional[Dict]:
    return next((s for s in INDEX_SNAPSHOT if s["code"] == code), None)


def _synth_series(code: str, points: int) -> List[Dict]:
    """兜底走势 — 确定性生成, 保证最后一点 = 快照收盘价与涨跌幅自洽."""
    snap = _snapshot_row(code)
    if snap is None:
        return []
    points = max(2, points)
    rnd = random.Random(f"index::{code}")
    rets = [rnd.gauss(0.0, snap["vol"]) for _ in range(points - 1)]
    prices = [0.0] * points
    prices[-1] = snap["close"]
    prices[-2] = snap["close"] / (1.0 + snap["change_pct"])
    for i in range(points - 3, -1, -1):
        prices[i] = prices[i + 1] / (1.0 + rets[i + 1])
    days = _trading_days(datetime.strptime(SNAPSHOT_DATE, "%Y-%m-%d").date(), points)
    return [{"date": d.isoformat(), "close": round(p, 2)}
            for d, p in zip(days, prices)]


def _snapshot_quotes() -> Dict[str, Dict]:
    out: Dict[str, Dict] = {}
    for s in INDEX_SNAPSHOT:
        item = _BY_CODE.get(s["code"], {})
        # change_pct 是**小数** (如 0.0042), 不是百分数 —— 历史上这里判过 `!= -1`,
        # 那分支永远不成立. 真正要防的是 -100% 造成的除零.
        pct = s["change_pct"]
        prev = s["close"] / (1.0 + pct) if (1.0 + pct) != 0 else s["close"]
        out[item.get("symbol", s["code"])] = {
            "symbol": item.get("symbol", s["code"]), "name": s["name"],
            "close": s["close"], "prev_close": round(prev, 4),
            "change": round(s["close"] - prev, 4), "change_pct": s["change_pct"],
            "high": None, "low": None, "quote_time": SNAPSHOT_DATE,
            "source": SNAPSHOT_SOURCE,
        }
    return out


# 对外接口                                                                      #
SOURCE_LABEL = {
    "tencent": "腾讯行情(实时)",
    "sina": "新浪行情(实时)",
    "akshare": "akshare(实时)",
    "cache": "本地缓存(非实时)",
    SNAPSHOT_SOURCE: "内置演示快照",
}


def series_for(code: str, points: int = 60) -> List[Dict]:
    """按 code 取日线走势序列 [{date, close}] — 真实行情, 失败自动降级."""
    item = _BY_CODE.get(code)
    if item is None:
        return []
    bars, source = _fetch_kline(item["symbol"], max(2, points))
    if bars:
        return [{"date": str(b[0])[:10], "close": round(float(b[1]), 4)} for b in bars]
    return _synth_series(code, points)


def series_source(code: str) -> str:
    """走势序列的数据来源标签 (供前端标注)."""
    item = _BY_CODE.get(code)
    if item is None:
        return "unknown"
    _, source = _fetch_kline(item["symbol"], 60)
    return source


def get_indices(with_series: bool = True, points: int = 60) -> List[Dict]:
    """指数列表 — 供首页顶部指数展示条使用."""
    universe = visible_universe()
    symbols = [i["symbol"] for i in universe]
    quotes, source, fetched_at = _fetch_quotes(symbols)
    if not quotes:
        quotes = _snapshot_quotes()
        source = SNAPSHOT_SOURCE

    out: List[Dict] = []
    for item in universe:
        sym = item["symbol"]
        q = quotes.get(sym)
        if q is None:
            snap = _snapshot_row(item["code"])
            if snap is None:
                continue
            prev = snap["close"] / (1.0 + snap["change_pct"])
            q = {"close": snap["close"], "prev_close": prev,
                 "change": snap["close"] - prev, "change_pct": snap["change_pct"],
                 "quote_time": SNAPSHOT_DATE, "source": SNAPSHOT_SOURCE}
            row_source = SNAPSHOT_SOURCE
        else:
            row_source = q.get("source", source)

        row = {
            "code": item["code"],
            "symbol": sym,
            "name": item["name"],
            "market": item["market"],
            "category": item["category"],
            "close": q.get("close"),
            "prev_close": q.get("prev_close"),
            "change": q.get("change"),
            "change_pct": q.get("change_pct"),
            "high": q.get("high"),
            "low": q.get("low"),
            "date": (q.get("quote_time") or "")[:10] or SNAPSHOT_DATE,
            "quote_time": q.get("quote_time"),
            "source": row_source,
            "source_label": SOURCE_LABEL.get(row_source, row_source),
            "is_realtime": row_source not in ("cache", SNAPSHOT_SOURCE),
        }
        if with_series:
            row["series"] = series_for(item["code"], points=points)
        out.append(row)
    return out


def get_index(code: str, with_series: bool = True, points: int = 60) -> Optional[Dict]:
    for row in get_indices(with_series=with_series, points=points):
        if row["code"] == code:
            return row
    return None


def get_index_meta() -> Dict:
    """指数模块的状态信息 — 前端展示来源与新鲜度, 排查时看这个.

    ``snapshot_date`` 是**数据的实际行情日** (真实行情下 = 最新交易日),
    不是内置快照的固定日期 —— 否则前端会把今天的实时行情标成"演示数据".
    内置快照日期另用 ``offline_snapshot_date`` 保留.
    """
    cfg = _cfg()
    universe = visible_universe()
    quotes, source, fetched_at = _fetch_quotes([i["symbol"] for i in universe])
    is_realtime = source not in ("cache", SNAPSHOT_SOURCE)

    # 取各标的 quote_time 里最新的那天作为"数据日期"
    dates = []
    for item in universe:
        q = quotes.get(item["symbol"]) or {}
        d = (q.get("quote_time") or "")[:10]
        if d:
            dates.append(d)
    data_date = max(dates) if dates else SNAPSHOT_DATE

    return {
        "count": len(universe),
        "snapshot_date": data_date,          # 实际行情日 (前端展示用)
        "data_date": data_date,
        "offline_snapshot_date": SNAPSHOT_DATE,
        "source": source,
        "source_label": SOURCE_LABEL.get(source, source),
        "is_realtime": is_realtime,
        "fetched_at": (datetime.fromtimestamp(fetched_at).isoformat(timespec="seconds")
                       if fetched_at else None),
        "provider_config": cfg.provider,
        "offline": cfg.offline,
        "breaker": _BREAKER.status(),
        "cache_file": str(_CACHE.path),
        "note": ("实时行情 (腾讯/新浪)" if is_realtime
                 else ("非实时 —— 行情源暂不可用, 当前展示上次成功的缓存行情"
                       if source == "cache"
                       else "演示数据 —— 未联网/无缓存, 展示内置演示快照")),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


def cumulative_series(code: str, months: int) -> List[Dict]:
    """把指数点位转成"区间累计涨跌幅"序列 — 用于产品业绩的同类基准对比.

    返回 [{"date": ..., "cum_return": 0.0123}, ...]; 真实行情可用时就是真实
    的市场区间涨跌.
    """
    points = max(2, int(months * 21) + 1)
    raw = series_for(code, points=points)
    if not raw:
        return []
    base = raw[0]["close"] or 1.0
    return [{"date": r["date"], "cum_return": (r["close"] - base) / base} for r in raw]


def annualized_vol(code: str) -> float:
    """按最近 60 个交易日真实日收益算年化波动率; 无数据时用快照兜底."""
    raw = series_for(code, points=60)
    if len(raw) >= 20:
        rets = [
            (raw[i]["close"] - raw[i - 1]["close"]) / raw[i - 1]["close"]
            for i in range(1, len(raw)) if raw[i - 1]["close"]
        ]
        if len(rets) >= 10:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
            return max(0.0, math.sqrt(var) * math.sqrt(252))
    snap = _snapshot_row(code)
    return (snap or {}).get("vol", 0.10) * math.sqrt(252)


def refresh(force: bool = True) -> Dict:
    """强制刷新行情 (供 /api/indices?refresh=1 或管理接口调用)."""
    _BREAKER.ok()
    symbols = [i["symbol"] for i in visible_universe()]
    _, source, _ = _fetch_quotes(symbols, force=force)
    for item in visible_universe():
        _fetch_kline(item["symbol"], 120, force=force)
    return get_index_meta()


__all__ = [
    "INDEX_UNIVERSE", "INDEX_SNAPSHOT", "SNAPSHOT_DATE", "SNAPSHOT_SOURCE",
    "BENCHMARK_EQUITY", "BENCHMARK_BANK", "BENCHMARK_BOND", "SOURCE_LABEL",
    "get_indices", "get_index", "get_index_meta", "series_for", "series_source",
    "cumulative_series", "annualized_vol", "visible_universe",
    "invalidate_cache", "refresh",
]
