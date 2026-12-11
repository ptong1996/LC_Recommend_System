/* ===================================================================== *
 * LC Recommend System — 前端 SPA (v0.6 产品经理版)
 *   - 登录 / 会话 (v0.9.0): 登录后才能看到任何数据; 会话走 HttpOnly Cookie
 *   - 产品库检索 (关键词/类别/风险/开放方式) + 分页
 *   - 产品解释器 (面向产品经理):
 *       基本要素 / 业绩基准 / 关键业绩 / 多周期业绩归因 /
 *       资产配置 / 历史收益走势 / 同类对比 / 选品维度 / 适当性校验
 *   - 客户查询 + 推荐卡片 (含行为增强徽章 + 召回通道权重)
 *   - 知识图谱 (vis-network) — 关系过滤, 客户节点高亮
 *   - 执行轨迹 时间线 / 客户行为信号 / 组合配置
 *   - 市场指数条 (沪深 + 银行指数, 真实行情 腾讯/新浪 + 熔断降级)
 * ===================================================================== */

const $ = (id) => document.getElementById(id);
const qs = (sel) => document.querySelector(sel);
const qsa = (sel) => Array.from(document.querySelectorAll(sel));

// HTML 转义 —— 任何**数据**插进 innerHTML 之前都必须过这里。
// 为什么必须有 (2026-09-17): 本文件有 57 处 innerHTML, 而这些数据源全都不可信 ——
//   · 产品名/发行人/开放方式 ← 来自 Excel 或上游接口 (上传文件的人可控)
//   · 推荐理由 summary      ← 来自 LLM (提示注入可控)
//   · 错误文本              ← 来自任意异常/后端 detail
//   · 客户姓名/自述         ← 来自数据库
// 任何一条拼进 innerHTML 都是存储型/反射型 XSS。只转义**值**, 模板自带的标签结构别动。
// (escAttr 是历史名字, 现在只是 esc 的别名, 语义完全相同。)
// 轮询间隔用 —— 异步导入进度每秒查一次
function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}
const escAttr = esc;

//: 图谱小地图的世界边界与像素映射 —— 每次重画都重算, 节点坐标会随物理演算变化
let _kgMini = null;

const COLOR = {
  concept:     "#6366f1",
  conceptBg:   "#eef2ff",
  product:     "#0891b2",
  productBg:   "#ecfeff",
  lineNode:    "#ea580c",
  lineNodeBg:  "#fff7ed",
  seriesNode:  "#db2777",
  seriesNodeBg:"#fdf2f8",
  // 流动性三档配色: 绿(随时可取) → 蓝(短期锁定) → 橙(长期锁定)
  // 用色阶表达"资金被锁的程度"，越暖锁得越久，比固定三色更易读
  t0:        "#16a34a",
  t1:        "#0891b2",
  t2:        "#d97706",
  // 旧桶色保留 —— 历史推荐日志里可能还有 stable/balanced/growth
  stable:    "#16a34a",
  balanced:  "#0891b2",
  growth:    "#d97706",
  up:        "#dc2626",   // 中国习惯: 涨=红
  down:      "#16a34a",   // 跌=绿
  perf:      "#4f46e5",
  benchmark: "#94a3b8",
};

// 中文标签映射 (与后端 models/taxonomy.py 保持一致) ------------------ //
const LIFE_STAGE_LABEL = {
  early_career:   "事业起步期",
  family_growth:  "家庭成长期",
  pre_retirement: "退休准备期",
  retirement:     "退休期",
};
const GOAL_LABEL = {
  education_fund:      "教育储备",
  retirement_fund:     "养老规划",
  emergency_fund:      "应急资金",
  steady_income:       "稳健收益",
  capital_growth:      "资本增值",
  wealth_preservation: "本金保护",
  // 这三个是 KG 的 PRIMARY_CONCEPTS 里也有的概念, 行为画像的"热概念"
  // 会直接展示它们。缺了就会把 house_fund 这种 ID 印给客户看。
  house_fund:          "购房储备",
  marriage_fund:       "婚嫁储备",
  big_purchase:        "大额消费",
  // 真模型会自己编同义词 (实测见过 capital_appreciation)。
  // 不加这几个别名, 界面就会把英文变量名直接印给客户看。
  capital_appreciation: "资本增值",
  wealth_growth:        "资本增值",
  preservation:         "本金保护",
};

// 枚举值兜底翻译: 命中就返回中文, 没命中把下划线换空格并首字母大写,
// 至少让人看出这是个"词"而不是一串机器标识符.
function labelOf(map, v) {
  if (v === null || v === undefined || v === "") return "—";
  const key = String(v).trim().toLowerCase();
  if (map[key]) return map[key];
  // 宽松匹配: 去掉空格/连字符后比对, 兼容 capital-appreciation / Capital_Appreciation
  const norm = key.replace(/[\s-]+/g, "_");
  if (map[norm]) return map[norm];
  return norm.replace(/_/g, " ").replace(/^\w/, c => c.toUpperCase());
}

// 投票备注的翻译: 后端写的是 "自述:moderate" / "画像:PR2" / "tilt=-1.00, 投诉1条".
// 冒号后面那截常是枚举值, 逐个查表; 查不到就原样留着, 不改动其他部分。
// 不套用 humanizeReason —— 那会把 == 和数字精度也一起改掉, 这里只翻词。
function labelNote(text) {
  if (!text) return "";
  return String(text).replace(/([:：])\s*([A-Za-z_][A-Za-z0-9_-]*)\b/g, (m, sep, word) => {
    for (const tbl of [RISK_PREF_LABEL, RISK_LEVEL_LABEL, GOAL_LABEL,
                       BUCKET_LABEL, BEHAVIOR_LABEL, CHANNEL_LABEL,
                       HORIZON_LABEL, LIQUIDITY_LABEL]) {
      const hit = tbl[String(word).toLowerCase()];
      if (hit) return `${sep}${hit}`;
    }
    return m;
  });
}
// 产品分类 —— 2026-12-10 口径变更为「按开放方式归属」
// 现金管理类只有 cash_product 表里那 4 只，产品库里的产品不在此列
const PRODUCT_TYPE_LABEL = {
  cash_management:   "现金管理类",
  non_cash:          "非现金类",
  regular_open_type: "定期开放类",
  period_type:       "周期类",
  fixed_income:      "固定收益类",
  mixed:             "混合类",
  equity:            "权益类",
};
const RISK_PREF_LABEL = {
  conservative: "保守型",
  moderate:     "稳健型",
  aggressive:   "进取型",
};
const RISK_LEVEL_LABEL = {
  PR1: "PR1 谨慎型", PR2: "PR2 稳健型", PR3: "PR3 平衡型",
  PR4: "PR4 进取型", PR5: "PR5 激进型",
};
const HORIZON_LABEL = { short: "短期", mid: "中期", medium: "中期", long: "长期" };
const LIQUIDITY_LABEL = { low: "低", medium: "中", high: "高" };

// 组合策略名 —— 后端按"实际填了几档流动性"命名 (liquidity_3tier 等)
const STRATEGY_LABEL = {
  liquidity_3tier: "三档流动性组合",
  liquidity_2tier: "两档流动性组合",
  liquidity_1tier: "单档流动性组合",
  defensive_cash:  "无产品·防御性空仓",
};
// 资产桶: 2026-12 起改按**流动性**分档, 不再按风险等级。
// 旧口径(稳健/均衡/进取)在 89% 是固收的产品库里区分度太低,
// 且 PR2 客户的"进取仓"合规上永远填不满。
const BUCKET_LABEL = {
  t0: "随时可取",   // 每日开放 / 灵活申赎
  t1: "短期锁定",   // 最短持有 ≤ 90 天
  t2: "长期锁定",   // 最短持有 > 90 天 / 定开 / 周期型
};
// 客户行为事件类型 —— 与 models/behavior.py::BehaviorEventType 一一对应。
// 多一个少一个都会退化成显示英文原文, 改后端枚举时记得同步这张表。
const BEHAVIOR_LABEL = {
  view:          "浏览",
  search:        "搜索",
  compare:       "对比",
  hold:          "持有",
  purchase:      "购买",
  complaint:     "投诉",
  income_update: "更新收入",
};

// 召回通道 —— 每张推荐卡片上会标"这只产品是从哪几路找出来的",
// 取值见 agents/matching_agent.py 的 metadata["source"]。
const CHANNEL_LABEL = {
  vector:         "语义",
  knowledge_graph: "图谱",
  graph:          "图谱",
  rule:           "规则",
  personalized:   "个性化",
};

// 风险投票的三个来源 —— 见 agents/risk_agent.py 的 _Vote.source。
// 执行轨迹的 reasoning 里会原样出现 base/intent/behavior 这三个词。
const VOTE_SOURCE_LABEL = {
  base:     "画像",
  intent:   "自述",
  behavior: "行为",
};

// 多周期业绩的展示顺序与中文名 (键与产品库 returns/drawdowns/win_rates 对齐)
const PERIOD_COLS = [
  { key: "m1",    label: "近1月" },
  { key: "m3",    label: "近3月" },
  { key: "m6",    label: "近6月" },
  { key: "m12",   label: "近1年" },
  { key: "ytd",   label: "今年以来" },
  { key: "since", label: "成立以来" },
];

// 节点/边配色 ---------------------------------------------------------- //
// 节点配色: 浅色填充 + **同色系深色描边**.
// 描边必须用深色 (COLOR.*), 不能用更浅的中间色: 图例 (style.css .lg-*) 展示的是
// 这个深色, 若描边取浅色, 画布上的节点近乎无色 —— 图例与画布就成了两套观感,
// 用户会以为"对不上"(实测截图确认过)。
// highlight 再深一档, 用来区分"当前选中/钻取目标"。
function nodeStyle(type) {
  if (type === "product_line") return { color: COLOR.lineNode,   bg: COLOR.lineNodeBg,   border: COLOR.lineNode,   shape: "hexagon", size: 34 };
  if (type === "series")       return { color: COLOR.seriesNode, bg: COLOR.seriesNodeBg, border: COLOR.seriesNode, shape: "box",     size: 26 };
  if (type === "concept")      return { color: COLOR.concept,    bg: COLOR.conceptBg,    border: COLOR.concept,    shape: "ellipse", size: 16 };
  if (type === "product")      return { color: COLOR.product,    bg: COLOR.productBg,    border: COLOR.product,    shape: "box",     size: 20 };
  return { color: "#94a3b8", bg: "#f1f5f9", border: "#cbd5e1", shape: "dot", size: 14 };
}

//: 聚合边的粗细 —— 按命中的产品数对数映射, 免得 102 支的产品线把别的边压成一条线
function aggEdgeWidth(support) {
  return Math.min(6, 0.8 + Math.log2(support + 1) * 0.9);
}

// 全局状态 ----------------------------------------------------------- //
const PROD_PAGE_SIZE = 25;    // 产品库每页条数

//: 客户结果列表一次最多渲染多少条 —— 客户量可能上万, 全铺出来既没用又卡
const CUSTOMER_RESULT_LIMIT = 20;

const state = {
  currentUser: null,             // 当前选中的客户号
  currentCustomer: null,         // 当前客户完整档案
  customers: [],                 // 客户查询结果 (最多 CUSTOMER_RESULT_LIMIT 条)
  custTotal: 0,                  // 命中总数 (可能大于 state.customers.length)
  custTruncated: false,          // 命中数是否被 limit 截断
  custScope: "own",              // 可见范围: own=只看自己名下 / all=全部(管理员)
  custHint: "",                  // 后端的提示文案 (可直接展示, 见 list_users)
  custDegraded: false,           // 客户库是否正在降级取数 (旧缓存/空结果不可信)
  productIndex: {},              // pid → 名称/风险/开放方式 (见 loadProductIndex)
  //
  // 产品库检索
  prodFilters: { keyword: "", product_type: "", risk_level: "", open_type: "" },
  prodLimit: PROD_PAGE_SIZE,
  prodTotal: 0,
  //
  indices: [],                   // 市场指数
  syncConfig: null,              // /api/products/status → sync.config (接口未配时禁用同步按钮)
  // 知识图谱 — 分层投影 + 下钻路径 (产品线 › 系列 › 产品)
  kgLevel: "line",
  kgLine: null,
  kgSeries: null,
  kgCommon: false,               // 是否显示高频概念 (稳健收益 / 本金保护 这类)
  network: null,
  // 产品解释器
  explainProductId: null,
  perfMonths: 12,        // 产品收益走势窗口
  perfCache: {},         // `${pid}:${months}` → perf payload
  perfProductId: null,
  peersCache: {},        // pid → peers payload
  // 导入产品库 —— 选好的文件 + 上一次预检结果 (确认导入时要复用)
  importFile: null,
  importPreview: null,
  // 登录会话 (v0.9.0)
  manager: null,                 // 当前登录人 {manager_id, name, role}
  permissions: null,             // {role, can_manage_products, can_manage_rules, customer_scope}
  // 规则库 (v0.10.0)
  rules: [],                     // /api/rules 返回的规则列表
  ruleRuntime: null,             // {source, degraded, enabled, total, editing, invalid}
  ruleSkeletons: [],             // 骨架清单 → "新增规则"表单据此渲染参数
  canManageRules: false,         // 后端判定的编辑权 (与 require_rule_admin 同一口径)
  ruleEditId: null,              // 正在编辑的 rule_id (null = 新增)
};

// ==================================================================== //
// 登录 / 会话 (v0.9.0)
//   会话凭据放在 **HttpOnly Cookie** 里 (后端 Set-Cookie), 前端**不碰 token**:
//     · JS 读不到 → XSS 也偷不走;
//     · SameSite=Strict → 跨站请求带不上 → 免 CSRF;
//     · 同源 fetch 自动携带, 所以这里只需统一处理 401。
// ==================================================================== //
let _sessionExpiredShown = false;

/** 统一请求入口 — 唯一职责是"401 就回登录页". 其余行为与原 fetch 一致。
 *
 *  为什么不直接用 fetch: 25 个接口在会话过期后都会返回 401, 若各自处理就会出现
 *  "页面一半能看一半报错"的割裂状态; 集中到一处才能一致地把用户送回登录页。
 */
async function apiFetch(url, opts = {}) {
  const options = Object.assign({ credentials: "same-origin" }, opts);
  // 统一超时: 调用方未自带 signal 时默认 30s, 避免后端挂起时面板无限 pending.
  // recommend 自带 240s AbortController (通过 opts.signal 传入), 不受此默认值影响.
  let _ctrl = null, _timer = null;
  if (!options.signal) {
    _ctrl = new AbortController();
    options.signal = _ctrl.signal;
    _timer = setTimeout(() => _ctrl.abort(), opts._timeout || 30000);
  }
  let r;
  try {
    // 用 window.fetch 显式调用原生实现 —— 否则下面统一替换后这里会自己调自己
    r = await window.fetch(url, options);
  } catch (e) {
    if (e && e.name === "AbortError") {
      const te = new Error("请求超时，请稍后重试");
      te.status = 408;
      throw te;
    }
    throw e;
  } finally {
    if (_timer) clearTimeout(_timer);
  }
  if (r.status === 401) {
    if (!opts.silent401) onSessionLost();
    const err = new Error("登录已失效，请重新登录");
    err.status = 401;
    throw err;
  }
  if (r.status === 403) {
    // 后端的 403 文案已经写清了"需要什么权限"(产品库管理权 / 规则库管理员),
    // 这里优先用后端原文 —— 自己另说一套会让提示和实际被拦的原因对不上
    // (v0.10.0 加了第二类 403 之后这个问题才显形: 原先写死"需要产品库管理权限",
    //  规则编辑被拦时提示的是产品库, 使用者会去查错的权限)。
    let detail = "";
    try {
      const body = await r.clone().json();
      detail = (body && body.detail) || "";
    } catch (e) { /* 非 JSON 错误体 — 用兜底文案 */ }
    const err = new Error(detail || "权限不足：该操作需要产品库管理权限");
    err.status = 403;
    throw err;
  }
  return r;
}

function onSessionLost() {
  if (_sessionExpiredShown) return;
  _sessionExpiredShown = true;
  state.manager = null;
  state.permissions = null;
  showLogin("登录已过期，请重新登录");
}

/** 启动时恢复会话 — 靠 Cookie, 不需要前端存任何东西。 */
async function restoreSession() {
  try {
    const r = await apiFetch("/api/auth/me", { silent401: true });
    if (!r.ok) return false;
    const j = await r.json();
    state.manager = j.manager || null;
    state.permissions = j.permissions || null;
    return !!state.manager;
  } catch (e) {
    return false;
  }
}

function showLogin(message) {
  const ov = $("login-overlay");
  if (ov) ov.hidden = false;
  const err = $("login-err");
  if (err) {
    if (message) { err.textContent = message; err.hidden = false; }
    else { err.textContent = ""; err.hidden = true; }
  }
  const pwd = $("login-pwd");
  if (pwd) pwd.value = "";
  const idEl = $("login-id");
  if (idEl && !idEl.value) idEl.focus(); else if (pwd) pwd.focus();
}

function hideLogin() {
  const ov = $("login-overlay");
  if (ov) ov.hidden = true;
  _sessionExpiredShown = false;
}

function bindLoginHandlers() {
  const form = $("login-form");
  if (!form) return;
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    await doLogin();
  });
  $("btn-logout").addEventListener("click", doLogout);
}

async function doLogin() {
  const mid = ($("login-id").value || "").trim();
  const pwd = $("login-pwd").value || "";
  const err = $("login-err");
  const btn = $("login-submit");
  if (!mid || !pwd) {
    err.textContent = "请输入工号与口令";
    err.hidden = false;
    return;
  }
  btn.disabled = true;
  btn.textContent = "登录中…";
  err.hidden = true;
  try {
    // 登录本身**不能**走 apiFetch: 401 是"口令错"的正常业务分支, 不是会话失效
    const r = await window.fetch("/api/auth/login", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ manager_id: mid, password: pwd }),
    });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      throw new Error(body.detail || `登录失败 (HTTP ${r.status})`);
    }
    state.manager = body.manager || null;
    state.permissions = body.permissions || null;
    $("login-pwd").value = "";
    hideLogin();
    renderUserChip();
    toast(`欢迎，${(body.manager || {}).name || mid}`);
    await startApp();
  } catch (e) {
    err.textContent = e.message || String(e);
    err.hidden = false;
    $("login-pwd").value = "";
    $("login-pwd").focus();
  } finally {
    btn.disabled = false;
    btn.textContent = "登 录";
  }
}

async function doLogout() {
  try {
    await apiFetch("/api/auth/logout", { method: "POST", silent401: true });
  } catch (e) { /* 已失效的会话再登出一次不算错误 */ }
  // 清掉 60s 产品库状态轮询, 避免登出后持续打 401 触发 onSessionLost
  if (_catalogTimer) { clearInterval(_catalogTimer); _catalogTimer = null; }
  // 销毁 vis-network 实例, 释放渲染循环 (登录遮罩仅靠 z-index 遮挡)
  if (state.network) { try { state.network.destroy(); } catch (e) { /* 已销毁 */ } state.network = null; }
  state.manager = null;
  state.permissions = null;
  // 清掉页面上的客户数据 —— 别把上一位登录人的客户信息留在屏幕上
  resetCustomerViews();
  showLogin("");
  renderUserChip();
}

function resetCustomerViews() {
  state.currentUser = null;
  state.currentCustomer = null;
  state.customers = [];
  state.perfCache = {};
  state.peersCache = {};
  ["customer-card", "rec-card", "behavior-card", "portfolio-card"].forEach(id => {
    const el = $(id);
    if (el) el.hidden = true;
  });
  const box = $("customer-results");
  if (box) { box.innerHTML = ""; box.hidden = true; }
  const cr = $("customer-results");
  if (cr) cr.hidden = true;
  const ci = $("customer-id"), cn = $("customer-name"), cq = $("query-input");
  if (ci) ci.value = ""; if (cn) cn.value = ""; if (cq) cq.value = "";
  const cm = $("customer-meta");
  if (cm) cm.textContent = "";
  ["rec-list", "trace-view", "detail-view", "behavior-events"].forEach(id => {
    const el = $(id);
    if (el) el.innerHTML = "";
  });
  // 规则库面板同样要清: 登出后还留着"➕ 新增规则"按钮, 点下去只会吃 403,
  // 看起来像"功能坏了"; 而且规则阈值属于内部配置, 不该留在下一位登录人的屏幕上。
  resetRuleViews();
}

function resetRuleViews() {
  state.rules = [];
  state.ruleRuntime = null;
  state.ruleSkeletons = [];
  state.canManageRules = false;
  state.ruleEditId = null;
  const tb = $("rule-toolbar");
  if (tb) tb.hidden = true;
  const view = $("rules-view");
  if (view) view.innerHTML = '<div class="empty">规则加载中…</div>';
  closeRuleDialog();
}

// 顶栏产品库管理按钮的显隐 (导入产品库 / 接口同步 / 刷新数据 / 回滚备份).
// ⚠️ 登出时**必须**显式收起: 未登录状态下把这些留在顶栏, 用户点了只会吃 401,
// 看起来像"功能坏了"。这里抽成函数就是为了让登出分支也走同一条逻辑。
function setProductAdminButtons(visible) {
  ["btn-import-products", "btn-sync-products", "btn-refresh-products",
   "btn-rollback-products"].forEach(id => {
    const el = $(id);
    if (el) el.hidden = !visible;
  });
}

function renderUserChip() {
  const chip = $("user-chip");
  if (!chip) return;
  const m = state.manager;
  if (!m) { chip.hidden = true; setProductAdminButtons(false); return; }
  chip.hidden = false;
  $("uc-name").textContent = `${m.name || ""}${m.manager_id ? " · " + m.manager_id : ""}`;
  const p = state.permissions || {};
  const role = p.role || m.role || "";
  const canManage = !!p.can_manage_products;
  const canRules = !!p.can_manage_rules && role === "admin";
  const allCustomers = p.customer_scope === "all";
  // 徽章写账号类型; 两个权限位与角色不一致时(单独放开的账号)如实补一句,
  // 免得管理员改了权限、本人却看不出任何变化。
  let label = role === "admin" ? "管理员" : "理财经理";
  if (allCustomers && role !== "admin") label += " · 全部客户";
  if (canManage && role !== "admin") label += " · 产品库";
  $("uc-role").textContent = label;
  // 颜色跟**实际权限**走而不是角色: 角色只是建号模板, 建完可以单独调。
  $("uc-role").className = "uc-role" + (canManage ? " admin" : "");
  $("uc-role").title = `数据范围：${allCustomers ? "全部客户" : "仅本人名下客户"}`
    + ` ｜ 产品库管理：${canManage ? "有" : "无"}`
    // 管理员被单独冻结规则编辑权时, 徽章只写"管理员"会让人以为"我明明是管理员怎么改不了"
    + ` ｜ 规则库编辑：${canRules ? "有" : "无"}`;
  // 管理类按钮只对有产品库管理权的人显示 —— 注意这只是**体验**, 真正的拦截在后端。
  setProductAdminButtons(canManage);
}

document.addEventListener("DOMContentLoaded", bootstrap);

// ================================================================== //
// 启动
// ================================================================== //
async function bootstrap() {
  setupHandlers();
  bindLoginHandlers();
  initChat();                     // 气泡先挂上 —— 未登录时也不该白屏
  const ok = await restoreSession();
  if (!ok) { showLogin(""); return; }
  hideLogin();
  renderUserChip();
  await startApp();
}

/** 登录成功后才跑的数据加载 —— 与原 bootstrap 的后半段等价. */
async function startApp() {
  // 每个加载器都必须自己兜住异常. 原先这里是 Promise.all + 两个没包 try/catch 的
  // 加载器 (loadRuntimeMode / loadRules), 于是 /api/rules 一个 500 就让整个
  // Promise.all reject, 后面的 loadProducts / loadCustomers / loadKG 全不执行 ——
  // 表现就是"整页空白", 而用户完全看不出是哪个接口挂了.
  await Promise.allSettled([loadFacets(), loadProductIndex(),
                            loadRuntimeMode(), loadRules(), loadMarketIndices()]);
  // 面板之间不互相牵连: 谁挂只挂自己那一块
  for (const step of [loadProducts, loadCustomers, loadKG]) {
    try { await step(); } catch (e) { console.error(`${step.name} failed`, e); }
  }
  startCatalogWatch();            // 后端产品库变了 → 前端展示自动对齐
}

// 产品库版本哨兵 — 每 60 秒问一次后端产品库指纹, 变了就刷新展示
let _catalogTimer = null;
function startCatalogWatch(intervalMs = 60000) {
  if (_catalogTimer) return;
  _catalogTimer = setInterval(() => {
    if (document.hidden) return;      // 页面在后台时不打扰
    loadProductStatus();
  }, intervalMs);
}

// 全量轻量索引 — 客户持仓 / 推荐卡片需要 id → 名称的映射, 与列表分页解耦
async function loadProductIndex() {
  try {
    const r = await apiFetch("/api/products?limit=1000");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const j = await r.json();
    state.productIndex = {};
    (j.products || []).forEach(p => {
      state.productIndex[p.product_id] = {
        name: p.name,
        risk_level: p.risk_level,
        product_type_label: p.product_type_label,
        open_type: p.open_type,
        min_hold_label: p.min_hold_label,
      };
    });
  } catch (e) {
    console.error("loadProductIndex failed", e);
  }
}

function setupHandlers() {
  // 主 tab 切换
  qsa(".tab").forEach(t => t.addEventListener("click", () => switchTab(t.dataset.tab)));

  // 知识图谱 — 高频概念开关 (稳健收益 / 本金保护 这类覆盖全库的概念默认不画)
  $("kg-common").addEventListener("change", (e) => {
    state.kgCommon = e.target.checked;
    loadKG({ reset: false });
  });

  // 客户查询 — 客户号 / 姓名 / 风险等级 组合 (客户号+姓名同时填 = 取交集)
  const cidInput = $("customer-id");
  const cnameInput = $("customer-name");
  const enterSearch = (e) => {
    if (e.key === "Enter") { e.preventDefault(); loadCustomers(); }
    if (e.key === "Escape") hideCustomerResults();
  };
  [cidInput, cnameInput].forEach(el => {
    el.addEventListener("keydown", enterSearch);
    // 刻意**不**在聚焦时列出客户 —— 客户量到几千几万条时, 一聚焦就铺满整屏,
    // 既没用又会拖慢页面。结果列表只在真正发起检索后出现 (见 renderCustomerResults)。
  });
  $("customer-risk").addEventListener("change", () => loadCustomers());
  $("btn-customer-search").addEventListener("click", () => loadCustomers());
  $("btn-customer-reset").addEventListener("click", () => {
    cidInput.value = ""; cnameInput.value = ""; $("customer-risk").value = "";
    loadCustomers();
  });
  document.addEventListener("click", (e) => {
    const box = $("customer-results");
    if (box.hidden) return;
    // 搜索框 / 查询按钮 / 结果列表内部的点击不算"点到外面"
    if (box.contains(e.target)) return;
    if (e.target.closest && e.target.closest(".customer-search")) return;
    hideCustomerResults();
  });

  $("preset").addEventListener("change", () => {
    if ($("preset").value) $("query-input").value = $("preset").value;
  });
  $("btn-recommend").addEventListener("click", onRecommend);
  $("btn-refresh-products").addEventListener("click", onRefreshProducts);
  $("btn-sync-products").addEventListener("click", onSyncProducts);
  $("btn-rollback-products").addEventListener("click", onRollbackProducts);
  $("btn-refresh-quotes").addEventListener("click", onRefreshQuotes);
  // 导入产品库 (上传 Excel)
  $("btn-import-products").addEventListener("click", openImportDialog);
  $("file-import-products").addEventListener("change", onImportFileChange);
  $("btn-imp-close").addEventListener("click", closeImportDialog);
  // 点遮罩空白处 / 按 Esc 关闭 —— 大弹层不给关闭出口会让人以为页面卡死了
  $("imp-overlay").addEventListener("click", (e) => {
    if (e.target === $("imp-overlay")) closeImportDialog();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("imp-overlay").hidden) closeImportDialog();
  });

  // 规则库 (v0.10.0)
  // 卡片上的操作按钮是渲染出来的, 逐个绑事件会在每次重渲染后失效 ——
  // 统一委托到容器上, 一次绑定长期有效。
  $("rules-view").addEventListener("click", onRuleClick);
  $("btn-rule-new").addEventListener("click", () => openRuleDialog(null));
  $("btn-rule-reset-all").addEventListener("click", onResetAllRules);
  $("btn-rule-close").addEventListener("click", closeRuleDialog);
  $("rule-overlay").addEventListener("click", (e) => {
    if (e.target === $("rule-overlay")) closeRuleDialog();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("rule-overlay").hidden) closeRuleDialog();
  });
  // 收益走势窗口切换
  qsa(".perf-range-btn").forEach(b => b.addEventListener("click", () => {
    qsa(".perf-range-btn").forEach(x => x.classList.toggle("active", x === b));
    state.perfMonths = parseInt(b.dataset.months, 10);
    if (state.perfProductId) loadPerformance(state.perfProductId, true);
  }));

  // 产品库检索
  const pSearch = $("prod-search");
  pSearch.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); state.prodFilters.keyword = pSearch.value.trim(); loadProducts(true); }
  });
  $("btn-prod-search").addEventListener("click", () => {
    state.prodFilters.keyword = pSearch.value.trim();
    loadProducts(true);
  });
  $("btn-prod-reset").addEventListener("click", () => {
    pSearch.value = "";
    $("prod-filter-type").value = "";
    $("prod-filter-risk").value = "";
    $("prod-filter-open").value = "";
    state.prodFilters = { keyword: "", product_type: "", risk_level: "", open_type: "" };
    loadProducts(true);
  });
  const onFilter = (id, field) => $(id).addEventListener("change", () => {
    state.prodFilters[field] = $(id).value;
    loadProducts(true);
  });
  onFilter("prod-filter-type", "product_type");
  onFilter("prod-filter-risk", "risk_level");
  onFilter("prod-filter-open", "open_type");
  $("btn-products-more").addEventListener("click", () => {
    state.prodLimit += PROD_PAGE_SIZE;
    loadProducts();
  });
}

// =====================================================================
// 市场指数条 (沪深 + 银行指数, 真实行情 腾讯/新浪 + 熔断降级)
// =====================================================================
async function loadMarketIndices() {
  try {
    const r = await apiFetch("/api/indices?points=30");
    const j = await r.json();
    state.indices = j.indices || [];
    renderMarketBar(state.indices, j.meta || {});
    loadProductStatus();     // 顺带刷新"本地产品库 N 个"
  } catch (e) {
    console.error("loadMarketIndices failed", e);
    $("mb-indices").innerHTML = '<span class="mb-note">指数不可用</span>';
  }
}

async function loadProductStatus() {
  try {
    const r = await apiFetch("/api/products/status");
    const j = await r.json();
    const ds = j.data_source || {};
    const total = ds.local_products ?? j.runtime?.product_total ?? null;
    const active = ds.active_products ?? j.runtime?.product_count ?? total;
    const n = active ?? "—";
    // 库内数 ≠ 在售数时把"已下架"也说清楚, 免得产品经理以为数据丢了
    const off = (total != null && active != null && total > active)
      ? `（库内 ${total} · 已下架 ${total - active}）` : "";
    $("mb-local").innerHTML = `本地产品库 <b>${n}</b> 个在售${off}`;
    // 产品库版本变化 → 展示层跟着刷新 (后端每日同步/外部脚本改库后无需手动点刷新)
    watchCatalogVersion(j.catalog?.catalog_version || ds.catalog_version);
    renderSyncBadge(j.sync || {});
    const meta = j.market || {};
    $("mb-note").textContent = indexMetaNote(meta);
  } catch (e) {
    console.error("loadProductStatus failed", e);
  }
}

// 同步状态徽标 — 上次同步时间 / 上游是否下架过产品
// last_sync 可能是内存里的当次结果, 也可能是服务重启后从审计日志回读的最后一条
function renderSyncBadge(sync) {
  const el = $("mb-sync");
  if (!el) return;
  const last = sync.last_sync;
  const cfg = sync.config || {};
  state.syncConfig = cfg;
  applySyncButtonState(cfg);
  if (!last) {
    el.textContent = cfg.enabled ? "同步: 待首次运行" : "同步: 未启用";
    el.classList.toggle("warn", false);
    el.title = cfg.enabled
      ? "服务内定时同步已开启，尚未执行过"
      : "服务内定时同步未开启 — 可由计划任务调用 scripts/sync_products.py";
    return;
  }
  const at = (last.finished_at || last.started_at || "").replace("T", " ").slice(5, 16);
  const off = (last.deactivated || []).length + (last.removed || []).length;
  const errs = (last.errors || []).length;
  // 手工导入也会写进 last_sync —— 徽标上要能看出这条是"传的表"还是"接口拉的"
  const kind = last.source_kind === "excel" ? "导入" : "同步";
  el.textContent = `上次${kind} ${at} · 新增 ${(last.added || []).length}`
                 + (off ? ` · 下架 ${off}` : "")
                 + (errs ? ` · 异常 ${errs}` : "");
  el.classList.toggle("warn", off > 0 || errs > 0);
  el.title = last.summary || "";
}

// 产品系统接口没配就把按钮禁掉, 并说明原因 —— 让用户点了才看到 503 是折磨人
function applySyncButtonState(cfg) {
  const btn = $("btn-sync-products");
  if (!btn) return;
  const ok = syncConfigured(cfg);
  btn.disabled = !ok;
  btn.title = ok
    ? "从产品系统接口拉取最新产品数据（接口每日返回全量在售清单）"
    : "产品系统接口未配置 —— 需在 .env 里填 LC_PS_BASE_URL / LC_PS_PROVIDER 等参数。"
      + "已有 Excel 请改用「📥 导入产品库」";
}

// 指数来源说明 — 如实标注是实时行情 / 缓存 / 内置演示快照
function indexMetaNote(meta) {
  if (!meta || !meta.source) return "";
  const date = meta.snapshot_date || meta.data_date || "";
  if (meta.is_realtime) {
    return `${meta.source_label || meta.source} · ${date}`;
  }
  if (meta.source === "cache") {
    return `缓存行情 · ${date}`;
  }
  return `演示快照 · ${date}`;
}

// ================================================================== //
// 产品库版本哨兵: 后端产品库一变 (每日同步/外部脚本/手工改), 前端自动对齐
// ================================================================== //
let _catalogVersion = null;
async function watchCatalogVersion(version) {
  if (!version) return;
  if (_catalogVersion === null) { _catalogVersion = version; return; }
  if (version === _catalogVersion) return;
  const prev = _catalogVersion;
  _catalogVersion = version;
  console.info(`产品库已更新: ${prev} → ${version}, 正在刷新展示`);
  await refreshProductViews();
  toast("产品库已更新，展示已同步");
}

// 重新拉取所有"与产品库相关"的展示数据
async function refreshProductViews() {
  state.prodLimit = PROD_PAGE_SIZE;
  await Promise.all([loadProductIndex(), loadFacets(),
                     loadKG(), loadCustomers()]);
  await loadProducts(true);
  if (state.explainProductId) {
    await onProductExplain(state.explainProductId);
  }
}

function renderMarketBar(indices, meta) {
  if (!indices.length) {
    $("mb-indices").innerHTML = '<span class="mb-note">暂无指数</span>';
    return;
  }
  $("mb-indices").innerHTML = indices.map(idx => {
    const pct = idx.change_pct || 0;
    const cls = pct > 0 ? "up" : (pct < 0 ? "down" : "flat");
    const sign = pct > 0 ? "+" : "";
    const spark = sparklinePath(idx.series || []);
    return `
      <span class="idx-chip ${cls}" title="${esc(idx.name)} ${esc(idx.code)} · 快照 ${esc(idx.date)}">
        <span class="idx-name">${esc(idx.name)}</span>
        <span class="idx-close">${idx.close.toFixed(2)}</span>
        <span class="idx-pct">${sign}${(pct * 100).toFixed(2)}%</span>
        <svg class="idx-spark" viewBox="0 0 60 20" preserveAspectRatio="none">
          <path d="${spark}" fill="none" stroke="currentColor" stroke-width="1.4"/>
        </svg>
      </span>`;
  }).join("");
  if (meta && meta.source) {
    $("mb-note").textContent = indexMetaNote(meta);
  }
}

function sparklinePath(series) {
  if (!series || series.length < 2) return "";
  const vals = series.map(p => p.close);
  const min = Math.min(...vals), max = Math.max(...vals);
  const span = (max - min) || 1;
  return vals.map((v, i) => {
    const x = (i / (vals.length - 1)) * 60;
    const y = 19 - ((v - min) / span) * 18;
    return `${i === 0 ? "M" : "L"}${x.toFixed(1)} ${y.toFixed(1)}`;
  }).join("");
}

// 「🔄 刷新数据」= 后端重读产品库 + 重建 KG + 重灌向量库, 而重灌向量库要真的
// 调用嵌入接口 (147 只 = 15 批, 真花钱)。所以这个按钮**必须防连点** ——
// 双击/手抖多点几下 = 同一份产品库被重建好几轮。用 disabled + 文案反馈,
// 与 onSyncProducts 保持同一套写法。
async function onRefreshProducts() {
  const btn = $("btn-refresh-products");
  if (btn && btn.disabled) return;          // 已在刷新中 —— 直接忽略这次点击
  const bar = $("market-bar");
  const label = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 刷新中…"; }
  bar.classList.add("loading");
  try {
    const r = await apiFetch("/api/products/reload", { method: "POST" });
    const j = await r.json();
    if (!r.ok) throw new Error(j.detail || r.statusText);
    // /api/products/reload 返回的是刷新链报告, 不是产品数组
    const rd = j.reload || {};
    toast(`本地产品库已重载: ${rd.active_count ?? "—"} 个在售产品`);
    await Promise.all([loadFacets(), loadKG()]);
    state.prodLimit = PROD_PAGE_SIZE;
    await loadProducts(true);
    if (rd.catalog_version) _catalogVersion = rd.catalog_version;
    bar.classList.add("refresh-done");
    setTimeout(() => bar.classList.remove("refresh-done"), 2000);
  } catch (e) {
    toast("刷新失败: " + e.message);
  } finally {
    bar.classList.remove("loading");
    if (btn) { btn.disabled = false; btn.textContent = label; }
  }
}

// 从**产品系统接口**拉数 → 更新产品库 → 重建 KG / 向量库 (每日同步的手动入口)
// 注: 数据来源是上游接口. 手工拿到 Excel 时走「📥 导入产品库」(见 openImportDialog),
// 两者共用后端同一套落库内核, 只是"数据从哪来"不同.
async function onSyncProducts() {
  const btn = $("btn-sync-products");
  if (btn && btn.disabled) return;          // 防连点: 上一次同步还在跑
  if (!syncConfigured(state.syncConfig)) {
    toast("产品系统接口未配置 —— 请在 .env 里填 LC_PS_BASE_URL 等参数；"
        + "已有 Excel 的话请用「📥 导入产品库」");
    return;
  }
  const ok = confirm("从产品系统拉取最新产品数据并更新产品库？\n"
    + "会先备份当前产品库，然后重建知识图谱与向量索引。\n\n"
    + "注意：接口每日返回的是全量在售清单，因此「接口里没有」= 停售下架。");
  if (!ok) return;
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "⏳ 同步中…";
  try {
    const r = await apiFetch("/api/products/sync", { method: "POST" });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || r.statusText);
    if (j.report === null) {          // 产品系统接口未配置
      toast(j.detail || "产品系统接口未配置");
      return;
    }
    const rep = j.report || {};
    toast(rep.summary || `同步完成: 变更 ${rep.changed_total || 0} 条`);
    if (j.reload) _catalogVersion = j.reload.catalog_version;
    await refreshProductViews();
    await loadProductStatus();
  } catch (e) {
    toast("同步失败: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

// ================================================================== //
// ⏪ 回滚产品库 —— 从历史备份整库替换
//
// 破坏性最高的一次操作: 整库被替换, 在售清单可能一夜回到几天前。所以流程是
// "先列备份 → 用户挑一份 → 二次确认(带备份时间与体积) → 才执行"。
// 后端回滚前会把**当前**库另存为 .pre-rollback.json —— 那不等于可以随手按,
// 因为它只保留一份, 连按两次就有去无回。
// ================================================================== //
async function onRollbackProducts() {
  const btn = $("btn-rollback-products");
  if (btn && btn.disabled) return;          // 防连点: 回滚中
  const label = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "⏳ 读取备份…"; }
  try {
    const r = await apiFetch("/api/products/sync/status");
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || r.statusText);
    const backups = Array.isArray(j.backups) ? j.backups : [];
    if (!backups.length) {
      toast("没有可用的历史备份 —— 备份在每次同步/导入前生成，"
          + "当前还没有产生过。");
      return;
    }
    const picked = pickBackup(backups);
    if (!picked) return;                    // 用户取消
    const ok = confirm(
      `确认把产品库回滚到这一份备份？\n\n`
      + `备份文件: ${picked.file}\n`
      + `备份时间: ${picked.mtime}\n`
      + `文件大小: ${picked.size_kb} KB\n\n`
      + `回滚后：当前产品库会被整库替换，知识图谱与向量索引随之重建。\n`
      + `当前库会先另存为 .pre-rollback.json，但只保留一份 —— 连按两次就找不回来了。`);
    if (!ok) return;

    if (btn) btn.textContent = "⏳ 回滚中…";
    const rr = await apiFetch(
      `/api/products/sync/rollback?backup=${encodeURIComponent(picked.file)}`,
      { method: "POST" });
    const jj = await rr.json().catch(() => ({}));
    if (!rr.ok) throw new Error(jj.detail || rr.statusText);
    const rd = jj.reload || {};
    toast(`已回滚到 ${picked.file}（当前在售 ${rd.active_count ?? "—"} 个）`);
    if (rd.catalog_version) _catalogVersion = rd.catalog_version;
    await refreshProductViews();
    await loadProductStatus();
  } catch (e) {
    toast("回滚失败: " + e.message);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = label; }
  }
}

// 让用户从备份列表里挑一份 —— 用序号输入，避免把长文件名敲进 prompt
function pickBackup(backups) {
  const lines = backups.slice(0, 20).map((b, i) =>
    `${i + 1}. ${b.mtime}  (${b.size_kb} KB)`);
  const tip = `可用的历史备份（最近 ${Math.min(backups.length, 20)} 份）:\n\n`
    + lines.join("\n")
    + "\n\n请输入要回滚的序号（取消则不做任何改动）:";
  const raw = window.prompt(tip, "");
  if (raw === null) return null;
  const idx = parseInt(String(raw).trim(), 10);
  if (!Number.isInteger(idx) || idx < 1 || idx > Math.min(backups.length, 20)) {
    toast("序号无效，已取消");
    return null;
  }
  return backups[idx - 1];
}

// ================================================================== //
// 📥 导入产品库 —— 上传 Excel → 预检 → 确认 → 落库
//
// 流程刻意分两步走: 先 dry_run 把"会新增/更新/下架多少只"摆出来让用户过一眼,
// 确认后才真写库。手工表常常只是全量的一部分, 若上来就落库, 用户根本没机会
// 发现"这张表会把另外 100 多只判成停售"。
// ================================================================== //

//: 上传体积上限 —— 与后端 MAX_UPLOAD_BYTES 一致, 前端先拦一道省得白传
const IMPORT_MAX_BYTES = 20 * 1024 * 1024;

// 产品系统接口是否可用 —— 配置摘要里 base_url/file_path 为"(未配置)"即不可用
function syncConfigured(cfg) {
  if (!cfg || !cfg.provider) return true;      // 拿不到配置就不拦, 让后端给明确答复
  if (cfg.provider === "mock") return true;
  if (cfg.provider === "file") {
    return !!cfg.file_path && cfg.file_path !== "(未配置)";
  }
  return !!cfg.base_url && cfg.base_url !== "(未配置)";
}

function humanSize(n) {
  if (!Number.isFinite(n) || n <= 0) return "0 B";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(2) + " MB";
}

function openImportDialog() {
  state.importFile = null;
  state.importPreview = null;
  $("imp-overlay").hidden = false;
  renderImportPick();
}

function closeImportDialog() {
  $("imp-overlay").hidden = true;
  $("file-import-products").value = "";        // 清掉, 否则再选同一个文件不触发 change
}

function impBody(html) { $("imp-body").innerHTML = html; }
function impFoot(html) { $("imp-foot").innerHTML = html; }

// 第 1 步: 选文件
function renderImportPick() {
  impBody(`
    <div class="imp-hint">
      上传《开放式产品业绩表现统计》这类业务表，系统会<b>按表头文字自动识别列</b>
      （列序调整、中间插列都不影响），再与现有产品库做差量比对。
    </div>
    <ul class="imp-tips">
      <li>支持 <code>.xlsx</code> / <code>.xlsm</code>（旧版 <code>.xls</code> 请先另存为 xlsx），最大 ${IMPORT_MAX_BYTES / 1024 / 1024} MB</li>
      <li>表头在第 1~3 行、数据从第 5 行起；工作表默认自动挑选</li>
      <li>先<b>预检</b>（只算变更，不写库），确认无误后再落库</li>
    </ul>
    <div class="imp-pickrow">
      <button class="btn-mini btn-warn imp-pick-btn" id="btn-imp-pick" type="button">选择 Excel 文件…</button>
      <span class="imp-filename" id="imp-filename"></span>
    </div>`);
  impFoot(`<button class="btn-mini" id="btn-imp-cancel" type="button">取消</button>`);
  $("btn-imp-pick").addEventListener("click", () => $("file-import-products").click());
  $("btn-imp-cancel").addEventListener("click", closeImportDialog);
}

// 选完文件 → 立刻跑预检
async function onImportFileChange(e) {
  const f = e.target.files && e.target.files[0];
  if (!f) return;
  if (!/\.(xlsx|xlsm)$/i.test(f.name)) {
    toast("只支持 .xlsx / .xlsm —— 旧版 .xls 请先用 Excel 另存为 xlsx");
    $("file-import-products").value = "";
    return;
  }
  if (f.size > IMPORT_MAX_BYTES) {
    toast(`文件 ${humanSize(f.size)} 超过 ${IMPORT_MAX_BYTES / 1024 / 1024}MB 上限`);
    $("file-import-products").value = "";
    return;
  }
  state.importFile = f;
  const nameEl = $("imp-filename");
  if (nameEl) nameEl.textContent = `${f.name}（${humanSize(f.size)}）`;
  await runImportPreview();
}

// 第 2 步: 预检
async function runImportPreview() {
  impBody(`<div class="imp-loading">⏳ 正在解析并比对变更…</div>`);
  impFoot("");
  let j;
  try {
    j = await postImport(state.importFile, { dryRun: true, missingPolicy: "keep" });
  } catch (err) {
    state.importPreview = null;
    impBody(`
      <div class="imp-err"><b>预检失败</b><div>${escAttr(err.message)}</div></div>`);
    impFoot(`<button class="btn-mini" id="btn-imp-back" type="button">重新选择文件</button>`);
    $("btn-imp-back").addEventListener("click", renderImportPick);
    return;
  }
  state.importPreview = j;
  renderImportPreview(j);
}

function renderImportPreview(j) {
  const rep = j.report || {};
  const h = (j.parse && j.parse.header) || {};
  const warn = rep.warnings || [];
  const errs = rep.errors || [];

  // 识别情况 —— 用户最该先确认的是"有没有认错列", 不是"新增了几个"
  const colNote = h.mode === "header"
    ? `识别 <b>${h.recognized}</b> 列`
      + (h.unknown && h.unknown.length ? ` · <span class="imp-warn">未识别 ${h.unknown.length} 列</span>` : "")
      + (h.missing_required && h.missing_required.length
          ? ` · <span class="imp-bad">缺必填 ${escAttr(h.missing_required.join("、"))}</span>` : "")
    : `<span class="imp-warn">表头未识别，已按固定列位兜底读取</span>`;

  const changed = rep.changed_total || 0;
  const kept = (rep.kept_untouched || []).length;

  impBody(`
    <div class="imp-file">
      <b>${escAttr(j.file || "")}</b>
      <span class="imp-dim">工作表「${escAttr((j.parse && j.parse.sheet) || "—")}」· 读到 ${rep.accepted ?? 0} 行有效数据</span>
    </div>
    <div class="imp-line">${colNote}</div>

    <div class="imp-stats">
      ${impStat("新增", (rep.added || []).length, "good")}
      ${impStat("更新", (rep.updated || []).length, "warn")}
      ${impStat("下架", (rep.deactivated || []).length, "bad")}
      ${impStat("未出现·保持", kept, "dim")}
      ${impStat("拒收", rep.rejected || 0, rep.rejected ? "bad" : "dim")}
    </div>

    ${impList("新增产品", rep.added)}
    ${impList("内容有变更的产品", rep.updated)}
    ${warn.length ? `<details class="imp-details"><summary>告警 ${warn.length} 条</summary>
        <div class="imp-warnlist">${warn.slice(0, 40).map(w => `· ${escAttr(w)}`).join("<br>")}</div></details>` : ""}
    ${errs.length ? `<details class="imp-details"><summary>错误 ${errs.length} 条</summary>
        <div class="imp-warnlist">${errs.slice(0, 40).map(w => `· ${escAttr(w)}`).join("<br>")}</div></details>` : ""}

    <div class="imp-note">
      <b>不会误下架</b>：这张表里没有、但库里已有的 ${kept} 只产品，
      默认<b>原样保留</b>（手工表常常只是全量的一部分）。
    </div>

    <label class="imp-check">
      <input type="checkbox" id="imp-delist" />
      <span>改为「表中未出现的产品一律下架」——仅当这张表<b>就是全量在售清单</b>时才勾选</span>
    </label>

    ${changed === 0
      ? `<div class="imp-note imp-note-ok">与现有产品库相比<b>没有实质变更</b>，无需落库。</div>`
      : `<div class="imp-note">确认后将<b>先备份</b>现有产品库，再落库并重建知识图谱 / 向量索引。</div>`}
  `);

  impFoot(`
    <button class="btn-mini" id="btn-imp-back" type="button">重新选择</button>
    <button class="btn-mini btn-warn" id="btn-imp-go" type="button"
            ${changed === 0 ? "disabled" : ""}>确认导入</button>`);
  $("btn-imp-back").addEventListener("click", renderImportPick);
  $("btn-imp-go").addEventListener("click", onConfirmImport);
}

function impStat(label, n, tone) {
  return `<div class="imp-stat imp-t-${tone}">
            <div class="imp-stat-n">${n}</div>
            <div class="imp-stat-l">${label}</div>
          </div>`;
}

function impList(title, ids) {
  if (!ids || !ids.length) return "";
  const head = ids.slice(0, 12).map(id => escAttr(id)).join("、");
  const more = ids.length > 12 ? ` <span class="imp-dim">…等 ${ids.length} 只</span>` : "";
  return `<div class="imp-cat"><span class="imp-cat-t">${title} ${ids.length}</span>
            <span class="imp-cat-v">${head}${more}</span></div>`;
}

// 超时后核实"落库到底成没成".
// 判据是 catalog_version 变了 —— 那个指纹由产品库内容算出, 内容一变就变,
// 比"看产品数有没有变"可靠 (只改字段不改条数时条数不会动)。
// 返回 null 表示无法确认 (查不到/指纹没变), 调用方据此仍按失败处理。
// 接口结构: { status, catalog: { catalog_version, active_count, product_count, ... } }
async function probeImportResult(catalogBefore) {
  try {
    const r = await apiFetch("/api/products/status", { _timeout: 15000 });
    if (!r.ok) return null;
    const cat = (await r.json()).catalog || {};
    const now = cat.catalog_version;
    if (!now) return null;
    // 指纹和落库前一样 → 后端根本没动库, 说明确实失败
    if (catalogBefore && now === catalogBefore) return null;
    _catalogVersion = now;
    const active = cat.active_count;
    const total  = cat.product_count;
    return {
      summary: active != null
        ? `产品库现有 ${active} 只在售${total != null && total !== active ? `（共 ${total} 只）` : ""}`
        : "产品库已更新",
    };
  } catch (_) {
    return null;   // 探测本身失败, 不改变原有判定
  }
}

// 第 3 步: 真落库
async function onConfirmImport() {
  const policy = $("imp-delist") && $("imp-delist").checked ? "deactivate" : "keep";
  if (policy === "deactivate") {
    const kept = ((state.importPreview || {}).report || {}).kept_untouched || [];
    if (!confirm(`确定把表中未出现的 ${kept.length} 只产品下架？\n`
        + `如果这张表只是全量的一部分，请点「取消」并改为不勾选。`)) return;
  }
  const go = $("btn-imp-go");
  go.disabled = true;
  go.textContent = "⏳ 落库中…";
  impBody(progressHtml(0, null, "正在提交…"));
  impFoot("");

  let j;
  // 记下落库前的指纹。失败分支要靠它判断"库到底改没改" —— 必须用这个快照,
  // 不能现取 _catalogVersion (轮询期间它可能已被别的刷新改掉)
  const catalogBefore = _catalogVersion;
  try {
    // 异步接口: 上传+解析在请求内完成, 落库转到后台线程, 立即返回 task_id。
    // 这样"等多久"不再由某个超时常量决定 —— 数据量再大也只是轮询次数变多。
    j = await postImportAsync(state.importFile, policy);
  } catch (err) {
    impBody(`<div class="imp-err"><b>导入失败</b><div>${escAttr(err.message)}</div></div>`);
    impFoot(`<button class="btn-mini" id="btn-imp-back" type="button">返回</button>`);
    $("btn-imp-back").addEventListener("click", () => renderImportPreview(state.importPreview || {}));
    return;
  }

  // 轮询直到 done / failed
  const taskId = j.task_id;
  let last = null;
  let netErr = 0;
  for (;;) {
    await sleep(1000);
    let d;
    try {
      const r = await apiFetch(`/api/products/import/progress/${taskId}`, { _timeout: 15000 });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      d = await r.json();
      netErr = 0;
    } catch (e) {
      // 单次轮询失败不该直接判死 —— 任务在服务端照跑, 重试几次再说
      netErr += 1;
      if (netErr >= 5) {
        impBody(`<div class="imp-err"><b>无法获取导入进度</b>
          <div>已连续 5 次查询失败：${escAttr(e.message)}</div>
          <div class="imp-dim" style="margin-top:6px">导入任务可能仍在后台执行。
            请稍后刷新产品库查看结果，<b>不要立即重复导入</b>。</div></div>`);
        impFoot(`<button class="btn-mini" id="btn-imp-back" type="button">返回</button>
                 <button class="btn-mini" id="btn-imp-recheck" type="button">刷新产品库</button>`);
        $("btn-imp-back").addEventListener("click", () => renderImportPreview(state.importPreview || {}));
        $("btn-imp-recheck").addEventListener("click", async () => {
          await refreshProductViews(); await loadProductStatus(); closeImportDialog();
        });
        return;
      }
      continue;
    }

    // 进度或文案有变化才重绘, 避免每秒无意义地重建 DOM (会让进度条动画抖动)
    const sig = `${d.state}|${d.percent}|${d.message}|${d.done_units}`;
    if (sig !== last) {
      last = sig;
      impBody(progressHtml(d.percent, d, d.message));
    }

    if (d.state === "done") {
      renderImportSuccess(d.result || {});
      return;
    }
    if (d.state === "failed") {
      const msg = d.error || "未知原因";
      // 失败也先核一次库: 任务可能已经写完库、只是刷新阶段抛错
      const confirmed = await probeImportResult(catalogBefore);
      if (confirmed) {
        impBody(`
          <div class="imp-done">✅ 数据已落库（后续步骤报错）</div>
          <div class="imp-line">${escAttr(confirmed.summary || "")}</div>
          <div class="imp-err" style="margin-top:10px"><b>但收尾阶段出错</b>
            <div>${escAttr(msg)}</div>
            <div class="imp-dim" style="margin-top:6px">产品已写入，但知识图谱/向量索引可能没刷新完。
              请点「刷新数据」重跑一次刷新链，<b>不要重新导入文件</b>。</div></div>`);
        impFoot(`<button class="btn-mini btn-warn" id="btn-imp-reload2" type="button">刷新数据</button>
                 <button class="btn-mini" id="btn-imp-close4" type="button">关闭</button>`);
        $("btn-imp-close4").addEventListener("click", closeImportDialog);
        $("btn-imp-reload2").addEventListener("click", async () => {
          closeImportDialog();
          const rb = $("btn-refresh-products");
          if (rb) rb.click();
        });
        await refreshProductViews();
        await loadProductStatus();
        return;
      }
      impBody(`<div class="imp-err"><b>导入失败</b><div>${escAttr(msg)}</div></div>`);
      impFoot(`<button class="btn-mini" id="btn-imp-back" type="button">返回</button>`);
      $("btn-imp-back").addEventListener("click", () => renderImportPreview(state.importPreview || {}));
      return;
    }
  }
}

// 进度视图 —— indeterminate=true 时不确定百分比, 走不定长动画
function progressHtml(percent, job, message) {
  const known = typeof percent === "number" && percent > 0;
  const pct = known ? Math.max(0, Math.min(100, percent)) : 0;
  const units = job && job.total_units > 0
    ? `<div class="imp-pg-msg">${job.done_units || 0} / ${job.total_units}</div>` : "";
  return `
    <div class="imp-progress">
      <div class="imp-pg-head">
        <span id="imp-pg-label">${escAttr(message || "正在处理…")}</span>
        <span class="imp-pg-pct">${known ? pct.toFixed(0) + "%" : "—"}</span>
      </div>
      <div class="imp-pg-bar">
        <b class="imp-pg-fill ${known ? "" : "indet"}" style="width:${pct}%"></b>
      </div>
      ${units}
      <div class="imp-pg-note">导入在后台执行，可以离开这个页面 —— 完成后回来刷新即可。
        重复点击不会加速，请耐心等待。</div>
    </div>`;
}

// 结果视图 —— 与同步接口时代的展示保持一致
function renderImportSuccess(j) {
  const rep = j.report || {};
  const rd = j.reload || {};
  impBody(`
    <div class="imp-done">✅ 导入完成</div>
    <div class="imp-line">${escAttr(rep.summary || "")}</div>
    <div class="imp-stats">
      ${impStat("新增", (rep.added || []).length, "good")}
      ${impStat("更新", (rep.updated || []).length, "warn")}
      ${impStat("下架", (rep.deactivated || []).length, "bad")}
      ${impStat("未出现·保持", (rep.kept_untouched || []).length, "dim")}
    </div>
    ${rd.active_count != null
      ? `<div class="imp-line">产品库现有 <b>${rd.active_count}</b> 只在售
           ${rd.catalog_version ? `<span class="imp-dim">· catalog ${escAttr(String(rd.catalog_version).slice(0, 12))}</span>` : ""}</div>`
      : ""}
    ${rep.backup_path ? `<div class="imp-line imp-dim">已备份原库：${escAttr(rep.backup_path)}</div>` : ""}
    ${(rep.errors || []).length
      ? `<details class="imp-details" open><summary>错误 ${rep.errors.length} 条</summary>
           <div class="imp-warnlist">${rep.errors.slice(0, 40).map(w => `· ${escAttr(w)}`).join("<br>")}</div></details>`
      : ""}
  `);
  impFoot(`<button class="btn-mini btn-warn" id="btn-imp-close2" type="button">完成</button>`);
  $("btn-imp-close2").addEventListener("click", closeImportDialog);
  if (rd.catalog_version) _catalogVersion = rd.catalog_version;
  refreshProductViews();
  loadProductStatus();
}

// 提交异步导入 —— 只负责上传与拿到 task_id, 不等落库
async function postImportAsync(file, missingPolicy) {
  const fd = new FormData();
  fd.append("file", file, file.name);
  const q = new URLSearchParams({ missing_policy: missingPolicy });
  const r = await apiFetch(`/api/products/import/async?${q}`, {
    method: "POST", body: fd,
    // 上传+解析本身只需几秒; 180s 够覆盖大文件的上传耗时, 落库已不在这个请求里
    _timeout: 180000,
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
  return j;
}

// 上传一次 (dry_run 预检 / 真落库共用) —— multipart 交给浏览器自己设 boundary
//
// 超时按阶段分开设: 预检只解析表格, 几秒就回, 30s 默认值足够;
// 真落库除了写库还要重建知识图谱与向量索引 (777 只产品全量重新嵌入),
// 实测 40s 上下, 后续若产品更多还会更久 —— 所以给 180s。
// 沿用 30s 会导致"后端其实已经成功、前端却报超时", 用户以为没导入,
// 再点一次就重复落库, 这是最糟的失败模式。
const IMPORT_DRY_RUN_TIMEOUT_MS   = 30000;
const IMPORT_COMMIT_TIMEOUT_MS    = 180000;

async function postImport(file, { dryRun, missingPolicy }) {
  const fd = new FormData();
  fd.append("file", file, file.name);
  const q = new URLSearchParams({
    dry_run: dryRun ? "true" : "false",
    missing_policy: missingPolicy,
  });
  const r = await apiFetch(`/api/products/import?${q}`, {
    method: "POST",
    body: fd,
    _timeout: dryRun ? IMPORT_DRY_RUN_TIMEOUT_MS : IMPORT_COMMIT_TIMEOUT_MS,
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
  return j;
}

// 强制拉一次最新指数行情 (绕过后端缓存)
async function onRefreshQuotes() {
  const btn = $("btn-refresh-quotes");
  btn.disabled = true;
  btn.textContent = "…";
  try {
    const r = await apiFetch("/api/indices?points=30&refresh=1");
    const j = await r.json();
    state.indices = j.indices || [];
    renderMarketBar(state.indices, j.meta || {});
  } catch (e) {
    toast("行情刷新失败: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新行情";
  }
}

// =====================================================================
// 客户查询 (理财经理用) — 客户号 / 姓名 / 风险等级 组合检索
//   客户号全局唯一, 姓名可能重名 → 两者同时填写时后端取交集
// =====================================================================
function currentCustomerQuery() {
  return {
    user_id: ($("customer-id").value || "").trim(),
    name: ($("customer-name").value || "").trim(),
    risk_level: ($("customer-risk").value || "").trim(),
  };
}

function describeCustomerQuery(q) {
  const parts = [];
  if (q.user_id) parts.push(`客户号 ${q.user_id}`);
  if (q.name) parts.push(`姓名 ${q.name}`);
  if (q.risk_level) parts.push(`风险 ${q.risk_level}`);
  return parts.length ? `筛选 ${parts.join(" + ")}` : "";
}

async function loadCustomers() {
  state._custSeq = (state._custSeq || 0) + 1;
  const seq = state._custSeq;
  const q = currentCustomerQuery();
  const hasQuery = !!(q.user_id || q.name || q.risk_level);
  const params = new URLSearchParams({ limit: String(CUSTOMER_RESULT_LIMIT) });
  if (q.user_id) params.set("user_id", q.user_id);
  if (q.name) params.set("name", q.name);
  if (q.risk_level) params.set("risk_level", q.risk_level);
  try {
    const r = await apiFetch(`/api/users?${params.toString()}`);
    const j = await r.json();
    if (seq !== state._custSeq) return;          // 过期响应: 丢弃, 别覆盖新查询
    state.customers = j.users || [];
    // 后端会把"命中总数"和"返回条数"分开给 —— 按风险等级/姓名一筛可能上千条,
    // 界面上要如实说明被截断了, 而不是让人以为"就这 20 位"。
    state.custTotal = j.total ?? state.customers.length;
    state.custTruncated = !!j.truncated;
    // v0.9.0: 后端按登录人做行级过滤, scope=own 表示"只有自己名下客户"。
    // 顶栏要如实写出来 —— 否则经理会以为"系统里就只有这几位客户"。
    state.custScope = j.scope || "own";
    // 生产审查 P1-2: 后端带两样东西 —— hint(可直接展示的提示) 与 degraded
    // (客户库取数是否异常)。取数异常时返回的可能是旧缓存或空列表, 界面照常显示
    // "未找到匹配客户"就是在陈述一个系统并不知道的事实 —— 经理会据此告诉客户
    // "您没有持仓", 属实质错误陈述。所以降级必须显式可见。
    state.custHint = j.hint || "";
    state.custDegraded = !!(j.degraded && j.degraded.degraded);
    renderCustomerResults(state.customers, hasQuery, {
      total: state.custTotal,
      truncated: state.custTruncated,
      hint: state.custHint,
      degraded: state.custDegraded,
    });
    const scopeNote = state.custScope === "own" ? "（本人名下）" : "（全部客户）";
    // 取数降级时在顶栏也标出来 —— 只标列表底部的话, 经理滚到上面就看不见了
    const warn = state.custDegraded ? "⚠️ 取数异常 · " : "";
    $("customer-meta").textContent = hasQuery
      ? `${warn}${describeCustomerQuery(q)} · 命中 ${state.custTotal} 位`
      : `${warn}共 ${state.custTotal} 位客户${scopeNote}`;
    $("customer-meta").classList.toggle("is-degraded", state.custDegraded);

    if (hasQuery && state.customers.length) {
      // 有筛选条件 → 直接定位到第一位匹配客户, 同时保留列表可选
      const stillHere = state.customers.some(u => u.user_id === state.currentUser);
      if (!stillHere) selectCustomer(state.customers[0].user_id, true);
      else renderCustomerCard(state.currentCustomer);
    } else if (!state.currentUser && state.customers.length) {
      selectCustomer(state.customers[0].user_id, true);
    } else {
      // 当前客户不在结果里时, 保留当前选择但刷新其档案
      const cur = state.customers.find(u => u.user_id === state.currentUser);
      if (cur) renderCustomerCard(cur);
    }
    if (hasQuery && !state.customers.length) {
      // 取数异常时"未找到"是不诚实的: 后端已经把准确说法放进 hint, 优先用它。
      const dg = state.custDegraded;
      $("customer-results").innerHTML =
        `<div class="cr-empty${dg ? " cr-degraded" : ""}">`
        + esc(state.custHint || "未找到匹配客户 — 请核对客户号 / 姓名是否有误")
        + `${!dg && state.custScope === "own" ? "，或该客户不在您的名下" : ""}</div>`;
      showCustomerResults();
    }
  } catch (e) {
    console.error("loadCustomers failed", e);
    if (e.status !== 401) toast("客户查询失败: " + e.message);
  }
}

function renderCustomerResults(customers, forceShow = false, meta = null) {
  const box = $("customer-results");
  if (!customers.length) { box.innerHTML = ""; return; }
  // 客户姓名/客户号来自 MySQL 上游数据, 必须转义 —— 上游一旦被污染就是存储型
  // XSS (data-uid 还能做属性注入)。同文件其它地方本来就都用 escAttr, 这里曾漏掉。
  box.innerHTML = customers.map(u => {
    const active = u.user_id === state.currentUser ? "active" : "";
    const holds = (u.holding_products || []).length;
    return `
      <div class="cr-row ${active}" data-uid="${escAttr(u.user_id)}">
        <span class="cr-name">${escAttr(u.name || u.user_id)}</span>
        <span class="cr-id">${escAttr(u.user_id)}</span>
        <span class="cr-risk rec-risk" data-rl="${escAttr(u.risk_level || "")}">${escAttr(u.risk_level || "")}</span>
        <span class="cr-extra">${escAttr(LIFE_STAGE_LABEL[u.life_stage] || u.life_stage || "")} · 持仓 ${holds}</span>
      </div>`;
  }).join("");
  qsa("#customer-results .cr-row").forEach(row =>
    row.addEventListener("click", () => selectCustomer(row.dataset.uid)));

  // 命中数超过返回上限时补一行说明。用 appendChild 而不是 innerHTML += ,
  // 后者会重建整个列表、把上面绑好的点击事件全冲掉。
  if (meta && meta.truncated) {
    const more = document.createElement("div");
    more.className = "cr-more";
    more.textContent = `共命中 ${meta.total} 位，仅显示前 ${customers.length} 位`
                     + ` —— 请补充客户号或姓名缩小范围`;
    box.appendChild(more);
  }

  // 后端提示 (P1-2): 取数降级时**必须**显示, 因为屏幕上的名单可能来自旧缓存;
  // 其余情况只在不是"截断"时显示 —— 截断已有上面那行, 否则文案会重复两遍。
  if (meta && meta.hint && (meta.degraded || !meta.truncated)) {
    const note = document.createElement("div");
    note.className = "cr-more" + (meta.degraded ? " cr-degraded" : "");
    note.textContent = meta.hint;
    box.appendChild(note);
  }

  if (forceShow) showCustomerResults();
  else hideCustomerResults();
}

function showCustomerResults() { $("customer-results").hidden = false; }
function hideCustomerResults() { $("customer-results").hidden = true; }

// 切换客户的**请求序号** —— 快速连点 A→B 时若 A 的响应后到, 会把
// state.currentCustomer 覆盖回 A, 出现"卡片显示 A、列表高亮 B、而发起推荐用 B"
// 的错位。每次进入 selectCustomer 自增, 回来时比对, 过期响应直接丢弃。
let customerReqSeq = 0;

// 切换客户时必须清掉的"派生视图" —— 推荐 / 组合 / 轨迹 / 详情都是**上一个客户**
// 的产物。原先只有登出 (resetCustomerViews) 才清, 而切客户走的是 selectCustomer,
// 于是: 经理给客户 A 点了「开始推荐」→ 再选中客户 B → 客户卡换成 B, 但推荐卡片、
// 组合配置、执行轨迹、推荐详情**仍然是 A 的** → 很可能照着 A 的口径讲给 B 听。
// 这是稳定可复现的展示错人, 不是理论风险。
function clearDerivedViews() {
  // 包含 behavior-card: 切换客户时上一客户的行为信号不留残, 直到新数据加载完
  ["rec-card", "portfolio-card", "behavior-card"].forEach(id => {
    const el = $(id);
    if (el) el.hidden = true;
  });
  ["rec-list", "trace-view", "detail-view", "behavior-events"].forEach(id => {
    const el = $(id);
    if (el) el.innerHTML = "";
  });
}

async function selectCustomer(uid, keepResults = false) {
  const seq = ++customerReqSeq;
  const cached = state.customers.find(u => u.user_id === uid);
  state.currentUser = uid;
  state.currentCustomer = cached || null;
  if (!keepResults) hideCustomerResults();
  qsa("#customer-results .cr-row").forEach(x =>
    x.classList.toggle("active", x.dataset.uid === uid));

  // 先把上一个客户的推荐/组合/轨迹清掉, 再用缓存渲染客户卡 (不留空白期)
  clearDerivedViews();
  renderCustomerCard(state.currentCustomer);
  syncChatContextUI();             // 对话面板的"结合当前客户"要跟着换名字

  // 拉取完整档案 (列表接口字段可能被裁剪) + 行为
  try {
    const r = await apiFetch(`/api/users/${uid}`);
    if (seq !== customerReqSeq) return;          // 过期响应: 丢弃, 别覆盖新客户
    if (r.ok) {
      state.currentCustomer = await r.json();
      renderCustomerCard(state.currentCustomer);
      syncChatContextUI();
    } else {
      // 不再静默吞掉 —— 403/404/500 时必须说出来, 否则屏幕上留着缓存里的旧档案,
      // 经理会以为"这就是最新资料"。
      renderCustomerCardError(uid, r.status);
    }
  } catch (e) {
    if (seq === customerReqSeq) renderCustomerCardError(uid, 0, e);
  }
  if (seq === customerReqSeq) await loadBehavior(uid);
}

// 档案取数失败时的可见降级 (不是"没有数据", 是"没取到")
function renderCustomerCardError(uid, status, err) {
  const card = $("customer-card");
  if (!card) return;
  card.hidden = false;
  const why = (status === 403 || status === 404)
    ? "该客户不在你的可见范围内，或已不存在"
    : (status ? `接口返回 ${status}` : `请求失败：${(err && err.message) || "网络异常"}`);
  $("cc-name").textContent = "档案加载失败";
  $("cc-id").textContent = uid || "";
  const rk = $("cc-risk");
  if (rk) { rk.textContent = ""; rk.dataset.rl = ""; }
  $("cc-grid").innerHTML = `
    <div class="cc-cell" style="grid-column:1/-1;">
      <span class="label">原因</span><span class="value">${esc(why)}</span></div>
    <div class="cc-cell" style="grid-column:1/-1;">
      <span class="label">提示</span>
      <span class="value">下方若显示内容，可能是本地缓存的旧资料，请不要据此对客户做判断</span></div>
  `;
  $("cc-goals").innerHTML = '<span class="cc-tag muted">—</span>';
  $("cc-holds").innerHTML = '<span class="cc-tag muted">—</span>';
}

function renderCustomerCard(profile) {
  if (!profile) { $("customer-card").hidden = true; return; }
  $("customer-card").hidden = false;
  const p = profile;
  $("cc-name").textContent = p.name || p.user_id;
  $("cc-id").textContent = p.user_id;
  const rk = $("cc-risk");
  rk.textContent = p.risk_level || "";
  rk.dataset.rl = p.risk_level || "";

  const money = (v) => (v == null ? "—" : `${(v / 10000).toFixed(1)} 万`);
  $("cc-grid").innerHTML = `
    <div class="cc-cell"><span class="label">年龄</span><span class="value">${esc(p.age ?? "—")}</span></div>
    <div class="cc-cell"><span class="label">人生阶段</span><span class="value">${esc(LIFE_STAGE_LABEL[p.life_stage] || p.life_stage || "—")}</span></div>
    <div class="cc-cell"><span class="label">月收入</span><span class="value">${esc(money(p.monthly_income))}</span></div>
    <div class="cc-cell"><span class="label">总资产</span><span class="value">${esc(money(p.total_assets))}</span></div>
    <div class="cc-cell"><span class="label">风险评估</span><span class="value">${esc((p.last_risk_assessment || "").slice(0, 10) || "—")}</span></div>
    <div class="cc-cell"><span class="label">持仓数</span><span class="value">${esc((p.holding_products || []).length)}</span></div>
  `;

  $("cc-goals").innerHTML = (p.investment_goals || []).length
    ? p.investment_goals.map(g => `<span class="cc-tag">${esc(GOAL_LABEL[g] || g)}</span>`).join("")
    : '<span class="cc-tag muted">未登记</span>';

  const holds = p.holding_products || [];
  $("cc-holds").innerHTML = holds.length
    ? holds.map(pid => {
        const prod = state.productIndex[pid];
        const nm = prod ? prod.name : pid;
        const rl = prod ? prod.risk_level : "";
        return `<span class="cc-tag hold" data-pid="${esc(pid)}" title="点击查看产品档案">${esc(nm)}${rl ? ` · ${esc(rl)}` : ""}</span>`;
      }).join("")
    : '<span class="cc-tag muted">暂无持仓</span>';
  qsa("#cc-holds .cc-tag.hold").forEach(tag =>
    tag.addEventListener("click", () => onProductExplain(tag.dataset.pid)));
}

// ================================================================== //
// 产品库检索 (右栏顶部) — 关键词 / 类别 / 风险 / 开放方式 + 分页
// ================================================================== //
async function loadFacets() {
  try {
    const r = await apiFetch("/api/products/facets");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const j = await r.json();
    fillSelect("prod-filter-type", j.product_type, (k) =>
      (j.product_type_labels || {})[k] || PRODUCT_TYPE_LABEL[k] || k);
    fillSelect("prod-filter-risk", j.risk_level, (k) => RISK_LEVEL_LABEL[k] || k);
    fillSelect("prod-filter-open", j.open_type, (k) => k);
    const meta = j.meta || {};
    if (meta.data_date) {
      $("products-meta").title = `数据日期 ${meta.data_date} · 来源 ${meta.source_file || "本地库"}`;
    }
  } catch (e) {
    console.error("loadFacets failed", e);
  }
}

function fillSelect(id, dist, labelFn) {
  const sel = $(id);
  const cur = sel.value;
  const opts = Object.keys(dist || {});
  sel.innerHTML = `<option value="">${esc(sel.dataset.all || sel.options[0].textContent)}</option>` +
    opts.map(k => {
      const n = dist[k];
      const cnt = (typeof n === "object" && n) ? (n.count ?? "") : n;
      return `<option value="${esc(k)}">${esc(labelFn(k))}${cnt !== "" ? ` (${esc(cnt)})` : ""}</option>`;
    }).join("");
  sel.value = cur;
}

async function loadProducts(reset = false) {
  state._prodSeq = (state._prodSeq || 0) + 1;
  const seq = state._prodSeq;
  try {
    if (reset) state.prodLimit = PROD_PAGE_SIZE;
    const f = state.prodFilters;
    const qs2 = new URLSearchParams();
    Object.entries(f).forEach(([k, v]) => { if (v) qs2.set(k, v); });
    qs2.set("limit", state.prodLimit);
    qs2.set("offset", 0);
    qs2.set("sort", "risk");

    const r = await apiFetch(`/api/products?${qs2.toString()}`);
    const j = await r.json();
    if (seq !== state._prodSeq) return;          // 过期响应: 丢弃
    const products = j.products || [];
    state.prodTotal = j.total ?? products.length;

    $("products-meta").textContent =
      `命中 ${state.prodTotal} 只 · 显示 ${products.length} 只 · 点击查看档案`;

    renderProductRows(products);

    const total = state.prodTotal;
    $("products-more").hidden = products.length >= total;
    if (!products.length) {
      $("products-list").innerHTML =
        '<div class="empty">没有匹配的产品 — 换个关键词或放宽筛选条件</div>';
    }
  } catch (e) {
    console.error("loadProducts failed", e);
    $("products-meta").textContent = "加载失败";
  }
}

function renderProductRows(products) {
  const list = $("products-list");
  // 用 innerHTML 一次性渲染 — 147 只产品时避免逐个 createElement 的性能开销
  list.innerHTML = products.map(p => {
    const ret = p.annualized_return_1y;
    const retHtml = (ret != null)
      ? `<span class="prod-return ${ret >= 0 ? "up" : "down"}">${periodLabel(p.display_period)}年化 ${(ret * 100).toFixed(2)}%</span>`
      : '<span class="prod-return muted">无收益记录</span>';
    const dd = p.max_drawdown_1y;
    const ddHtml = (dd != null)
      ? `<span class="prod-dd">回撤 ${(dd * 100).toFixed(2)}%</span>` : "";
    return `
      <div class="prod-row" data-pid="${esc(p.product_id)}">
        <div class="prod-name">${esc(p.name || p.product_id)}</div>
        <span class="prod-risk" data-rl="${esc(p.risk_level || "")}">${esc(p.risk_level || "")}</span>
        <div class="prod-meta">
          <span class="prod-id">${esc(p.product_id)}</span>
          <span class="prod-type">${esc(p.product_type_label || PRODUCT_TYPE_LABEL[p.product_type] || "—")}</span>
          <span class="prod-open">${esc(p.open_type || "—")}${p.min_hold_label && p.min_hold_label !== "1天" ? " · " + esc(p.min_hold_label) : ""}</span>
          ${retHtml}
          ${ddHtml}
        </div>
      </div>`;
  }).join("");

  qsa("#products-list .prod-row").forEach(row =>
    row.addEventListener("click", () => {
      qsa(".prod-row").forEach(x => x.classList.remove("active"));
      row.classList.add("active");
      onProductExplain(row.dataset.pid);
    }));
}

// ================================================================== //
// 加载 + 渲染基础数据
// ================================================================== //
async function loadRuntimeMode() {
  let j;
  try {
    const r = await apiFetch("/api/runtime_mode");
    if (!r.ok) throw new Error("HTTP " + r.status);
    j = await r.json();
  } catch (e) {
    console.error("loadRuntimeMode failed", e);
    const badge = $("mode-badge");
    if (badge) {
      badge.textContent = "⚠ 状态未知";
      badge.className = "badge b-mock";
      badge.title = "运行模式接口不可用: " + e.message;
    }
    return;
  }
  const badge = $("mode-badge");
  // 降级要看得见: 此前只按 LLM 是否 mock 上色, 于是"向量库回退到内存"这种状态
  // 显示成绿油油的 🔌 live —— 而它意味着每次重启都要重新嵌入全部产品 (真花钱)、
  // 且检索质量改变。两种降级都标出来。
  const vsFallback = String(j.vector_store || "").includes("fallback");
  if (j.llm === "mock") {
    badge.textContent = vsFallback ? "🧪 mock · ⚠向量库回退" : "🧪 mock";
    badge.className = "badge b-mock";
  } else if (vsFallback) {
    badge.textContent = "⚠ 向量库回退";
    badge.className = "badge b-warn";
  } else {
    badge.textContent = "🔌 live";
    badge.className = "badge b-real";
  }
  // 客户库降级 (生产审查 P1-2): 库断了会沿用旧缓存 / 返回空列表, 而此前界面
  // 一切正常 —— 经理据此对客户说"您没有持仓", 是**事实性错误陈述**。
  // 后端把 customer_source 翻成 "mysql-degraded", 这里必须把它显出来。
  const custDeg = String(j.customer_source || "").includes("degraded");
  if (custDeg) {
    badge.textContent += " · ⚠ 客户库取数异常";
    badge.className = "badge b-warn";
  }
  // 后端自报版本 —— 前端静态资源是实时读盘的, 后端进程却要重启才更新, 于是很容易
  // 出现"新前端 + 旧后端": 表现为某个新接口 404、面板整块空白, 而用户不知道自己
  // 在看几轮之前的进程。顶栏直接显示, 不用再去猜 /api/health。
  const vbadge = $("version-badge");
  if (vbadge) {
    if (j.version) {
      // 后端回的是裸版本数字 (如 0.1.1), 徽标这边补 "v" 前缀
      vbadge.textContent = `v${j.version}`;
      vbadge.className = "badge b-ver";
      vbadge.title = `后端进程版本 v${j.version}。改了后端代码后这里没变 → 服务没重启。`;
    } else {
      vbadge.textContent = "v? 旧后端";
      vbadge.className = "badge b-mock";
      vbadge.title = "后端没返回 version 字段 —— 跑的是旧进程, 重启服务即可。";
    }
  }
  // 悬停显示**具体**用的模型 — 否则只看到 "live" 根本不知道是哪个模型、
  // 嵌入是不是真的在用（曾经配了 key 但嵌入一直静默降级, 界面上完全看不出来）
  const cfg = j.llm_config || {};
  const health = j.llm_health || {};
  const calls = health.calls || {};
  const lines = [
    `LLM: ${j.llm}`,
    `对话模型: ${cfg.model || health.chat_model || "—"}`,
    `嵌入模型: ${cfg.embed_model || health.embed_model || "—"}`,
    `嵌入维度: ${health.embed_dim_actual || cfg.embed_dim || "—"}`,
    `向量库: ${j.vector_store || "—"}`,
    `客户数据源: ${j.customer_source || "—"}`,
    `接口地址: ${cfg.base_url || health.base_url || "—"}`,
    `API Key: ${cfg.api_key || "—"}`,
  ];
  const ch = j.customer_health || {};
  if (ch.degraded && ch.degraded.degraded) {
    lines.push(`⚠️ 客户库取数异常（${(ch.degraded.kinds || []).join("/") || "未知"}），`
             + `当前列表可能是旧缓存或空 —— 不可据此判断"客户没有持仓"`);
  }
  if (calls.embed_fallback) {
    lines.push(`⚠️ 嵌入降级 ${calls.embed_fallback} 次（已在用兜底向量）`);
  }
  if (calls.chat_fallback) {
    lines.push(`⚠️ 对话降级 ${calls.chat_fallback} 次（已回退 mock 话术）`);
  }
  badge.title = lines.join("\n");
}

// ================================================================== //
// 知识图谱: 产品线 › 系列 › 产品 三级下钻
//
// 为什么不画全量图: 147 支产品 + 26 个概念 + 1 个机构 = 174 节点 / 1000+ 边, 而其中
// "中邮理财"(147 边) 和"稳健收益"(135 边, 覆盖 92% 产品) 是两颗纯噪声的枢纽 ——
// 一星放射把结构全压平了. 所以默认只画当前这一级 (产品线级 ≈36 节点), 点节点下钻.
// 投影与筛选逻辑全在 tools/kg_view.py, 这里只负责画。
// ================================================================== //
async function loadKG({ reset = true } = {}) {
  if (reset) {
    state.kgLevel = "line";
    state.kgLine = null;
    state.kgSeries = null;
  }
  const q = new URLSearchParams({ level: state.kgLevel });
  if (state.kgLine) q.set("line", state.kgLine);
  if (state.kgSeries) q.set("series", state.kgSeries);
  if (state.kgCommon) q.set("include_common", "true");

  let view;
  try {
    const r = await apiFetch(`/api/knowledge_graph/tree?${q}`);
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    view = await r.json();
  } catch (e) {
    console.error("loadKG failed", e);
    toast(`知识图谱加载失败: ${e.message}`);
    renderKGError(e);       // toast 一闪而过, 画布上要留个能读的说明
    return;
  }
  // 后端会跳过"只有一个节点的中间层" (灵活 20 支全是鸿运), 所以路径以后端返回为准
  state.kgLevel = view.level;
  state.kgLine = view.focus.line;
  state.kgSeries = view.focus.series;

  renderKGCrumbs(view);
  renderKG(view);
}

async function drillKG(target) {
  if (!target) return;
  state.kgLevel = target.level;
  state.kgLine = target.line || null;
  state.kgSeries = target.series || null;
  await loadKG({ reset: false });
}

function renderKGCrumbs(view) {
  const crumbs = view.breadcrumb || [];
  $("kg-crumbs").innerHTML = crumbs.map((c, i) => {
    const last = i === crumbs.length - 1;
    const sep = i ? `<span class="kg-sep">›</span>` : "";
    if (last) return `${sep}<span class="kg-crumb current">${escAttr(c.label)}</span>`;
    return `${sep}<button class="kg-crumb" data-i="${i}">${escAttr(c.label)}</button>`;
  }).join("");
  qsa("#kg-crumbs .kg-crumb[data-i]").forEach(b => {
    b.addEventListener("click", () => drillKG(crumbs[+b.dataset.i]));
  });

  const s = view.stats || {};
  $("kg-stats").textContent =
    `${s.node_count} 节点 · ${s.edge_count} 边 · 覆盖 ${s.scope_products}/${s.total_products} 支产品`;

  const common = s.common_concepts || [];
  const names = common.map(h => `${escAttr(h.label)} (${Math.round(h.coverage * 100)}%)`).join("、");
  let note = "";
  if (s.scope_uniform) {
    note = `该范围内 <b>${s.scope_products}</b> 支产品的选品维度完全一致 (${names})` +
           ` —— 只保留 3 个共同特征, 不再重复连线; 差异请看右栏产品解释器。`;
  } else if (common.length) {
    note = s.include_common
      ? `高频概念已展开: ${names} —— 取消勾选可收起。`
      : `已隐去 <b>${common.length}</b> 个无区分度的高频概念: ${names}` +
        ` —— 勾选右侧「显示高频概念」可放回。`;
  }
  $("kg-note").innerHTML = note;
}

// 加载失败时只弹一个 toast 是不够的 —— 提示一闪而过, 用户面对的是一块空白画布,
// 完全没法判断是后端没重启、还是接口挂了。这里把原因直接写在画布位置上。
async function renderKGError(err) {
  if (state.network) { state.network.destroy(); state.network = null; }
  $("kg-stats").textContent = "";
  $("kg-note").textContent = "";

  const msg = (err && err.message) ? err.message : String(err);
  $("kg-canvas").innerHTML = `
    <div class="kg-error">
      <div class="kg-error-title">知识图谱加载失败</div>
      <div class="kg-error-msg">
        接口 <code>/api/knowledge_graph/tree</code> 未返回数据: <b>${escAttr(msg)}</b>
      </div>
      <div class="kg-error-probe" id="kg-error-probe">正在探测后端版本…</div>
      <ul class="kg-error-hint">
        <li>最常见原因: <b>后端进程没重启</b>。服务以 <code>reload=False</code> 启动,
            改完后端代码不会自动生效 —— 旧进程上没有这个接口, 只会返回 404。</li>
        <li>重启: <code>cd LC_Recommend_System &amp;&amp; LC_PORT=8000 python api/server.py</code>,
            然后刷新本页。</li>
      </ul>
    </div>`;

  // 顺手把后端真实版本捞出来, 省得用户自己猜
  let probe = null;
  try {
    const h = await fetch("/api/health").then(r => r.json());
    probe = `后端 <code>/api/health</code> 回报 version = <b>${escAttr(h.version || "未知")}</b>` +
            ` —— 与页面资源版本不一致时, 重启服务即可。`;
  } catch (_) {
    probe = `后端 <code>/api/health</code> 也取不到 —— 服务可能已经退出, ` +
            `确认 <code>api/server.py</code> 是否还在运行。`;
  }
  const probeBox = $("kg-error-probe");   // await 期间画布可能已被换掉, 重新取
  if (probeBox) probeBox.innerHTML = probe;
}

function renderKG(view) {
  if (state.network) state.network.destroy();
  state.network = null;
  _kgMini = null;             // 下钻/重绘后节点坐标全变, 旧的小地图映射作废

  const nodes = view.nodes.map(n => {
    const st = nodeStyle(n.type);
    return {
      id:    n.id,
      label: n.label,
      group: n.type,
      shape: st.shape,
      size:  n.size || st.size,
      color: { background: st.bg, border: st.border,
               highlight: { background: st.color, border: st.color } },
      font:  { color: "#0f172a",
               size: n.type === "product_line" ? 15 : (n.type === "product" ? 12 : 13),
               face: "-apple-system, sans-serif" },
      borderWidth: n.drill ? 3 : 2,
      title: kgTooltip(n),
    };
  });

  const edges = view.edges.map(e => {
    const isAgg = !!e.support;
    const color = e.relation === "leads_to" ? "#d97706" : "#16a34a";
    // 聚合边按命中产品数分浓淡: "只落在 1 支产品上" 的弱关联要淡到几乎看不见,
    // 否则 50 多条概念→产品线 的边会把仅有的几条强关联淹掉。
    const opacity = isAgg ? 0.18 + 0.55 * Math.min(1, e.support / 25) : 0.75;
    return {
      id:    e.id,
      from:  e.source,
      to:    e.target,
      arrows: { to: { enabled: e.relation === "leads_to", scaleFactor: 0.5 } },
      dashes:  e.relation === "suitable_for" ? [4, 4] : [2, 2],
      color:   { color, opacity },
      width:   isAgg ? aggEdgeWidth(e.support) : Math.max(1, e.weight * 2),
      smooth:  { enabled: true, type: "continuous", roundness: 0.1 },
    };
  });

  // 产品层节点最多 (34 支 + 十几个概念), 斥力给足否则挤成一坨; 上层节点少, 反而要
  // 更强的向心力 —— 否则只有 1~2 支产品的产品线 (财富优选 / 固收心选全球) 会被斥力
  // 甩到远处, 整个包围盒被撑大, vis 只好继续缩小, 标签就小到看不清了。
  // 这两个值是一起调出来的: 斥力再大一点 → 稀疏的产品线飞走; 再小一点 → 概念挤成一团。
  const dense = view.level === "product";
  state.network = new vis.Network($("kg-canvas"), { nodes, edges }, {
    nodes: { borderWidth: 2 },
    physics: {
      enabled: true,
      stabilization: { iterations: 400 },
      barnesHut: {
        gravitationalConstant: dense ? -16000 : -6500,
        centralGravity: dense ? 0.3 : 0.55,
        springLength: dense ? 150 : 145,
        springConstant: dense ? 0.04 : 0.035,
        damping: 0.45,
        avoidOverlap: dense ? 0 : 0.25,
      },
    },
    interaction: { hover: true, tooltipDelay: 200 },
  });
  state.network.once("stabilizationIterationsDone", () => {
    state.network.setOptions({ physics: { enabled: false } });
    // 物理稳定 = 节点坐标定稿, 这时画小地图才有意义
    refreshKgMinimap(view);
  });
  state.network.on("click", (p) => {
    if (!p.nodes.length) return;
    const node = view.nodes.find(n => n.id === p.nodes[0]);
    if (node && node.drill) drillKG(node.drill);
  });
  // 缩放/平移后同步小地图上的"当前视口"方框
  state.network.on("zoom", () => drawKgMinimapFrame());
  state.network.on("dragEnd", () => drawKgMinimapFrame());

  setupKgMinimap();
}

// ================================================================== //
// 图谱小地图 + 全景按钮
//
// 为什么需要: 图谱是 canvas 绘制, 没有滚动条可拉。放大后画布外的节点就"消失"了,
// 用户既不知道图谱还有多大, 也没有办法快速跳过去。小地图把**全景**缩略画一遍,
// 再叠一个方框标出当前视口 —— 点/拖小地图即可跳转, 迷路了按"全景"回到 fit。
//
// 坐标换算 (vis-network 9.x):
//   getPositions()     节点 → 世界坐标
//   getViewPosition()  视口**中心**对应的世界坐标
//   getScale()         像素/世界单位
// 于是当前视口覆盖的世界矩形 = 中心 ± (画布尺寸/2)/scale。
// ================================================================== //
function setupKgMinimap() {
  const box = $("kg-minimap");
  if (!box) return;
  box.hidden = false;

  const jump = (ev) => jumpMinimapTo(ev);
  box.addEventListener("pointerdown", (ev) => {
    box.setPointerCapture?.(ev.pointerId);
    box._dragging = true;
    jump(ev);
  });
  box.addEventListener("pointermove", (ev) => {
    if (box._dragging) jump(ev);
  });
  const stop = (ev) => {
    box._dragging = false;
    box.releasePointerCapture?.(ev.pointerId);
  };
  box.addEventListener("pointerup", stop);
  box.addEventListener("pointercancel", stop);

  const fitBtn = $("kg-fit-btn");
  if (fitBtn && !fitBtn._bound) {
    fitBtn._bound = true;
    fitBtn.addEventListener("click", () => {
      if (!state.network) return;
      state.network.fit({ animation: { duration: 320, easingFunction: "easeInOutQuad" } });
    });
  }
}

function refreshKgMinimap(view) {
  const canvas = $("kg-minimap-canvas");
  const box = $("kg-minimap");
  if (!canvas || !box || !state.network) return;

  const ids = view.nodes.map(n => n.id);
  let pos;
  try {
    pos = state.network.getPositions(ids);
  } catch (_) {
    return;
  }
  const pts = Object.values(pos || {});
  if (!pts.length) return;

  // 节点半径也算进去, 否则最外圈节点会被小地图切边
  const pad = 40;
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const p of pts) {
    minX = Math.min(minX, p.x); maxX = Math.max(maxX, p.x);
    minY = Math.min(minY, p.y); maxY = Math.max(maxY, p.y);
  }
  minX -= pad; maxX += pad; minY -= pad; maxY += pad;

  // 视口也要纳入边界 —— 否则拖到空白处时方框会跑到小地图外面
  const vp = _viewRectWorld();
  if (vp) {
    minX = Math.min(minX, vp.left); maxX = Math.max(maxX, vp.right);
    minY = Math.min(minY, vp.top); maxY = Math.max(maxY, vp.bottom);
  }

  const dpr = window.devicePixelRatio || 1;
  const w = box.clientWidth, h = box.clientHeight;
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);

  // 等比放进小地图, 居中留白
  const worldW = Math.max(1, maxX - minX);
  const worldH = Math.max(1, maxY - minY);
  const k = Math.min(w / worldW, h / worldH) * 0.92;
  const offX = (w - worldW * k) / 2;
  const offY = (h - worldH * k) / 2;

  _kgMini = { minX, minY, k, offX, offY, dpr, w, h, pos };
  drawKgMinimapFrame();
}

//: 世界坐标 → 视口覆盖的世界矩形
function _viewRectWorld() {
  if (!state.network) return null;
  const el = $("kg-canvas");
  if (!el) return null;
  const c = state.network.getViewPosition();
  const s = state.network.getScale() || 1;
  const halfW = (el.clientWidth / 2) / s;
  const halfH = (el.clientHeight / 2) / s;
  return {
    left: c.x - halfW, right: c.x + halfW,
    top: c.y - halfH, bottom: c.y + halfH,
  };
}

function drawKgMinimapFrame() {
  const canvas = $("kg-minimap-canvas");
  if (!canvas || !_kgMini) return;
  const { minX, minY, k, offX, offY, dpr, pos } = _kgMini;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, _kgMini.w, _kgMini.h);

  const toX = (x) => offX + (x - minX) * k;
  const toY = (y) => offY + (y - minY) * k;

  // 节点点阵 —— 只要轮廓, 不画标签
  ctx.fillStyle = "rgba(100, 116, 139, .55)";
  for (const p of Object.values(pos)) {
    const r = 1.6;
    ctx.beginPath();
    ctx.arc(toX(p.x), toY(p.y), r, 0, Math.PI * 2);
    ctx.fill();
  }

  // 当前视口方框
  const vp = _viewRectWorld();
  if (vp) {
    const x1 = toX(vp.left), y1 = toY(vp.top);
    const x2 = toX(vp.right), y2 = toY(vp.bottom);
    ctx.fillStyle = "rgba(79, 70, 229, .12)";
    ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
    ctx.strokeStyle = "#4f46e5";
    ctx.lineWidth = 1.5;
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
  }
}

//: 点击小地图 → 把视口中心移到那个世界坐标
function jumpMinimapTo(ev) {
  if (!_kgMini || !state.network) return;
  const box = $("kg-minimap");
  const rect = box.getBoundingClientRect();
  const px = ev.clientX - rect.left;
  const py = ev.clientY - rect.top;
  const worldX = _kgMini.minX + (px - _kgMini.offX) / _kgMini.k;
  const worldY = _kgMini.minY + (py - _kgMini.offY) / _kgMini.k;
  state.network.moveTo({ position: { x: worldX, y: worldY }, animation: false });
  drawKgMinimapFrame();
}

// 节点悬浮提示. ⚠️ 返回值被 vis-network 当 **HTML** 塞进 tooltip 弹层
// (它的 Popup 内部用 innerHTML), 所以这里的每个插值都必须转义 —— 标签里
// 混着产品名/概念名, 而产品名来自 Excel / 上游接口, 是可被污染的。
function kgTooltip(n) {
  const p = n.properties || {};
  if (n.type === "product_line") {
    return `${esc(n.label)}\n产品线 · ${esc(p.series_count)} 个系列\n点击进入下一级`;
  }
  if (n.type === "series") {
    return `${esc(n.label)}\n系列 · 产品线 ${esc(p.line)}\n点击展开产品`;
  }
  if (n.type === "concept") {
    const cov = p.coverage != null ? ` · 覆盖率 ${Math.round(p.coverage * 100)}%` : "";
    return `${esc(n.label)}\n选品概念${cov}`;
  }
  const rl = p.risk_level ? (RISK_LEVEL_LABEL[p.risk_level] || p.risk_level) : "—";
  return `${esc(n.label)}\n${esc(p.product_id || "")}\n${esc(p.product_type_label || "—")} · ${esc(rl)}` +
         `${p.min_hold_label ? " · " + esc(p.min_hold_label) : ""}`;
}

async function loadBehavior(uid) {
  try {
    const r = await apiFetch(`/api/users/${uid}/behavior`);
    if (!r.ok) throw new Error("HTTP " + r.status);
    const j = await r.json();
    renderBehavior(j);
  } catch (e) {
    // 不再静默隐藏面板 —— 面板"凭空消失"会被读成"该客户没有行为数据", 那是
    // 一个**事实性误判**(与项目"失败不能静默成空"的约定相悖)。失败态落到页面上。
    console.error("loadBehavior failed", e);
    renderBehaviorError(uid, e);
  }
}

// 行为画像取数失败 —— 明确区分"取不到"与"没有数据"
function renderBehaviorError(uid, e) {
  const card = $("behavior-card");
  if (!card) return;
  card.hidden = false;
  const msg = (e && e.message) ? e.message : "网络异常";
  $("behavior-meta").textContent = `${uid || ""} · 加载失败`;
  $("behavior-summary").innerHTML = `
    <div class="behavior-tile" style="grid-column:1/-1;">
      <div class="label">行为画像加载失败</div>
      <div class="value" style="font-size:13px;line-height:1.5;">
        ${esc(msg)} —— 这不代表“该客户没有行为数据”，请稍后重试。
      </div>
    </div>`;
  $("behavior-events").innerHTML = "";
}

async function loadRules() {
  try {
    const r = await apiFetch("/api/rules");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const j = await r.json();
    renderRules(j);
  } catch (e) {
    // 规则库拉不到时, 面板上要留下可读的说明 —— 空壳看不出是"没规则"还是"挂了"
    console.error("loadRules failed", e);
    state.canManageRules = false;
    state.rules = [];
    const tb = $("rule-toolbar");
    if (tb) tb.hidden = true;          // 拉不到就别露编辑入口: 点了必然失败
    $("rules-view").innerHTML =
      '<div class="empty">规则库加载失败 — ' + esc(e.message) + '</div>';
  }
}

// ================================================================== //
// 渲染: 行为信号面板
// ================================================================== //
function renderBehavior(j) {
  if (!j.profile) {
    $("behavior-card").hidden = true;
    return;
  }
  $("behavior-card").hidden = false;
  const p = j.profile;
  $("behavior-meta").textContent = `${p.user_id} · 总事件 ${p.total_events}`;
  const tilt = parseFloat(p.risk_tilt);
  const tiltClass = tilt > 0 ? "tilt-pos" : (tilt < 0 ? "tilt-neg" : "");
  const tiltLabel = tilt > 0 ? `偏激进 +${tilt.toFixed(2)}` :
                    tilt < 0 ? `偏保守 ${tilt.toFixed(2)}` : `中性 ${tilt.toFixed(2)}`;
  // 热概念存的是 KG 概念 ID (education_fund 之类), 必须翻成中文再看给客户
  const hotHtml = (p.hot_concepts || [])
    .map(c => `<span class="tag">${esc(labelOf(GOAL_LABEL, c))}</span>`).join(" ") || "—";

  $("behavior-summary").innerHTML = `
    <div class="behavior-tile"><div class="label">风险倾向</div>
      <div class="value ${tiltClass}">${esc(tiltLabel)}</div></div>
    <div class="behavior-tile"><div class="label">热概念</div>
      <div class="value" style="font-size:13px;line-height:1.4;">${hotHtml}</div></div>
    <div class="behavior-tile"><div class="label">投诉产品</div>
      <div class="value" style="font-size:13px;">${esc((p.complaint_products || []).join(", ") || "无")}</div></div>
    <div class="behavior-tile"><div class="label">最近活动</div>
      <div class="value" style="font-size:13px;">${esc(p.last_active_at ? new Date(p.last_active_at).toLocaleDateString() : "—")}</div></div>
  `;

  const evHtml = (j.events || []).map(ev => {
    const w = ev.weight || 0;
    const cls = w < 0 ? "ev-neg" : (w > 1 ? "ev-pos" : "");
    const target = ev.product_id || (ev.product_ids || []).join(", ") || ev.query || "—";
    return `
      <div class="ev">
        <span class="ev-type ${cls}">${esc(labelOf(BEHAVIOR_LABEL, ev.type))}</span>
        <span class="ev-msg" style="flex:1;">${esc(target)}</span>
        <span class="ev-ts">${esc(new Date(ev.timestamp).toLocaleDateString())}</span>
        <span style="font-family:monospace; color:${w<0?'var(--bad)':'var(--text-muted)'};">${w>0?'+':''}${esc(w)}</span>
      </div>
    `;
  }).join("");
  $("behavior-events").innerHTML = evHtml || '<div class="empty">该用户暂无事件</div>';
}

// ================================================================== //
// 推荐
// ================================================================== //
// 一次推荐在后端是**串行**跑的: 意图识别 → 多路召回 → LLM 精排 → 逐条生成话术.
// 接了真实模型之后 40~90s 是常态 (模型逐条生成, 不是在卡死), 撞上超时重试还会更久.
// 所以这里必须做三件事, 否则用户只能看到一句"⏳ 推荐中…", 根本分不清
// "正在跑" 和 "已经挂了" —— 2026-09-16 用户就是这么被卡住的:
//   ① 秒级计时 (让等待可感知); ② 硬超时中止 (fetch 默认没有超时);
//   ③ 失败原因落到卡片里 (一闪而过的 toast 不够, 见 renderRecommendError).
const RECOMMEND_TIMEOUT_MS = 240000;

async function onRecommend() {
  if (!state.currentUser) { toast("请先选择用户"); return; }
  const query = $("query-input").value.trim();
  if (!query) { toast("请输入需求描述"); return; }

  const btn = $("btn-recommend");
  btn.disabled = true;

  const t0 = Date.now();
  const paint = () => {
    btn.textContent = `⏳ 推荐中… ${Math.round((Date.now() - t0) / 1000)}s`;
  };
  paint();
  const tick = setInterval(paint, 500);

  const ac = new AbortController();
  const killer = setTimeout(() => ac.abort(), RECOMMEND_TIMEOUT_MS);

  try {
    const r = await apiFetch("/api/recommend", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ user_id: state.currentUser, user_query: query }),
      signal: ac.signal,
    });
    if (!r.ok) {
      // 后端错误体是 {"detail": "..."}，直接塞进 Error 会让界面显示一坨 JSON
      let msg = r.statusText;
      try {
        const body = await r.json();
        if (body && body.detail) msg = body.detail;
      } catch (_) { /* 非 JSON 错误体，保留 statusText */ }
      throw new Error(msg);
    }
    const j = await r.json();
    // 兜底：后端已把流水线失败改成 503，但这里再守一道 —— 只要 success 不是 true，
    // 就不能把"没算出来"渲染成"已出 0 个推荐"。
    if (j.success !== true) {
      throw new Error(
        (j.failed_step ? `推荐未完成（${j.failed_step} 阶段失败）：` : "推荐未完成：") +
        (j.failure_reason || "内部错误，请稍后重试"));
    }
    renderRecommend(j);
    renderPortfolio(j);
    renderCashProducts(j);
    renderTrace(j);
    renderDetail(j);
    switchTab("trace");
    if (j.behavior_boosted && j.behavior_boosted.length) {
      toast(`✨ 行为增强命中 ${j.behavior_boosted.length} 个产品: ${j.behavior_boosted.join(", ")}`);
    } else {
      toast(`已出 ${j.recommendations.length} 个推荐`);
    }
  } catch (e) {
    console.error(e);
    const secs = Math.round((Date.now() - t0) / 1000);
    const msg = (e && e.name === "AbortError")
      ? `超过 ${Math.round(RECOMMEND_TIMEOUT_MS / 1000)}s 仍未返回，已主动中止`
      : (e && e.message) || String(e);
    renderRecommendError(msg, secs);
    toast("推荐失败: " + msg);
  } finally {
    clearInterval(tick);
    clearTimeout(killer);
    btn.disabled = false;
    btn.textContent = "▶ 开始推荐";
  }
}

// 推荐失败时把原因**落在页面上**, 而不是只弹个 toast.
// 理由同 renderKGError: toast 一闪而过, 画布/卡片区一片空白时用户无从判断.
function renderRecommendError(msg, waitedSec) {
  const card = $("rec-card");
  card.hidden = false;
  $("rec-meta").textContent = "失败";
  // 失败结果不该留着上一次的语义降级横幅（否则两件事会被混在一起读）
  const semNote = $("rec-semantic-note");
  if (semNote) { semNote.hidden = true; semNote.innerHTML = ""; }
  $("rec-list").innerHTML = `
    <div class="rec-error">
      <div class="rec-error-title">⚠️ 推荐未完成（已等待 ${waitedSec}s）</div>
      <div class="rec-error-body">${escAttr(msg)}</div>
      <div class="rec-error-hint">
        常见原因：模型调用超时 / 服务刚重启还在灌产品向量 / 后端进程是旧版本。<br>
        先核对顶栏版本徽标与 <code>version.py</code> 是否一致，再点一次「开始推荐」。
      </div>
    </div>`;
}

// 推荐理由的来源 → 角标映射. source === "llm" 故意不在表里 —— 正常情况不该打扰用户.
// 背景: 链路上有三层降级 (没接模型 / 模型调用失败 / 模型输出无法解析), 三层产出的
// 文字与真模型写的**在界面上完全一样**, 产品经理拿去对客户讲时无从分辨, 属于合规风险.
const LLM_SOURCE_BADGE = {
  llm_fallback: {
    label: "⚠️ 降级生成",
    cls: "src-warn",
    title: "模型调用失败，本条由兜底话术生成 — 不能当作模型结论使用",
  },
  rule: {
    label: "⚠️ 规则生成",
    cls: "src-warn",
    title: "模型返回内容无法解析，本条由规则模板拼装",
  },
  mock: {
    label: "🧪 mock 话术",
    cls: "src-mock",
    title: "未接入真实模型，本条为 mock 话术",
  },
};

// (escAttr 已在文件顶部定义, 这里保留旧名字的说明位以免读者找不到)

function renderRecommend(j) {
  $("rec-card").hidden = false;
  $("rec-meta").textContent = `${j.recommendations.length} 个产品 · 风险 ${j.risk.final_risk_level}`;

  // 语义召回降级横幅（2026-09-17 生产审查 P1-1）。
  // 真实模式下库里存的是真语义向量；某次 query 嵌入失败会静默退回**本地哈希
  // 词袋**向量 —— 那不是语义可比量，跟真向量算出来的相似度是**无意义排序**，
  // 却仍以 semantic 权重 0.40 混进最终结果。经理看到的 5 只产品，召回依据其实
  // 已经失效，而界面此前完全看不出来。所以降级时要显眼地说出来。
  const semNote = $("rec-semantic-note");
  if (semNote) {
    if (j.semantic_source && j.semantic_source !== "real") {
      semNote.hidden = false;
      semNote.innerHTML =
        `<div class="rule-banner bad" title="${escAttr(j.semantic_error || "")}">`
        + `⚠️ <b>语义召回已降级</b>：本次语义通道退回本地兜底向量`
        + `（不是语义向量），<b>排序依据不可信</b>，请结合图谱/规则通道与人工判断复核。</div>`;
    } else {
      semNote.hidden = true;
      semNote.innerHTML = "";
    }
  }

  const list = $("rec-list");
  list.innerHTML = "";
  const boosted = new Set(j.behavior_boosted || []);
  j.recommendations.forEach((rec, i) => {
    const card = document.createElement("div");
    card.className = "rec-card";
    const isBoosted = boosted.has(rec.product_id);
    const channels = rec.channels || [];

    // 逐条标注推荐理由的来源 — 只有真模型生成时才什么都不显示
    const reco = rec.recommendation || null;
    const srcInfo = reco ? LLM_SOURCE_BADGE[reco.source] : null;
    const srcBadge = srcInfo
      ? `<span class="src-badge ${srcInfo.cls}" title="${escAttr(
          [srcInfo.title, reco.source_error ? "原因: " + reco.source_error : ""]
            .filter(Boolean).join(" · ")
        )}">${srcInfo.label}</span>`
      : "";

    const ret1y = rec.annualized_return_1y;
    const dd1y = rec.max_drawdown_1y;
    const retPct = pct(ret1y, 2, true);
    const ddPct = dd1y != null ? "-" + pct(dd1y) : "—";
    const retCls = ret1y == null ? "" : (ret1y >= 0 ? "up" : "down");

    // 精排分 —— AI 判断的契合度，0~1。它与下面的「召回分」是两回事：
    //   精排分决定名次（所以必定随名次递减）
    //   召回分只反映多路召回的相关性（与名次无关，可能乱序）
    // 补位产品没走精排 → 后端给 null，这里显示"—"，不编数字。
    const rs = rec.rank_score;
    const rankScoreHtml = (rs == null)
      ? `<span class="rec-rank-score is-na" title="该产品由召回分补位进入，未参与智能精排，无精排分">精排分 —</span>`
      : `<span class="rec-rank-score" title="智能精排给出的契合度（0~1），决定推荐名次。同一次推荐中随名次递减。">精排分 ${esc(Number(rs).toFixed(3))}</span>`;

    card.innerHTML = `
      <div class="rec-card-head">
        <span class="rec-rank">#${i + 1}</span>
        <span class="rec-name">${esc(rec.name || rec.product_id)}</span>
        <span class="rec-id">${esc(rec.product_id)}</span>
        ${isBoosted ? '<span class="boosted-badge">★ 个性化</span>' : ""}
        ${rankScoreHtml}
        <span class="rec-risk" data-rl="${esc(rec.risk_level || "")}">${esc(rec.risk_level || "")}</span>
      </div>
      <div class="rec-meta-row">
        <div class="rec-meta-cell"><span class="label">类别</span><span class="value">${esc(rec.product_type_label || PRODUCT_TYPE_LABEL[rec.product_type] || "—")}</span></div>
        <div class="rec-meta-cell"><span class="label">开放</span><span class="value">${esc(rec.open_type || "—")}${rec.min_hold_label && rec.min_hold_label !== "1天" ? " · " + esc(rec.min_hold_label) : ""}</span></div>
        <div class="rec-meta-cell"><span class="label">${esc(periodLabel(rec.display_period))}年化</span><span class="value ${retCls}">${retPct}</span></div>
        <div class="rec-meta-cell"><span class="label">区间最大回撤</span><span class="value">${ddPct}</span></div>
      </div>
      <div class="rec-tags">
        ${channels.map(c => `<span class="rec-tag">${esc(labelOf(CHANNEL_LABEL, c))}</span>`).join("")}
      </div>
      <div class="rec-score">
        <span>召回通道 ${channels.length || 0}</span>
        <!-- 召回分（≠ 精排分）：只反映多路召回的相关性，与推荐名次无关。
             真正的排序依据是卡片头部那个「精排分」。 -->
        <span title="多路召回的相关性加权分，反映该产品被几路召回、各通道匹配度多高。它不决定推荐名次，因此可能与名次不一致。">召回分 <b>${esc((rec.score || 0).toFixed(3))}</b></span>
      </div>
      ${reco ? `<div class="rec-reason${srcInfo ? " rec-reason-degraded" : ""}">${srcBadge}${esc(reco.summary || "")}</div>` : ""}
    `;
    card.addEventListener("click", () => onProductExplain(rec.product_id));
    list.appendChild(card);
  });
}

// ================================================================== //
// 渲染: 组合配置 (pie + 持仓 + 约束)
// ================================================================== //
function renderPortfolio(j) {
  if (!j.portfolio || !j.portfolio.weights) {
    $("portfolio-card").hidden = true;
    return;
  }
  $("portfolio-card").hidden = false;
  const p = j.portfolio;
  // strategy 是后端枚举 (dual_blend / growth), 直接印给客户看没意义
  $("portfolio-meta").textContent = `${labelOf(STRATEGY_LABEL, p.strategy)} · 期望收益 ${(p.expected_return*100).toFixed(2)}% · 波动 ${(p.expected_volatility*100).toFixed(2)}%`;

  // ---- 双环图：外环 = 目标配置，内环 = 实际持仓 ----
  //
  // 为什么要两个环：模板给出的是"应该配成什么样"(如稳健 25%)，但若该桶
  // 没有合适产品，实际持仓会全部落在别的桶里。只画目标 = 骗人；
  // 只画实际 = 看不出偏离了设计。两个一起画，偏离一眼可见。
  const canvas = $("portfolio-canvas");
  const ctx = canvas.getContext("2d");
  // 按 CSS 实际尺寸 × DPR 重设画布, 否则高分屏上双环边缘会发虚。
  // CSS 定了 200×200, 这里只是让位图分辨率跟上, 逻辑坐标统一按 CSS 像素算。
  const dpr = window.devicePixelRatio || 1;
  const boxW = canvas.clientWidth || 200;
  const boxH = canvas.clientHeight || 200;
  if (canvas.width !== Math.round(boxW * dpr) || canvas.height !== Math.round(boxH * dpr)) {
    canvas.width = Math.round(boxW * dpr);
    canvas.height = Math.round(boxH * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);   // 之后一律用 CSS 像素坐标
  ctx.clearRect(0, 0, boxW, boxH);
  const cx = boxW / 2, cy = boxH / 2;
  const rOuter = Math.min(boxW, boxH) / 2 - 6;
  // 桶顺序 = 资金被锁的程度由松到紧
  const buckets = ["t0", "t1", "t2"];
  const colors  = [COLOR.t0, COLOR.t1, COLOR.t2];
  const target = p.weights_target || p.weights || {};
  const actual = p.weights_actual || target;

  const drawRing = (weights, rOut, rIn, alpha) => {
    let cur = -Math.PI / 2;
    buckets.forEach((b, i) => {
      const w = Number(weights[b]) || 0;
      if (w <= 0) return;
      const end = cur + w * 2 * Math.PI;
      ctx.beginPath();
      ctx.arc(cx, cy, rOut, cur, end);
      ctx.arc(cx, cy, rIn, end, cur, true);   // 反向画回来，形成环
      ctx.closePath();
      ctx.globalAlpha = alpha;
      ctx.fillStyle = colors[i];
      ctx.fill();
      ctx.globalAlpha = 1;
      cur = end;
    });
  };

  drawRing(target, rOuter, rOuter * 0.72, 0.45);   // 外环：目标（淡）
  drawRing(actual, rOuter * 0.68, rOuter * 0.38, 1.0);  // 内环：实际（实）

  // 中心：实际最大的那个桶，让"钱主要在哪"一眼可见
  const topB = buckets.reduce((a, b) => (Number(actual[b]) || 0) > (Number(actual[a]) || 0) ? b : a, "t0");
  const topW = Number(actual[topB]) || 0;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillStyle = COLOR[topB] || "#334155";
  ctx.font = "600 13px -apple-system, 'PingFang SC', sans-serif";
  ctx.fillText(labelOf(BUCKET_LABEL, topB), cx, cy - 7);
  ctx.fillStyle = "#0f172a";
  ctx.font = "700 15px -apple-system, 'PingFang SC', sans-serif";
  ctx.fillText(`${(topW * 100).toFixed(0)}%`, cx, cy + 11);

  // ---- 权重对照表：目标 vs 实际，偏差超 5% 标黄 ----
  const GAP_WARN = 0.05;
  $("portfolio-weights").innerHTML = `
    <div class="pw-head">
      <span></span>
      <span class="pw-col">目标</span>
      <span class="pw-col">实际</span>
    </div>` + buckets.map((b, i) => {
    const t = Number(target[b]) || 0;
    const a = Number(actual[b]) || 0;
    if (t <= 0 && a <= 0) return "";
    const gap = Math.abs(a - t) > GAP_WARN;
    return `
      <div class="portfolio-weight-row ${gap ? "gap-warn" : ""}" style="background:${colors[i]}11;">
        <span><span class="bw" style="background:${colors[i]};"></span><span class="bn">${esc(labelOf(BUCKET_LABEL, b))}</span></span>
        <span class="pw-t">${(t * 100).toFixed(1)}%</span>
        <span class="pw-a">${(a * 100).toFixed(1)}%</span>
      </div>
    `;
  }).join("") + `
    <div class="pw-legend">
      <span><i class="ring-outer"></i>外环 目标</span>
      <span><i class="ring-inner"></i>内环 实际</span>
    </div>`;

  // holdings
  $("portfolio-holdings").innerHTML = (p.suggested_holdings || []).map(h => `
    <div class="holding bucket-${esc(h.bucket)}">
      <div class="h-head">
        <span class="h-pid">${esc(h.product_id)}</span>
        <span class="h-w">${(h.weight * 100).toFixed(1)}%</span>
      </div>
      <div>${esc(h.name || "")}</div>
      <div style="color:var(--text-muted); font-size:11px;">${esc(labelOf(BUCKET_LABEL, h.bucket))} · ${esc(h.issuer || "")}</div>
    </div>
  `).join("") || '<div class="empty">无可建仓标的</div>';

  // 配置说明 —— 面向理财经理, 讲清"为什么这样配、哪里跟目标不一样"
  renderPortfolioRationale(p.rationale);

  // constraints
  $("portfolio-constraints").innerHTML = (p.constraints || []).map(c =>
    `<span class="constraint">${esc(c)}</span>`
  ).join("");
}

// ---- 现金管理类产品 ----
//
// 与净值型产品**故意用不同的展示方式**：
//   * 净值型产品按"推荐分"排序，回答"投什么"；
//   * 现金类产品**不排序**，回答"这笔钱怎么随时取用"。
// 产品文档的结论是"收益不是决定项，产品的分工是靠功能和场景划出来的"，
// 若强行按分数排出一二三，等于把四个不同用途的工具拉成一条赛道比快慢。
// 所以这里按用途分组展示，让理财经理按客户场景自己挑。
const CASH_PURPOSE_GROUPS = [
  { key: "daily",  label: "日常花用",   hint: "需要能直接支付、随时变现" },
  { key: "large",  label: "大额变现",   hint: "手上有大额短期资金要随时取出" },
  { key: "salary", label: "代发工资",   hint: "工资入账，自动支付无需赎回" },
  { key: "plan",   label: "确定用途",   hint: "保险验资、还房贷等有明确时点的支出" },
];

function cashPurpose(p) {
  // 一款产品可能同时符合多个用途，按最强特征归类（用于分组标签，不排除它）
  if (p.scheduled_redeem && p.scheduled_redeem.length) return "plan";
  if (p.target_audience === "payroll") return "salary";
  if ((p.fast_redeem_limit || 0) >= 500000) return "large";
  if (p.supports_payment) return "daily";
  return "daily";
}

function renderCashProducts(j) {
  const card = $("cash-card");
  if (!card) return;
  const all = j.recommendations || [];
  const cash = all.filter(r => r.is_cash_product);

  // 没有命中现金类就整卡隐藏 —— 空着反而占位置、还让人以为漏了什么
  if (!cash.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;

  const liq = (j.intent || {}).liquidity_need;
  const LIQ_CN = { high: "高", medium: "中", low: "低" };
  $("cash-meta").textContent =
    `${cash.length} 款可用` +
    (liq ? ` · 客户流动性需求「${LIQ_CN[liq] || liq}」` : "") +
    ` · 按用途挑，不按收益排`;

  $("cash-list").innerHTML = cash.map(p => {
    const limit = p.fast_redeem_limit;
    const limitTxt = limit == null ? "—"
      : (limit >= 10000 ? `${(limit / 10000).toFixed(0)} 万` : `${limit.toLocaleString()} 元`);
    const feats = (p.features || [])
      .map(f => `<li>${esc(f)}</li>`).join("");
    const flags = [
      p.supports_payment ? "可支付消费" : null,
      p.night_market    ? "理财夜市"   : null,
      p.auto_payment    ? "自动支付"   : null,
      p.scheduled_redeem_label ? `预约赎回·${p.scheduled_redeem_label}` : null,
    ].filter(Boolean);

    return `
      <div class="cash-item">
        <div class="cash-head">
          <span class="cash-name">${esc(p.name)}</span>
          ${p.short_label ? `<span class="cash-tag">${esc(p.short_label)}</span>` : ""}
          <span class="cash-yield">${esc(p.yield_7d_label || "—")}</span>
        </div>
        <div class="cash-rows">
          <div class="cash-row"><span class="k">快赎额度</span><span class="v">每日 ${esc(limitTxt)}</span></div>
          ${flags.length ? `<div class="cash-row"><span class="k">功能</span>
            <span class="v">${flags.map(f => `<i class="cash-chip">${esc(f)}</i>`).join("")}</span></div>` : ""}
          ${p.target_audience_label ? `<div class="cash-row"><span class="k">客群</span>
            <span class="v note">${esc(p.target_audience_label)}</span></div>` : ""}
        </div>
        ${feats ? `<details class="cash-more"><summary>功能明细</summary><ul>${feats}</ul></details>` : ""}
      </div>`;
  }).join("") + `
    <div class="cash-note">
      七日年化为产品披露口径，与净值型产品的「近 1 年/近 6 月」年化不同，<b>不参与跨类排序</b>。
    </div>`;
}

// 「为什么这样配」区块.
// 后端 rationale.lines 已经是给理财经理看的口径（可以说"库内无 PR1 产品"），
// 前端只负责排版，不再改写措辞 —— 两处各写一套很容易慢慢说岔。
function renderPortfolioRationale(r) {
  const box = $("portfolio-rationale");
  if (!box) return;
  if (!r || !(r.lines || []).length) {
    box.innerHTML = "";
    return;
  }
  const gaps = r.bucket_gap || [];
  box.innerHTML = `
    <details class="pf-rationale" ${gaps.length ? "open" : ""}>
      <summary>配置说明${gaps.length ? `<span class="pf-gap-badge">${gaps.length} 处偏离目标</span>` : ""}</summary>
      <ol class="pf-lines">
        ${r.lines.map(l => `<li>${esc(l)}</li>`).join("")}
      </ol>
    </details>
  `;
}

// ================================================================== //
// 渲染: 执行轨迹
// ================================================================== //
// 步骤元数据: 名称 + 一句话说明"这一步在干什么".
// 说明文字是给不看代码的人看的 —— 原界面只有 reasoning 原文, 里面夹着
// education_fund / conf=0.90 这类内部标识, 客户看不懂。
const TRACE_STEPS = [
  ["intent_recognition",   "意图识别", "把客户一句话解析成投资目标与约束"],
  ["risk_assessment",      "风险评估", "画像 / 自述 / 行为加权, 定出可投档位"],
  ["product_matching",     "产品匹配", "多路召回并排, 选出最贴合的几只"],
  ["compliance_check",     "合规审查", "逐只过规则闸门, 该拦的当场拦下"],
  ["portfolio_allocation", "组合配置", "按风险档分桶配比, 校验集中度"],
];

// 状态词的展示映射: 后端回的是英文枚举, 界面上直接印 completed 很粗糙.
const TRACE_STATUS_TEXT = {
  completed: "完成",
  skipped:   "跳过",
  error:     "失败",
  degraded:  "降级",
  partial:   "部分完成",
};

// 耗时格式化: 7694.22 ms 读起来费劲, 超过 1 秒就换成秒.
function fmtMs(ms) {
  const v = Number(ms) || 0;
  if (v >= 1000) return `${(v / 1000).toFixed(2)} s`;
  return `${v.toFixed(v >= 100 ? 0 : 2)} ms`;
}

// 把 reasoning 里对客户无意义的内部片段转成人话.
// 不丢信息: 原文仍挂在元素的 title 上, 鼠标悬停可见.
function humanizeReason(text) {
  if (!text) return "";
  let s = String(text);
  // [base=3.0,intent=2.5,behavior=4.1666666666666667]
  //   -> 三项打分 画像 3.00 · 自述 2.50 · 行为 4.17
  // 单独抽出来是因为方括号里是浮点尾巴重灾区, 直接正则收敛会连相邻文字一起吃掉.
  s = s.replace(/\[([^\]]*=[^\]]*)\]/g, (_, inner) => {
    const parts = inner.split(",")
      .map(kv => kv.split("=").map(x => x.trim()))
      .filter(kv => kv.length === 2)
      .map(([k, v]) => {
        const n = Number(v);
        const name = VOTE_SOURCE_LABEL[k] || k;
        return `${name} ${Number.isFinite(n) ? n.toFixed(2) : v}`;
      });
    return parts.length ? `三项打分 ${parts.join(" · ")}` : inner;
  });
  // 桶名: "t0:30%, t1:45%, t2:25%" -> "随时可取 30% · 短期锁定 45% · 长期锁定 25%"
  // 旧键 (stable/balanced/growth) 一并保留 —— 历史推荐日志里还有那种写法
  // 分隔符统一成 · —— 保留原有的 "%, " 会和中文正文混在一起显得生硬
  s = s.replace(/\b(t0|t1|t2|stable|balanced|growth)\s*:\s*([0-9.]+)\s*%/g,
    (_, b, pct) => `${BUCKET_LABEL[b] || b} ${pct}%`);
  s = s.replace(/(随时可取|短期锁定|长期锁定|稳健仓|均衡仓|进取仓)\s+([0-9.]+%)[,;]\s*(?=(随时可取|短期锁定|长期锁定|稳健仓|均衡仓|进取仓))/g,
    "$1 $2 · ");
  // 概念 ID 单独出现时翻成中文: "投资目标: education_fund" -> "投资目标: 教育储备"
  s = s.replace(/\b([a-z]+(?:_[a-z]+)+)\b/g, m => {
    if (GOAL_LABEL[m]) return GOAL_LABEL[m];
    if (BUCKET_LABEL[m]) return BUCKET_LABEL[m];
    if (VOTE_SOURCE_LABEL[m]) return VOTE_SOURCE_LABEL[m];
    return m;
  });
  // 置信度已经单独做成标签了, 这里从正文里去掉, 避免同一数字出现两次
  s = s.replace(/\s*\(?\s*conf\s*=\s*[0-9.]+\s*\)?/gi, "");
  // 其余浮点尾巴, 保留到两位
  s = s.replace(/\d+\.\d{4,}/g, m => Number(m).toFixed(2));
  // 清理替换后可能残留的重复空格与悬空箭头
  s = s.replace(/\s{2,}/g, " ").replace(/\s*(->|→)\s*$/, "").trim();
  return s;
}

// 从 reasoning 里抽出置信度, 单独做成小标签, 不再混在正文里
function extractConf(text) {
  const m = String(text || "").match(/conf\s*=\s*([0-9.]+)/i);
  return m ? Number(m[1]) : null;
}

function renderTrace(j) {
  const execByStep = {};
  (j.execution_log || []).forEach(e => { execByStep[e.step] = e; });

  const rows = TRACE_STEPS.map(([key, name, hint], i) => {
    const log = execByStep[key] || { status: "skipped", time_ms: 0 };
    const status = log.status || "skipped";
    const isOk = status === "completed";
    // 三种状态分开渲染: 跳过不是错误, 用红色会让人以为系统坏了
    const isErr = status === "error" || status === "degraded" || status === "partial";
    const isSkip = !isOk && !isErr;
    const tone = isOk ? "ok" : (isErr ? "bad" : "skip");

    const rawReason = log.reasoning || "";
    const reason = humanizeReason(rawReason);
    const conf = extractConf(rawReason);
    // confidence 字段优先, 没有再从 reasoning 里捞
    const confVal = Number.isFinite(Number(log.confidence)) && Number(log.confidence) > 0
      ? Number(log.confidence) : conf;

    const marker = `<div class="trace-marker ${isOk ? "completed" : (isErr ? "error" : "")}">${i + 1}</div>`;

    const meta = [
      `<span class="tr-pill ${tone}">${esc(TRACE_STATUS_TEXT[status] || status)}</span>`,
      `<span class="tr-dur">${fmtMs(log.time_ms)}</span>`,
      // 跳过/失败没有置信度可言, 不显示比显示 0% 诚实
      isOk && confVal !== null && confVal !== undefined
        ? `<span class="tr-conf">置信度 ${(confVal * 100).toFixed(0)}%</span>` : "",
    ].join("");

    // 无 reasoning 时:
    //   跳过 -> 说明"为什么这一步没跑", 不要再复述 hint (标题旁已经有了)
    //   失败 -> 提示去看日志, 不要留白
    let emptyText = "";
    if (!reason) {
      if (isSkip) emptyText = "前置环节未完成，本步骤未执行";
      else if (isErr) emptyText = "未返回失败原因，请查看服务端日志";
    }
    const detail = reason
      ? `<div class="trace-reason" title="${esc(rawReason)}">${esc(reason)}</div>`
      : (emptyText ? `<div class="trace-reason tr-empty">${esc(emptyText)}</div>` : "");

    return `
      <div class="trace-step ${isErr ? "trace-step-bad" : ""}${isSkip ? " trace-step-skip" : ""}">
        ${marker}
        <div class="trace-body">
          <div class="trace-head">
            <div>
              <span class="trace-name">${esc(name)}</span>
              <span class="trace-hint">${esc(hint)}</span>
            </div>
            <div class="tr-meta">${meta}</div>
          </div>
          ${detail}
        </div>
      </div>
    `;
  }).join("");

  // 底部汇总: 总耗时 + 最慢环节.
  // 最慢环节必须把失败步骤也算进去 —— 失败那步往往才是最耗时的,
  // 只统计 completed 会指向一个根本不是瓶颈的环节 (实测踩过).
  const logs = (j.execution_log || []).filter(e => (Number(e.time_ms) || 0) > 0);
  const total = Number(j.total_time_ms)
    || (j.execution_log || []).reduce((a, e) => a + (Number(e.time_ms) || 0), 0);
  let slowest = "";
  if (logs.length) {
    const top = logs.reduce((a, b) => (Number(a.time_ms) || 0) >= (Number(b.time_ms) || 0) ? a : b);
    const nm = (TRACE_STEPS.find(s => s[0] === top.step) || [])[1] || top.step;
    // 瓶颈落在失败步骤上时, 明说"含失败耗时", 免得读者误解
    const tag = top.status === "completed" ? "" : "，含失败耗时";
    slowest = `最慢环节：${nm}（${fmtMs(top.time_ms)}${tag}）`;
  }
  const foot = `
    <div class="trace-foot">
      <span class="tf-total">总耗时 ${fmtMs(total)}</span>
      ${slowest ? `<span class="tf-slow">${esc(slowest)}</span>` : ""}
      <span class="tf-note">耗时含模型调用与向量检索；本地模式下通常为毫秒级</span>
    </div>`;

  $("trace-view").innerHTML = rows + foot;
}

// ================================================================== //
// 渲染: 推荐详情 (含通道权重 + 投票)
// ================================================================== //
function renderDetail(j) {
  const intent = j.intent || {};
  const risk   = j.risk   || {};
  const compl  = j.compliance || {};

  // ---- 意图识别: 用色块卡片, 不用裸表格 ----
  const intentCells = [
    ["投资目标", labelOf(GOAL_LABEL, intent.investment_goal)],
    ["投资期限", labelOf(HORIZON_LABEL, intent.time_horizon)],
    ["风险偏好", labelOf(RISK_PREF_LABEL, intent.risk_preference)],
    ["流动性",   labelOf(LIQUIDITY_LABEL, intent.liquidity_need)],
  ].map(([k, v]) => `<div class="dt-cell"><span class="dt-k">${esc(k)}</span><span class="dt-v">${esc(v)}</span></div>`).join("");

  const intentConf = Number(intent.confidence || 0);
  // 置信度独立一行, 与四宫格上下排列 —— 这是原本的样式, 保持不动。
  let html = section("意图识别", `
    <div class="dt-grid">${intentCells}</div>
    ${meterLine("解析置信度", intentConf, confTone(intentConf))}
  `);

  // ---- 风险评估 ----
  // 这里的核心信息是"最终可投上限", 必须一眼看到, 不能被表格淹掉。
  const lvl = risk.final_risk_level || "—";
  const rType = risk.risk_type_label || "";
  const votes = risk.votes || [];

  const ctx = risk.assessment_context || {};
  // market_factor 恒为 null（未接入）。**不显示** —— 显示"市场因子: —"
  // 会让人以为"算出来是空值", 实际是根本没接。缺就缺着, 不装作有。
  const ctxBits = [];
  if (ctx.debt_ratio !== undefined) ctxBits.push(`负债率 ${(Number(ctx.debt_ratio) * 100).toFixed(0)}%`);
  if (ctx.liquidity_need) ctxBits.push(`流动性 ${LIQUIDITY_LABEL[ctx.liquidity_need] || ctx.liquidity_need}`);
  if (ctx.behavior_risk_tilt !== undefined && Number(ctx.behavior_risk_tilt) !== 0) {
    ctxBits.push(`行为倾斜 ${Number(ctx.behavior_risk_tilt).toFixed(2)}`);
  }

  // 投票表: 一行一票, 五列对齐.
  // 四个维度(来源/分数条/分数/权重/备注)原本占两行, 压成一行后
  // 三票从 131px 降到 ~60px。备注放最后一列, 空间不够就换行,
  // 但仍属于本行 —— 视觉上不会误认为属于下一票。
  const voteRows = votes.map(v => {
    const w = Number(v.weight) || 0;
    const s = Number(v.score) || 0;
    const pct = Math.max(0, Math.min(100, (s / 4) * 100));   // 分数 0-4 映射
    return `
      <div class="vt-line">
        <span class="vt-src">${esc(labelOf(VOTE_SOURCE_LABEL, v.source))}</span>
        <span class="vt-bar" title="分数 ${s.toFixed(2)} / 4，权重 ${w.toFixed(2)}">
          <i class="vt-fill" style="width:${pct}%"></i>
        </span>
        <span class="vt-num">${s.toFixed(2)}</span>
        <span class="vt-w">${w.toFixed(2)}</span>
        <span class="vt-note">${esc(labelNote(v.note))}</span>
      </div>
    `;
  }).join("");

  const adj = Number(risk.adjustment) || 0;
  const adjCls = adj < 0 ? "down" : (adj > 0 ? "up" : "");

  html += section("风险评估", `
    <div class="risk-hero">
      <div class="rh-level">${esc(lvl)}</div>
      <div class="rh-side">
        <div class="rh-type">${esc(rType || lvl)}</div>
        <div class="rh-sub">最终可投档位上限</div>
      </div>
      <div class="rh-kpi">
        <div class="rh-k"><span>置信度</span><b>${(Number(risk.confidence || 0) * 100).toFixed(0)}%</b></div>
        <div class="rh-k"><span>综合调整</span><b class="${adjCls}">${(adj > 0 ? "+" : "") + adj.toFixed(2)}</b></div>
      </div>
    </div>

    <div class="vt-table">
      <div class="vt-line vt-head">
        <span>来源</span><span>分数 0–4</span><span>分值</span><span>权重</span><span>备注</span>
      </div>
      ${voteRows || '<div class="dt-empty">无投票数据</div>'}
      <div class="vt-base">
        基准：基础分 ${(Number(risk.base_risk_score) || 0).toFixed(2)}
        （${esc(risk.base_risk_level || "—")}）
        <i>·</i> 自述 ${esc(risk.user_declared || "—")}
        <i>·</i> 行为推断 ${esc(risk.behavior_inferred || "—")}
        ${ctxBits.length ? `<br>参考：${esc(ctxBits.join("　·　"))}` : ""}
      </div>
    </div>

    ${risk.needs_review ? `<div class="dt-warn">⚠️ 客户自述偏好高于测评结果 —— 可投上限已按测评档位封顶（<b>不会放宽</b>），建议人工复核或重新测评。</div>` : ""}
  `);

  // ---- 多路召回 ----
  // 原来底部还有个「技术细节」折叠框显示 agent_writes 的键名
  // (matched_products / behavior_boosted) —— 那是智能体间传参用的状态键,
  // 对理财经理没有任何意义, 已移除。
  const boosted = (j.behavior_boosted || []).length > 0;
  html += section("多路召回", `
    <div class="dt-grid">
      <div class="dt-cell"><span class="dt-k">推荐支数</span><span class="dt-v">${j.recommendations.length} 支</span></div>
      <div class="dt-cell"><span class="dt-k">个性化通道</span>
        <span class="dt-v">${boosted ? `<b class="on">已启用</b>（${j.behavior_boosted.length} 项行为加权）` : "未启用"}</span></div>
    </div>
  `);

  // ---- 合规审查 ----
  const blocked = compl.blocked_products || [];
  const flagged = compl.flagged_products || [];
  const approvedN = j.recommendations.length;
  // 合规闸门降级必须显式 —— 与 LLM/客户库那套一致: "闸门没把关"和"闸门说没问题"
  // 在界面上长得一样, 是最不能接受的失败模式 (P1-3)。
  const complDegraded = compl.compliance_degraded
    ? `<div class="dt-bad">合规闸门处于<b>降级</b>状态：${
         esc(compl.degraded_message || compl.degraded_reason || "规则库不可用")
       }</div>`
    : "";

  // 通过/拦截/告警做成三个计数块, 比表格一行一个数字直观
  const gate = (num, label, tone) =>
    `<div class="gate ${tone}"><span class="gate-n">${num}</span><span class="gate-l">${esc(label)}</span></div>`;

  html += section("合规审查", `
    <div class="gate-row">
      ${gate(approvedN, "通过", "ok")}
      ${gate(blocked.length, "拦截", blocked.length ? "bad" : "mute")}
      ${gate(flagged.length, "告警", flagged.length ? "warn" : "mute")}
    </div>
    ${complDegraded}
    ${blocked.length ? `<div class="dt-bad">${
      blocked.map(b => `<div><b>${esc(b.product_id)}</b>　${esc((b.violations || []).join("；"))}</div>`).join("")
    }</div>` : ""}
    ${flagged.length ? `<div class="dt-warn">${
      flagged.map(w => `<div><b>${esc(w.product_id)}</b>　${esc((w.warnings || []).join("；"))}</div>`).join("")
    }</div>` : ""}
  `);

  $("detail-view").innerHTML = html;
}

// 置信度配色: 高绿 / 中黄 / 低红. 统一口径, 避免几处各写一套阈值.
function confTone(v) {
  if (v >= 0.8) return "ok";
  if (v >= 0.6) return "warn";
  return "bad";
}

// 一行进度条: 标签 + 条 + 百分比. 用于置信度这类 0-1 的比率
// 一行进度条: 标签 + 条 + 百分比。用于置信度这类 0-1 的比率。
function meterLine(label, ratio, tone) {
  const pct = Math.max(0, Math.min(100, (Number(ratio) || 0) * 100));
  return `
    <div class="meter">
      <span class="meter-k">${esc(label)}</span>
      <span class="meter-bar"><i class="meter-fill ${tone}" style="width:${pct}%"></i></span>
      <span class="meter-v">${pct.toFixed(0)}%</span>
    </div>`;
}

// aside: 标题行右侧的附加内容 (徽标/说明). 不传则与原来一致。
function section(title, inner, aside) {
  return `<div class="detail-block">
    <div class="detail-title">${esc(title)}${aside || ""}</div>
    ${inner}
  </div>`;
}

// ================================================================== //
// 渲染: 规则库 (v0.10.0 — 骨架固定、参数可编辑、仅管理员可改)
//
//   面板要同时回答两个问题, 且必须让人分得清:
//     1. 此刻**真正在跑**的是哪几条、阈值是多少   → 卡片上的「当前阈值」
//     2. 这些规则是**从哪来的**                   → 顶部来源条
//   混在一起的后果很危险: 管理员在库里改了阈值, 引擎其实在跑代码内置兜底,
//   界面上却一切如常。所以降级必须是醒目横幅, 不能只藏在 title 里。
// ================================================================== //

//: 严重级别中文名 (与后端 severity 取值对齐)
const SEV_LABEL = { block: "拦截", warning: "警告", info: "提示" };

//: 来源条文案 —— 后两种是降级, 用 bad 样式
const RULE_SOURCE_TEXT = {
  mysql: "规则来自数据库（lc_recommend.compliance_rule），保存后立即生效。",
  builtin: "当前为内置规则模式（LC_RULE_SOURCE=builtin）—— 只读，改阈值需先启用数据库规则库。",
  "builtin-fallback": "读数据库失败，正在跑代码内置规则 —— 库里的修改此刻不生效。请检查 MySQL 连接后重启服务。",
  "builtin-empty-guard": "数据库里没有可用规则（空表 / 骨架全部失效），已回落到代码内置规则。",
};

function renderRules(j) {
  state.rules = j.rules || [];
  state.ruleSkeletons = j.skeletons || [];
  state.ruleRuntime = {
    source: j.source || "",
    degraded: !!j.degraded,
    total: j.total || 0,
    enabled: j.enabled || 0,
    editing: !!j.editing,
    invalid: j.invalid || [],
  };
  state.canManageRules = !!j.can_manage_rules;

  // 编辑入口的显隐用后端返回的 can_manage_rules —— 与 require_rule_admin 同一口径,
  // 分开判会出现"按钮亮着但点下去 403"
  const tb = $("rule-toolbar");
  if (tb) tb.hidden = !state.canManageRules;

  const view = $("rules-view");
  if (!view) return;
  const cards = state.rules.map(ruleCardHtml).join("");
  view.innerHTML = ruleBannersHtml()
    + (cards || '<div class="empty">库里没有规则 —— 合规闸门此刻完全不生效</div>');
}

function ruleBannersHtml() {
  const rt = state.ruleRuntime || {};
  const src = String(rt.source || "");
  const out = [];
  const text = RULE_SOURCE_TEXT[src];
  if (rt.degraded) {
    out.push(`<div class="rule-banner bad">⚠️ <b>规则库降级</b>：`
      + esc(text || "库里的规则没能用上，正在跑内置兜底。")
      + `<br>来源标记 <code>${esc(src)}</code> —— 此时在库里做的修改不会生效。</div>`);
  } else if (text) {
    // "能不能编辑"要按**当前账号**说, 不能用 rt.editing —— 后者只表示"规则库接了、
    // 库可用", 与登录人是谁无关。曾经非管理员也被这样提示"可直接编辑", 而它
    // 屏幕上连一个编辑按钮都没有, 属于反向的"文案亮着但点不了"。
    const hint = state.canManageRules
      ? "，可直接编辑"
      : (rt.editing ? "；当前账号只读" : "");
    out.push(`<div class="rule-banner${src === "mysql" ? " ok" : ""}">${esc(text)}`
      + `　当前生效 <b>${esc(rt.enabled)}</b> / ${esc(rt.total)} 条${hint}。</div>`);
  } else if (src) {
    out.push(`<div class="rule-banner">规则来源 <code>${esc(src)}</code>`
      + `　生效 <b>${esc(rt.enabled)}</b> / ${esc(rt.total)} 条</div>`);
  }
  // 全禁用 ≠ 降级: 前者是使用者的显式选择, 后者是系统替使用者做的选择。
  // 但后果一样(推荐不设防), 所以照样要醒目 —— 只是文案要说清是谁的选择。
  if (rt.total > 0 && !rt.enabled) {
    out.push('<div class="rule-banner bad">⚠️ <b>当前生效 0 条规则</b> —— '
      + '适当性校验不会拦截任何产品。这是「全部被禁用」造成的，不是系统降级，但风险更高，请确认是否符合预期。</div>');
  }
  if (rt.invalid && rt.invalid.length) {
    out.push(`<div class="rule-banner warn">⚠️ 有 ${esc(rt.invalid.length)} 条规则的参数不合法，已被跳过：`
      + esc(rt.invalid.slice(0, 5).join("；")) + '</div>');
  }
  return out.join("");
}

function ruleCardHtml(r) {
  const sev = String(r.severity || "").toLowerCase();
  const flags = [];
  if (r.builtin) flags.push('<span class="rule-flag">内置</span>');
  if (!r.enabled) flags.push('<span class="rule-flag warn">已禁用</span>');
  if (!r.recognized) flags.push('<span class="rule-flag bad">骨架已失效</span>');
  if (r.invalid) flags.push('<span class="rule-flag bad">参数不合法</span>');
  if (r.custom_message) flags.push('<span class="rule-flag">自定义文案</span>');

  // 阈值是卡片上最该被一眼看到的东西; 参数坏掉时把它顶掉, 免得显示旧值骗人
  const summary = r.invalid
    ? `<div class="rule-summary bad"><span class="lb">参数无效：</span>${esc(r.invalid)}</div>`
    : `<div class="rule-summary"><span class="lb">当前阈值</span>`
      + `${esc(r.summary || "该骨架没有可调参数")}</div>`;

  const metas = [
    `骨架 <b>${esc(r.skeleton_label || r.skeleton || "—")}</b>`,
    `<span title="规则的依据出处；留空表示内部经验值">依据 <b>${esc(r.source || "内部经验值")}</b></span>`,
  ];
  if (r.updated_by) metas.push(`更新人 <b>${esc(r.updated_by)}</b>`);
  if (r.updated_at) metas.push(`更新于 <b>${esc(r.updated_at)}</b>`);
  if (r.effective_from || r.effective_until) {
    metas.push(`生效 <b>${esc(r.effective_from || "立即")} ~ ${esc(r.effective_until || "长期")}</b>`);
  }
  if (r.message) metas.push(`<span title="触发时展示给经理的文案">触发文案 <b>${esc(r.message)}</b></span>`);

  return `
    <div class="rule-card" data-off="${r.enabled ? "0" : "1"}">
      <div class="rule-card-head">
        <span class="rule-card-title">${esc(r.name || r.rule_id)}</span>
        <span class="rule-card-id">${esc(r.rule_id)}</span>
        ${flags.join("")}
        <span class="rule-card-sev sev-${esc(sev || "info")}">${esc((sev || "info").toUpperCase())} · ${esc(SEV_LABEL[sev] || "—")}</span>
      </div>
      ${r.description ? `<div class="rule-card-desc">${esc(r.description)}</div>` : ""}
      ${summary}
      <div class="rule-meta">${metas.map(m => `<span>${m}</span>`).join("")}</div>
      ${ruleActionsHtml(r)}
    </div>`;
}

function ruleActionsHtml(r) {
  if (!state.canManageRules) return "";
  const id = esc(r.rule_id);
  const btns = [
    `<button class="btn-mini" data-rule-act="edit" data-rule="${id}">✏️ 编辑</button>`,
    `<button class="btn-mini" data-rule-act="toggle" data-rule="${id}" data-on="${r.enabled ? "0" : "1"}">`
      + `${r.enabled ? "🚫 禁用" : "✅ 启用"}</button>`,
  ];
  if (r.recognized) {
    btns.push(`<button class="btn-mini" data-rule-act="reset" data-rule="${id}"`
      + ` title="把参数恢复成骨架默认值（不删除规则）">↩️ 恢复默认</button>`);
  }
  // 内置规则只给"禁用", 不给"删除" —— 后端也会拒(409), 但按钮就不该亮
  btns.push(r.builtin
    ? `<button class="btn-mini" disabled title="内置规则只能禁用，不能删除 —— 防止把合规闸门删空">🔒 内置不可删</button>`
    : `<button class="btn-mini danger" data-rule-act="del" data-rule="${id}">🗑 删除</button>`);
  return `<div class="rule-actions">${btns.join("")}</div>`;
}

// ------------------------------------------------------------------ //
// 规则库写操作
// ------------------------------------------------------------------ //
async function onRuleClick(e) {
  const btn = e.target.closest ? e.target.closest("[data-rule-act]") : null;
  if (!btn) return;
  await onRuleAction(btn.dataset.ruleAct, btn.dataset.rule, btn);
}

async function onRuleAction(act, ruleId, el) {
  if (!state.canManageRules) { toast("只有管理员可以编辑规则"); return; }
  if (act === "edit") {
    const rule = state.rules.find(r => r.rule_id === ruleId) || null;
    if (!rule) { toast("规则不存在，请刷新后重试"); return; }
    openRuleDialog(rule);
    return;
  }
  if (!state.ruleRuntime || !state.ruleRuntime.editing) {
    toast("规则库未启用，无法编辑（LC_RULE_SOURCE=builtin）");
    return;
  }
  const url = `/api/rules/${encodeURIComponent(ruleId)}`;
  try {
    if (act === "toggle") {
      const on = el.dataset.on === "1";
      await ruleRequest(url, "PUT", { enabled: on });
      toast(`已${on ? "启用" : "禁用"} ${ruleId}`);
    } else if (act === "reset") {
      await ruleRequest(`${url}/reset`, "POST", {});
      toast(`已把 ${ruleId} 恢复成默认参数`);
    } else if (act === "del") {
      if (!window.confirm(`确认删除规则「${ruleId}」？\n\n删除后该条判定不再执行，操作会记入审计日志。`)) return;
      await ruleRequest(url, "DELETE", null);
      toast(`已删除 ${ruleId}`);
    } else {
      return;
    }
  } catch (e) {
    // 后端的 400/409/404/503 文案都是可读中文, 直接给使用者看
    toast("操作失败：" + e.message);
    return;
  }
  await refreshRules();
}

async function refreshRules() {
  await loadRules();
  // 运行态里也有一份 rules 摘要(顶栏/诊断用), 一并刷新; loadRuntimeMode 自带异常兜底
  loadRuntimeMode();
}

/** 整库恢复 —— 破坏性操作, 必须先说清"会失去什么"再让人确认. */
async function onResetAllRules() {
  if (!state.canManageRules) { toast("只有管理员可以编辑规则"); return; }
  if (!state.ruleRuntime || !state.ruleRuntime.editing) {
    toast("规则库未启用，无法编辑（LC_RULE_SOURCE=builtin）");
    return;
  }
  const custom = state.rules.filter(r => !r.builtin).length;
  const changed = state.rules.filter(r => r.builtin && r.updated_by).length;
  if (!window.confirm(
    "确认恢复内置默认？\n\n"
    + `· 删除全部自建规则：${custom} 条\n`
    + `· 内置 5 条恢复默认参数与默认开关（其中 ${changed} 条被改过）\n`
    + "\n此操作不可撤销，会记入审计日志。")) return;
  try {
    const j = await ruleRequest("/api/rules/reset", "POST", null);
    // 后端回的是被删/被恢复的**标识列表**(removed / restored), 不是计数
    const removed = Array.isArray(j.removed) ? j.removed.length : custom;
    const restored = Array.isArray(j.restored) ? j.restored.length : 0;
    toast(`已恢复内置默认：删除自建 ${removed} 条，内置 ${restored} 条复位`);
  } catch (e) {
    toast("恢复失败：" + e.message);
    return;
  }
  await refreshRules();
}

/** 规则库请求 —— 只做三件事: 发请求 / 解 JSON / 把后端 detail 变成可读错误. */
async function ruleRequest(url, method, body) {
  const opts = { method, headers: {} };
  if (body !== null && body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await apiFetch(url, opts);
  let j = {};
  try { j = await r.json(); } catch (e) { /* 204 之类的空体 */ }
  if (!r.ok) {
    throw new Error((j && j.detail) || `HTTP ${r.status}`);
  }
  return j;
}

// ------------------------------------------------------------------ //
// 规则编辑弹层
//   设计约束(用户拍定): **参数化编辑** —— 骨架决定"怎么判", 参数决定"阈值多少"。
//   所以表单里骨架对已有规则是只读的, 参数区完全由该骨架的 params_schema 渲染。
// ------------------------------------------------------------------ //
function skelOf(key) {
  return state.ruleSkeletons.find(s => s.key === key) || null;
}

/** 参数规范: 已有规则优先用行上带的 schema, 新增则取骨架清单里的. */
function paramsSchemaFor(rule, skeletonKey) {
  if (rule && Array.isArray(rule.params_schema) && rule.params_schema.length) {
    return rule.params_schema;
  }
  const sk = skelOf(skeletonKey);
  return (sk && sk.params) || [];
}

function openRuleDialog(rule) {
  if (!state.canManageRules) { toast("只有管理员可以编辑规则"); return; }
  if (!state.ruleRuntime || !state.ruleRuntime.editing) {
    toast("规则库未启用，无法编辑（LC_RULE_SOURCE=builtin）");
    return;
  }
  const isNew = !rule;
  if (isNew && !state.ruleSkeletons.length) { toast("骨架清单未加载，请刷新页面"); return; }
  state.ruleEditId = isNew ? null : rule.rule_id;
  const skeletonKey = isNew ? state.ruleSkeletons[0].key : rule.skeleton;

  $("rule-title").textContent = isNew ? "➕ 新增规则" : `✏️ 编辑规则 · ${rule.rule_id}`;
  $("rule-body").innerHTML = ruleFormHtml(isNew, rule, skeletonKey);
  $("rule-foot").innerHTML = `
    <button class="btn-mini" id="btn-rule-cancel" type="button">取消</button>
    <button class="btn-mini btn-primary-mini" id="btn-rule-save" type="button">保存并生效</button>`;
  $("btn-rule-cancel").addEventListener("click", closeRuleDialog);
  $("btn-rule-save").addEventListener("click", submitRuleDialog);

  // 换骨架 → 参数区整块重渲染(有哪些参数是骨架决定的, 不是数据决定的)
  const sel = $("rule-skeleton");
  if (sel) {
    sel.addEventListener("change", () => {
      const schema = paramsSchemaFor(null, sel.value);
      $("rule-params").innerHTML = ruleParamsHtml(schema, defaultsOf(schema));
      const desc = $("rule-skel-desc");
      if (desc) desc.textContent = (skelOf(sel.value) || {}).description || "";
    });
  }
  $("rule-overlay").hidden = false;
  const focus = $("rule-id") || $("rule-name");
  if (focus) focus.focus();
}

function closeRuleDialog() {
  const ov = $("rule-overlay");
  if (ov) ov.hidden = true;
  const body = $("rule-body"), foot = $("rule-foot");
  if (body) body.innerHTML = "";
  if (foot) foot.innerHTML = "";
  state.ruleEditId = null;
}

function defaultsOf(schema) {
  const out = {};
  (schema || []).forEach(p => { out[p.name] = p.default; });
  return out;
}

function ruleFormHtml(isNew, rule, skeletonKey) {
  const r = rule || {};
  const sk = skelOf(skeletonKey);
  const schema = paramsSchemaFor(rule, skeletonKey);
  const sev = String(r.severity || (sk && sk.default_severity) || "warning").toLowerCase();
  const sevOpts = ["block", "warning", "info"].map(v =>
    `<option value="${v}"${v === sev ? " selected" : ""}>${v} · ${esc(SEV_LABEL[v] || "")}</option>`
  ).join("");

  const skField = isNew
    ? `<div class="rule-field">
         <label for="rule-skeleton">判定骨架 *</label>
         <select id="rule-skeleton" class="input">${state.ruleSkeletons.map(s =>
           `<option value="${esc(s.key)}"${s.key === skeletonKey ? " selected" : ""}>${esc(s.label)}（${esc(s.key)}）</option>`
         ).join("")}</select>
         <span class="hint">骨架是系统预置的判定逻辑，不能自造条件表达式</span>
       </div>`
    : `<div class="rule-field">
         <label>判定骨架</label>
         <div class="rule-locked">${esc(r.skeleton_label || r.skeleton)}`
      + `<br><span class="hint">${esc(r.skeleton)} — 骨架不可更改，改它等于换一条判定逻辑</span></div>
       </div>`;

  const idField = isNew
    ? `<div class="rule-field">
         <label for="rule-id">规则标识 *</label>
         <input id="rule-id" class="input" type="text" autocomplete="off"
                maxlength="48" placeholder="如 HIGH_RISK_NO_EQUITY" />
         <span class="hint">大写字母、数字与下划线，2~48 位，保存后不可修改</span>
       </div>`
    : `<div class="rule-field">
         <label>规则标识</label>
         <div class="rule-locked">${esc(r.rule_id)}`
      + `<br><span class="hint">标识创建后不可更改（审计与推荐日志按它关联）</span></div>
       </div>`;

  const msgSample = r.message || (sk ? sk.message_template : "");

  return `
    <div class="rule-locked" style="margin-bottom:12px;">
      <b>判定逻辑：</b><span id="rule-skel-desc">${esc(sk ? sk.description : "该骨架已不存在于代码中，本条规则不会被执行")}</span>
      <br><span class="hint">逻辑写在代码里（白名单），本表单只改下面这些参数值。</span>
    </div>
    <div class="rule-form-grid">
      ${skField}
      ${idField}
      <div class="rule-field">
        <label for="rule-name">规则名称 *</label>
        <input id="rule-name" class="input" type="text" maxlength="64"
               value="${esc(r.name || (sk ? sk.label : ""))}" />
      </div>
      <div class="rule-field">
        <label for="rule-severity">严重级别</label>
        <select id="rule-severity" class="input">${sevOpts}</select>
        <span class="hint">block=直接拦截；warning=提示；info=仅记录</span>
      </div>
      <div class="rule-field full">
        <label for="rule-desc">一句话说明</label>
        <input id="rule-desc" class="input" type="text" maxlength="255"
               value="${esc(r.description || "")}" />
      </div>
      <div class="rule-field">
        <label for="rule-source">依据出处</label>
        <input id="rule-source" class="input" type="text" maxlength="128"
               value="${esc(r.source || "")}" placeholder="如：投资者适当性管理相关要求" />
        <span class="hint">留空 = 内部经验值（不编造监管条款）</span>
      </div>
      <div class="rule-field">
        <label for="rule-sort">展示顺序</label>
        <input id="rule-sort" class="input" type="number" step="1" min="0" max="9999"
               value="${esc(r.sort_order == null ? 100 : r.sort_order)}" />
        <span class="hint">0~9999，越小越靠前</span>
      </div>
    </div>

    <div class="rule-section-title">⚙️ 判定参数（本骨架只有这些值可调）</div>
    <div class="rule-form-grid" id="rule-params">${ruleParamsHtml(schema, r.params || {})}</div>

    <div class="rule-section-title">🎛 生效窗口与文案</div>
    <div class="rule-form-grid">
      <div class="rule-field">
        <label for="rule-from">生效起</label>
        <input id="rule-from" class="input" type="datetime-local" value="${esc(toLocalInput(r.effective_from))}" />
        <span class="hint">留空 = 立即生效</span>
      </div>
      <div class="rule-field">
        <label for="rule-until">生效止</label>
        <input id="rule-until" class="input" type="datetime-local" value="${esc(toLocalInput(r.effective_until))}" />
        <span class="hint">留空 = 长期有效</span>
      </div>
      <div class="rule-field full">
        <label for="rule-msg">违规提示文案</label>
        <input id="rule-msg" class="input" type="text" maxlength="255"
               value="${esc(r.custom_message ? (r.error_message || "") : "")}"
               placeholder="留空 = 按上面的参数自动生成" />
        <span class="hint">留空时按骨架模板渲染，当前会生成：${esc(msgSample || "—")}</span>
      </div>
      <div class="rule-field full">
        <label class="rule-check">
          <input type="checkbox" id="rule-enabled" ${r.enabled === false ? "" : "checked"} />
          启用本条规则（禁用后不参与适当性校验）
        </label>
      </div>
    </div>
    <div class="rule-err" id="rule-form-err" hidden></div>`;
}

/** 参数区 —— 完全由 params_schema 驱动, 三种 kind 分别渲染. */
function ruleParamsHtml(schema, values) {
  if (!schema || !schema.length) {
    return '<div class="rule-field full"><span class="hint">该骨架没有可调参数（判定逻辑本身已足够）。</span></div>';
  }
  const vals = values || {};
  return schema.map(p => {
    const raw = Object.prototype.hasOwnProperty.call(vals, p.name) ? vals[p.name] : p.default;
    const range = (p.min != null || p.max != null)
      ? `范围 ${p.min != null ? p.min : "-∞"} ~ ${p.max != null ? p.max : "+∞"}${p.unit || ""}`
      : "";
    const hint = [p.help, range].filter(Boolean).join(" ｜ ");
    let input;
    if (p.kind === "ratio") {
      // 库里的比例是 0~1(默认 0.3), 但让人填 0.3 极易填成 30 或 3 ——
      // 界面一律按百分比展示与收集, 提交时再折回 0~1
      const pct = raw == null || raw === "" ? "" : Number(raw) * 100;
      input = `<input class="input" type="number" step="1" data-param="${esc(p.name)}" data-kind="ratio"
                 value="${esc(pct === "" ? "" : round1(pct))}"`
        + `${p.min != null ? ` min="${esc(round1(p.min * 100))}"` : ""}`
        + `${p.max != null ? ` max="${esc(round1(p.max * 100))}"` : ""} />`;
    } else if (p.kind === "int") {
      input = `<input class="input" type="number" step="1" data-param="${esc(p.name)}" data-kind="int"
                 value="${esc(raw == null ? "" : raw)}"`
        + `${p.min != null ? ` min="${esc(p.min)}"` : ""}`
        + `${p.max != null ? ` max="${esc(p.max)}"` : ""} />`;
    } else if (p.kind === "str_list") {
      const text = Array.isArray(raw) ? raw.join("、") : (raw == null ? "" : String(raw));
      input = `<textarea class="input" rows="2" data-param="${esc(p.name)}" data-kind="str_list"
                 placeholder="多项用「、」或逗号分隔">${esc(text)}</textarea>`;
    } else {
      // 后端拒绝了未知 kind, 前端也别假装支持 —— 直说一句, 别渲染个空框让人以为能填
      input = `<input class="input" type="text" data-param="${esc(p.name)}" data-kind="${esc(p.kind)}"
                 value="${esc(raw == null ? "" : raw)}" />`;
    }
    return `<div class="rule-field">
      <label>${esc(p.label || p.name)} <span class="hint">${esc(p.name)}</span></label>
      ${input}
      ${hint ? `<span class="hint">${esc(hint)}</span>` : ""}
    </div>`;
  }).join("");
}

function round1(n) {
  return Math.round(Number(n) * 10) / 10;
}

/** 库里存的是 "YYYY-MM-DD HH:MM:SS", datetime-local 要 "YYYY-MM-DDTHH:MM". */
function toLocalInput(v) {
  const s = String(v || "").trim();
  if (!s) return "";
  const t = s.replace(" ", "T");
  return t.length >= 16 ? t.slice(0, 16) : t;
}

async function submitRuleDialog() {
  const errBox = $("rule-form-err");
  const showErr = (m) => {
    if (!errBox) { toast(m); return; }
    errBox.textContent = m;
    errBox.hidden = false;
    errBox.scrollIntoView({ block: "nearest" });
  };
  if (errBox) errBox.hidden = true;

  const isNew = state.ruleEditId === null;
  const payload = {
    name: ($("rule-name") || {}).value || "",
    description: ($("rule-desc") || {}).value || "",
    severity: ($("rule-severity") || {}).value || "warning",
    source: ($("rule-source") || {}).value || "",
    sort_order: ($("rule-sort") || {}).value,
    effective_from: (($("rule-from") || {}).value || "").trim(),
    effective_until: (($("rule-until") || {}).value || "").trim(),
    error_message: ($("rule-msg") || {}).value || "",
    enabled: !!($("rule-enabled") || {}).checked,
    params: collectRuleParams(),
  };
  if (isNew) {
    payload.rule_id = ($("rule-id") || {}).value || "";
    payload.skeleton = ($("rule-skeleton") || {}).value || "";
    if (!payload.rule_id.trim()) { showErr("请填写规则标识（如 HIGH_RISK_NO_EQUITY）"); return; }
    if (!payload.skeleton) { showErr("请选择判定骨架"); return; }
  }
  if (!String(payload.name).trim()) { showErr("请填写规则名称"); return; }

  const btn = $("btn-rule-save");
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  try {
    if (isNew) {
      await ruleRequest("/api/rules", "POST", payload);
      toast(`已新增规则 ${payload.rule_id}`);
    } else {
      await ruleRequest(`/api/rules/${encodeURIComponent(state.ruleEditId)}`, "PUT", payload);
      toast(`已保存 ${state.ruleEditId}`);
    }
  } catch (e) {
    // 参数错(400)/重名(409)/库不可用(503) 都会走到这里, 后端 detail 是中文,
    // 就显示在表单里 —— 弹个 toast 就消失, 编辑者来不及知道该改哪一项
    if (btn) { btn.disabled = false; btn.textContent = "保存并生效"; }
    showErr(e.message);
    return;
  }
  closeRuleDialog();
  await refreshRules();
}

/** 从参数区收集 → 提交载荷 (比例折回 0~1, 词表切回数组). */
function collectRuleParams() {
  const out = {};
  qsa("#rule-params [data-param]").forEach(el => {
    const name = el.dataset.param;
    const kind = el.dataset.kind;
    const raw = el.value;
    if (kind === "ratio") {
      if (String(raw).trim() === "") return;       // 留空 = 用骨架默认值(后端行为)
      out[name] = Number(raw) / 100;
    } else if (kind === "int") {
      if (String(raw).trim() === "") return;
      out[name] = Number(raw);
    } else {
      // 「、」和中文逗号都要切 —— 用户按中文习惯输入
      const items = String(raw || "").split(/[、,，\n]/).map(s => s.trim()).filter(Boolean);
      out[name] = items;
    }
  });
  return out;
}

// ================================================================== //
// 产品历史收益走势 (折线图, 纯 canvas 绘制, 无外部依赖)
// ================================================================== //
async function loadPerformance(productId, force = false) {
  const canvas = $("perf-canvas");
  if (!canvas) return;
  const key = `${productId}:${state.perfMonths}`;
  $("perf-loading").hidden = false;
  try {
    let data = state.perfCache[key];
    if (!data || force) {
      const r = await apiFetch(`/api/products/${productId}/performance?months=${state.perfMonths}`);
      if (!r.ok) throw new Error(await r.text());
      data = await r.json();
      state.perfCache[key] = data;
    }
    renderPerformance(data);
  } catch (e) {
    console.error("loadPerformance failed", e);
    $("perf-legend").innerHTML = "";
    $("perf-stats").innerHTML = "";
    $("perf-note").textContent = "收益走势加载失败: " + e.message;
  } finally {
    $("perf-loading").hidden = true;
  }
}

function renderPerformance(d) {
  const pts = d.points || [];
  const bench = d.benchmark || null;
  const bpts = (bench && bench.points) || [];
  const s = d.summary || {};

  // 档案里没有这只产品的收益记录 → 不编造曲线
  if (!d.has_data || !pts.length) {
    drawEmptyPerfChart();
    $("perf-legend").innerHTML = "";
    $("perf-stats").innerHTML = "";
    $("perf-note").textContent = (d.meta && d.meta.note) || "该产品暂无收益记录";
    return;
  }

  drawPerfChart(pts, bpts);

  $("perf-legend").innerHTML = `
    <span class="pl-item"><i class="pl-line product"></i>${esc(d.name || d.product_id)} 累计收益</span>
    ${bench ? `<span class="pl-item"><i class="pl-line benchmark"></i>${esc(bench.name)}（同类基准）</span>` : ""}
    <span class="pl-item muted">区间 ${esc(d.period_start)} ~ ${esc(d.period_end)}</span>
  `;

  const periodCls = (s.period_return || 0) >= 0 ? "up" : "down";
  $("perf-stats").innerHTML = `
    <div class="perf-stat"><span class="label">区间累计收益</span>
      <span class="value ${periodCls}">${pct(s.period_return, 2, true)}</span></div>
    <div class="perf-stat"><span class="label">区间最大回撤</span>
      <span class="value">${s.period_drawdown != null ? "-" + pct(s.period_drawdown) : "—"}</span></div>
    <div class="perf-stat"><span class="label">档案近1年年化</span>
      <span class="value">${pct(s.annualized_return_1y, 2, true)}</span></div>
    <div class="perf-stat"><span class="label">近1年区间胜率</span>
      <span class="value">${pct(s.win_rate_1y, 1)}</span></div>
    <div class="perf-stat"><span class="label">最新净值</span>
      <span class="value">${s.latest_nav != null ? s.latest_nav.toFixed(4) : "—"}</span></div>
    <div class="perf-stat"><span class="label">净值日期</span>
      <span class="value">${esc(s.nav_date || "—")}</span></div>
  `;

  $("perf-note").textContent = (d.meta && d.meta.note) || "";
  qsa(".perf-range-btn").forEach(b =>
    b.classList.toggle("active", parseInt(b.dataset.months, 10) === d.months));
}

function drawEmptyPerfChart() {
  const canvas = $("perf-canvas");
  if (!canvas) return;
  const wrap = canvas.parentElement;
  const cssW = Math.max(240, wrap.clientWidth || 300);
  const cssH = 170;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = cssW * dpr;
  canvas.height = cssH * dpr;
  canvas.style.width = "100%";
  canvas.style.height = cssH + "px";
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);
  ctx.fillStyle = "#f8fafc";
  ctx.fillRect(0, 0, cssW, cssH);
  ctx.fillStyle = "#94a3b8";
  ctx.font = "12px -apple-system, sans-serif";
  ctx.textAlign = "center";
  ctx.fillText("暂无收益记录", cssW / 2, cssH / 2);
}

function drawPerfChart(points, benchPoints) {
  const canvas = $("perf-canvas");
  if (!canvas || !points.length) return;
  const wrap = canvas.parentElement;
  const cssW = Math.max(240, wrap.clientWidth || 300);
  const cssH = 170;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = cssW * dpr;
  canvas.height = cssH * dpr;
  canvas.style.width = "100%";
  canvas.style.height = cssH + "px";
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);

  const padL = 46, padR = 12, padT = 16, padB = 20;
  const plotW = cssW - padL - padR;
  const plotH = cssH - padT - padB;

  const prodVals = points.map(p => p.cum_return);
  const benchVals = benchPoints.map(p => p.cum_return);
  let min = Math.min(...prodVals.concat(benchVals, [0]));
  let max = Math.max(...prodVals.concat(benchVals, [0]));
  const span = (max - min) || 0.02;
  min -= span * 0.10; max += span * 0.10;

  const X = (i) => padL + (i / (points.length - 1 || 1)) * plotW;
  const Y = (v) => padT + (1 - (v - min) / (max - min)) * plotH;

  // 网格 + y 轴刻度
  ctx.strokeStyle = "#e2e8f0";
  ctx.lineWidth = 1;
  ctx.font = "10px -apple-system, sans-serif";
  ctx.fillStyle = "#94a3b8";
  ctx.textAlign = "right";
  for (let k = 0; k <= 4; k++) {
    const v = min + (max - min) * (k / 4);
    const y = Math.round(Y(v)) + 0.5;
    ctx.beginPath();
    ctx.moveTo(padL, y);
    ctx.lineTo(padL + plotW, y);
    ctx.stroke();
    ctx.fillText(`${(v * 100).toFixed(1)}%`, padL - 6, y + 3);
  }

  // 零轴
  if (min < 0 && max > 0) {
    ctx.strokeStyle = "#cbd5e1";
    ctx.setLineDash([3, 3]);
    const y0 = Math.round(Y(0)) + 0.5;
    ctx.beginPath();
    ctx.moveTo(padL, y0);
    ctx.lineTo(padL + plotW, y0);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  // 基准线 (虚线灰)
  if (benchPoints.length > 1) {
    ctx.strokeStyle = COLOR.benchmark;
    ctx.lineWidth = 1.2;
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    benchPoints.forEach((p, i) => {
      const x = padL + (i / (benchPoints.length - 1)) * plotW;
      const y = Y(p.cum_return);
      i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.setLineDash([]);
  }

  // 产品曲线 (实线 + 面积)
  const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
  grad.addColorStop(0, "rgba(79,70,229,0.18)");
  grad.addColorStop(1, "rgba(79,70,229,0)");
  ctx.beginPath();
  points.forEach((p, i) => {
    const x = X(i), y = Y(p.cum_return);
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
  });
  const lastX = X(points.length - 1);
  ctx.lineTo(lastX, padT + plotH);
  ctx.lineTo(padL, padT + plotH);
  ctx.closePath();
  ctx.fillStyle = grad;
  ctx.fill();

  ctx.beginPath();
  points.forEach((p, i) => {
    const x = X(i), y = Y(p.cum_return);
    i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
  });
  ctx.strokeStyle = COLOR.perf;
  ctx.lineWidth = 1.8;
  ctx.lineJoin = "round";
  ctx.stroke();

  // 末点标记
  const lastY = Y(prodVals[prodVals.length - 1]);
  ctx.beginPath();
  ctx.arc(lastX, lastY, 3, 0, Math.PI * 2);
  ctx.fillStyle = COLOR.perf;
  ctx.fill();

  // 首尾日期
  ctx.fillStyle = "#94a3b8";
  ctx.font = "10px -apple-system, sans-serif";
  ctx.textAlign = "left";
  ctx.fillText(points[0].date, padL, cssH - 5);
  ctx.textAlign = "right";
  ctx.fillText(points[points.length - 1].date, cssW - padR, cssH - 5);

  // 左上角区间收益标注
  const end = prodVals[prodVals.length - 1] || 0;
  ctx.textAlign = "left";
  ctx.font = "600 11px -apple-system, sans-serif";
  ctx.fillStyle = end >= 0 ? COLOR.up : COLOR.down;
  ctx.fillText(`${end >= 0 ? "+" : ""}${(end * 100).toFixed(2)}%`, padL + 4, padT - 4);
}

// ================================================================== //
// 产品解释器 (面向产品经理)
// ================================================================== //
async function onProductExplain(productId) {
  try {
    // 同步高亮右栏产品库中的对应行
    qsa(".prod-row").forEach(x => x.classList.toggle("active", x.dataset.pid === productId));
    state.explainProductId = productId;
    state.perfProductId = productId;
    const r = await apiFetch("/api/explain", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        user_id: state.currentUser || "",     // 未选客户也可解释产品 (产品经理视角)
        user_query: $("query-input").value,
        product_id: productId,
      }),
    });
    if (!r.ok) throw new Error(await r.text());
    const j = await r.json();
    renderExplain(j);
    loadPerformance(productId);       // 并行加载历史收益走势
    loadPeers(productId);             // 并行加载同类对比
  } catch (e) {
    toast("解释失败: " + e.message);
  }
}

// 收益的展示口径 —— 后端的 display_period 是 m12/ytd/since 这类机器值。
// 为什么必须显示: 147 只产品里没有一只带"近1年"原始字段, 全部按优先级派生,
// 其中有 40 只连 m12 都没有 —— 那个位置实际是"今年以来"或"成立以来"。
// 不写口径就等于把不同周期的数字并排放在一起比 (P1-1)。
const PERIOD_LABEL = {
  m12: "近1年", ytd: "今年以来", since: "成立以来",
  m6: "近半年", m1: "近1月", m3: "近3月", current: "本期",
};
function periodLabel(k) { return PERIOD_LABEL[k] || ""; }

function pct(v, digits = 2, signed = false) {
  if (v == null || isNaN(v)) return "—";
  const s = (v * 100).toFixed(digits);
  return (signed && v > 0 ? "+" : "") + s + "%";
}

function renderExplain(j) {
  $("explain-empty").hidden = true;
  $("explain-view").hidden = false;
  const p = j.product;
  const alloc = p.asset_allocation || {};
  const returns = p.returns || {};
  const drawdowns = p.drawdowns || {};
  const wins = p.win_rates || {};

  // ---- 头部 ---- //
  $("exp-name").textContent = p.name || p.product_id;
  $("exp-meta").innerHTML = `
    <span class="exp-code">${esc(p.product_id)}</span>
    <span>· ${esc(p.product_type_label || PRODUCT_TYPE_LABEL[p.product_type] || p.product_type || "—")}</span>
    <span>· ${esc(p.open_type || "—")}${p.min_hold_label && p.min_hold_label !== "1天" ? " · " + esc(p.min_hold_label) : ""}</span>
  `;
  const tags = [];
  (p.tags || []).forEach(t => tags.push(`<span class="cc-tag">${esc(t)}</span>`));
  if (p.series && p.series !== p.name) tags.push(`<span class="cc-tag muted">系列 ${esc(p.series)}</span>`);
  $("exp-tags").innerHTML = `
    <span class="rec-risk" data-rl="${esc(p.risk_level || "")}">${esc(RISK_LEVEL_LABEL[p.risk_level] || p.risk_level || "")}</span>
    ${tags.join("")}
  `;
  $("exp-source").textContent = p.data_date ? `数据日期 ${p.data_date}` : "";

  // ---- 1. 基本要素 ---- //
  const yearsHeld = p.inception_date ? yearsSince(p.inception_date) : null;
  $("exp-basics").innerHTML = kvGrid([
    ["产品代码", p.product_id],
    ["母代码", p.parent_code && p.parent_code !== p.product_id ? p.parent_code : "—"],
    ["成立日期", p.inception_date || "—"],
    ["存续时长", yearsHeld != null ? `${yearsHeld} 年` : "—"],
    ["发行机构", p.issuer || "—"],
    ["销售渠道", (p.sale_channels || []).join(" / ") || "—"],
    ["开放方式", p.open_type || "—"],
    ["最短持有期", p.min_hold_label || (p.min_hold_days != null ? `${p.min_hold_days} 天` : "—")],
    ["下次开放期", p.next_open_start
        ? `${p.next_open_start}${p.next_open_end && p.next_open_end !== p.next_open_start ? " ~ " + p.next_open_end : ""}`
        : (p.open_type === "每日开放" ? "每日可申赎" : "以公告为准")],
    ["流动性", liquidityText(p.liquidity)],
    ["起投金额", p.min_investment != null ? `${p.min_investment} 元` : "—"],
    ["保本属性", p.is_principal_guaranteed ? "✓ 保本" : "✗ 非保本（净值型）"],
    ["最新净值", p.latest_nav != null ? `${p.latest_nav.toFixed(4)}${p.nav_date ? ` (${p.nav_date})` : ""}` : "—"],
  ]);

  // ---- 2. 业绩比较基准 ---- //
  // 展示口径: 是什么(形态/数值) → 怎么构成(加权分项) → 有没有跑赢(超额收益)
  renderBenchmark(j.benchmark_detail);

  // ---- 3. 关键业绩快照 ---- //
  const ret1y = returns.m12;
  const dd1y = drawdowns.m12;
  const wr1y = wins.m12;
  $("exp-stats").innerHTML = `
    <div class="exp-stat-grid">
      ${statTile("近1年年化收益", pct(ret1y, 2, true),
                 ret1y != null ? (ret1y >= 0 ? "up" : "down") : "")}
      ${statTile("近1年最大回撤", dd1y != null ? "-" + pct(dd1y) : "—", "")}
      ${statTile("近1年区间胜率", wr1y != null ? pct(wr1y, 1) : "—", "")}
      ${statTile("回撤修复天数", p.recovery_days != null ? `${p.recovery_days} 天` : "—", "")}
    </div>
    <div class="exp-stat-row" style="margin-top:6px;">
      <span class="label">本期年化 / 成立以来年化</span>
      <span class="value">${pct(returns.current, 2, true)} / ${pct(returns.since, 2, true)}</span>
    </div>
  `;

  // ---- 4. 多周期业绩归因 ---- //
  const rows = PERIOD_COLS.map(c => {
    const r = returns[c.key], d = drawdowns[c.key], w = wins[c.key];
    const cls = r == null ? "" : (r >= 0 ? "up" : "down");
    return `
      <tr>
        <td class="pc-period">${c.label}</td>
        <td class="pc-ret ${cls}">${pct(r, 2, true)}</td>
        <td class="pc-bar">${retBar(r)}</td>
        <td class="pc-dd">${d != null ? "-" + pct(d, 2) : "—"}</td>
        <td class="pc-wr">${winBar(w)}</td>
      </tr>`;
  }).join("");
  $("exp-periods").innerHTML = `
    <table class="period-table">
      <thead><tr>
        <th>周期</th><th>年化收益</th><th></th><th>最大回撤</th><th>区间胜率</th>
      </tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <div class="perf-note" style="margin-top:6px;">
      收益为**年化**口径（成立以来/今年以来按实际区间年化）；回撤为该区间最大回撤；
      胜率为区间内正收益交易日占比。
    </div>
  `;

  // ---- 5. 资产配置 ---- //
  const eqCm = alloc.equity_commodity;
  const ea = alloc.equity, cm = alloc.commodity;
  if (eqCm != null) {
    const bondCash = Math.max(0, 1 - eqCm);
    $("exp-allocation").innerHTML = `
      <div class="alloc-bar">
        <span class="ab-seg ab-fixed" style="width:${(bondCash * 100).toFixed(1)}%"
              title="固收 + 现金 ${pct(bondCash, 1)}"></span>
        <span class="ab-seg ab-equity" style="width:${(eqCm * 100).toFixed(1)}%"
              title="权益 + 商品 ${pct(eqCm, 1)}"></span>
      </div>
      <div class="alloc-legend">
        <span class="al-item"><i class="al-dot ab-fixed"></i>固收 + 现金 <b>${pct(bondCash, 1)}</b></span>
        <span class="al-item"><i class="al-dot ab-equity"></i>权益 + 商品 <b>${pct(eqCm, 1)}</b></span>
      </div>
      <div class="alloc-breakdown">
        <span>其中 权益类 ${pct(ea, 1)}</span>
        <span>·</span>
        <span>商品类 ${pct(cm, 1)}</span>
      </div>
      <div class="perf-note" style="margin-top:4px;">
        分类口径：权益类与商品类资产合计占比决定了产品分类
        （&lt;20% 固定收益类 / ≥20% 混合类 / ≥80% 权益类）。
      </div>
    `;
  } else {
    $("exp-allocation").innerHTML = '<div class="empty">产品档案未提供资产配置</div>';
  }

  // ---- 6. 选品维度 ---- //
  const concepts = j.related_concepts || [];
  $("exp-concepts").innerHTML = concepts.length
    ? `<div>${concepts.map(c => `
        <div class="concept-row">
          <span>${esc(c.concept)}</span>
          <span class="confidence-bar">
            <span class="cb-fill" style="width:${(c.confidence * 100).toFixed(0)}%"></span>
            <span class="cb-label">${(c.confidence * 100).toFixed(0)}%</span>
          </span>
        </div>`).join("")}</div>`
    : '<div class="empty">未找到关联概念</div>';

  // ---- 7. 适当性校验 ---- //
  $("exp-risk-meta").textContent = j.assessed_risk_level
    ? `按 ${j.assessed_risk_level} 客户校验` : "";
  const rules = j.rule_evaluation || [];
  $("exp-rules").innerHTML = rules.length
    ? rules.map(r => `
        <div class="rule-row rule-${r.passed ? 'pass' : 'fail'}">
          <span>${r.passed ? "✓" : "✗"}</span>
          <span class="rr-name">${esc(r.name)}</span>
          <span class="rr-msg">${esc(r.message || "")}</span>
          <span class="rr-sev sev-${esc(r.severity)}">${esc(r.severity)}</span>
        </div>`).join("")
    : '<div class="empty">该产品未触发规则</div>';
}

function kvGrid(pairs) {
  // 键是本文件里的静态中文标签, 值全部来自产品档案 (Excel / 上游接口) —— 两侧都转义。
  return pairs.map(([k, v]) => `
    <div class="kv-cell"><span class="k">${esc(k)}</span><span class="v">${esc(v ?? "—")}</span></div>
  `).join("");
}

function statTile(label, value, cls) {
  return `<div class="exp-stat">
    <div class="exp-stat-label">${esc(label)}</div>
    <div class="exp-stat-value ${cls || ""}">${esc(value)}</div>
  </div>`;
}

function yearsSince(dateStr) {
  const d = new Date(dateStr);
  if (isNaN(d.getTime())) return null;
  const days = (Date.now() - d.getTime()) / 86400000;
  return (days / 365).toFixed(1);
}

function liquidityText(code) {
  if (!code) return "—";
  const s = String(code);
  if (s === "T0") return "T0 每日开放";
  if (/^T\d+$/.test(s)) return `T${s.slice(1)} 最短持有 ${s.slice(1)} 天`;
  if (/^OD\d+$/.test(s)) return `定期开放 ${s.slice(2)} 个月`;
  if (/^CY\d+$/.test(s)) return `投资周期 ${s.slice(2)} 个月`;
  return s;
}

// 多周期收益的小条形 — 以 ±20% 年化为满格
function retBar(ret) {
  if (ret == null) return "";
  const w = Math.min(1, Math.abs(ret) / 0.20) * 50;
  const cls = ret >= 0 ? "up" : "down";
  return `<span class="rb-wrap"><span class="rb-mid"></span>` +
         `<span class="rb ${cls}" style="${ret >= 0 ? "left:50%" : `right:50%`};width:${w}%"></span></span>`;
}

function winBar(w) {
  if (w == null) return "—";
  return `<span class="wr-wrap"><span class="wr-fill" style="width:${(w * 100).toFixed(0)}%"></span></span>
          <span class="wr-val">${pct(w, 1)}</span>`;
}

function benchGauge(range, actual, label = "近1年") {
  if (range.lower == null || range.upper == null) return "";
  const lo = range.lower, hi = range.upper;
  const span = (hi - lo) || 0.01;
  const clamp = (v) => Math.max(0, Math.min(1, (v - lo) / span));
  const pos = actual != null ? clamp(actual) : null;
  return `<div class="bench-gauge">
    <span class="bg-track"></span>
    <span class="bg-band" style="left:0;width:100%"></span>
    ${pos != null ? `<span class="bg-marker" style="left:${(pos * 100).toFixed(1)}%"
        title="${label}年化 ${pct(actual, 2, true)}"></span>` : ""}
    <span class="bg-tick lo">${pct(lo, 1)}</span>
    <span class="bg-tick hi">${pct(hi, 1)}</span>
  </div>`;
}

// ================================================================== //
// 业绩比较基准 — 结构化解释 (来自后端 benchmark_detail)
//   形态标签 / 基准数值 / 加权分项 / 大白话说明 / 是否跑赢
// ================================================================== //
const BENCH_VERDICT_CLASS = {
  outperform:  "up",
  underperform: "down",
  in_line:      "flat",
  in_range:     "flat",
  above_range:  "up",
  below_range:  "down",
};

function renderBenchmark(bd) {
  const box = $("exp-benchmark");
  const kindEl = $("exp-bench-kind");

  if (!bd) {
    kindEl.textContent = "";
    box.innerHTML = '<div class="empty">基准信息不可用</div>';
    return;
  }
  kindEl.textContent = bd.kind_label || "";

  // ---- 档案未提供基准: 明确说清楚, 不给任何暗示性数字 ---- //
  if (!bd.has_benchmark) {
    box.innerHTML = `
      <div class="bench-missing">
        <span class="bm-icon">⚠️</span>
        <div class="bm-body">
          <div class="bm-title">产品档案未提供业绩比较基准</div>
          <div class="bm-desc">${esc(bd.explanation || "")}</div>
        </div>
      </div>`;
    return;
  }

  // ---- 基准主体 (可折算成数值的形态) ---- //
  let main = "";
  if (bd.kind === "fixed" && bd.value != null) {
    main = `<div class="bench-value">${pct(bd.value, 2)}
              <span class="bv-unit">年化 · 达标线</span></div>`;
  } else if (bd.kind === "range" && bd.range) {
    const cmp = bd.comparison;
    main = `<div class="bench-value">${pct(bd.range.lower, 2)}
              <span class="bv-sep">~</span>${pct(bd.range.upper, 2)}
              <span class="bv-unit">年化 · 达标区间</span></div>
            ${cmp ? benchGauge(bd.range, cmp.product_return, cmp.period_label) : ""}`;
  }

  // ---- 加权组合分项 ---- //
  const comps = bd.components || [];
  const compHtml = comps.length
    ? `<div class="bench-comps">
         ${comps.map(c => {
            if (c.weight != null) {
              return `<span class="bc-item"><b>${pct(c.weight, 0)}</b>
                        <span class="bc-name">${esc(c.name || "—")}</span></span>`;
            }
            if (c.annualized != null) {
              return `<span class="bc-item addon"><b>+${pct(c.annualized, 2)}</b>
                        <span class="bc-name">固定加点</span></span>`;
            }
            return `<span class="bc-item plain"><span class="bc-name">${esc(c.name || "—")}</span></span>`;
          }).join("")}
       </div>`
    : "";

  // ---- 对比结论 (只在基准可折算时才有) ---- //
  const cmp = bd.comparison;
  const cmpHtml = cmp ? `
    <div class="bench-compare">
      <div class="bcmp-row">
        <span class="bcmp-label">${esc(cmp.period_label)}年化收益</span>
        <span class="bcmp-val ${cmp.product_return >= 0 ? "up" : "down"}">
          ${pct(cmp.product_return, 2, true)}</span>
      </div>
      <div class="bcmp-row">
        <span class="bcmp-label">业绩比较基准</span>
        <span class="bcmp-val">${pct(cmp.benchmark_value, 2)}</span>
      </div>
      <div class="bcmp-verdict ${BENCH_VERDICT_CLASS[cmp.verdict] || ""}">
        ${esc(cmp.verdict_text)}</div>
    </div>` : "";

  box.innerHTML = `
    ${main}
    ${bd.raw ? `<div class="bench-raw"><span class="br-label">合同约定</span>
                  <span class="br-text">${esc(bd.raw)}</span></div>` : ""}
    ${compHtml}
    <div class="bench-explain">${esc(bd.explanation)}</div>
    ${cmpHtml}
  `;
}

// ================================================================== //
// 同类对比 — 同分类 + 同开放方式, 按近 1 年年化降序
// ================================================================== //
async function loadPeers(productId) {
  const box = $("exp-peers");
  if (!box) return;
  const cached = state.peersCache[productId];
  if (cached) { renderPeers(cached); return; }
  box.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const r = await apiFetch(`/api/products/${productId}/peers?limit=8`);
    if (!r.ok) throw new Error(await r.text());
    const j = await r.json();
    state.peersCache[productId] = j;
    if (state.explainProductId === productId) renderPeers(j);
  } catch (e) {
    console.error("loadPeers failed", e);
    box.innerHTML = '<div class="empty">同类对比加载失败</div>';
  }
}

function renderPeers(j) {
  const self = j.self || {};
  const peers = j.peers || [];
  const crit = j.criteria || {};
  $("peers-meta").textContent =
    `${crit.product_type_label || ""} · ${crit.open_type || ""} · 共 ${j.peer_count} 只`;
  if (!peers.length) {
    $("exp-peers").innerHTML =
      '<div class="empty">该分类 + 开放方式下暂无其他可比产品</div>';
    return;
  }
  const avg = j.avg_return_1y;
  // 用「两行式行列表」，不用 6 列表格。
  //
  // 右栏是固定宽度（380px；窄屏 340px），内容宽只有 ~296px。而 6 列全部
  // nowrap 的表格最小宽度是 ~404px —— 2026-09-16 用户报「同类比对的结果超出
  // 了卡片范围」，实测最后一列「较本产品」被整列切掉。这不是调字号能救的，
  // 表格在这个面板里**天然放不下**，所以换版式：
  //     第 1 行   产品名（超长省略号） ...... 年化收益（红涨绿跌）
  //     第 2 行   风险 · 期限 · 回撤 · 较本产品   （小字，允许折行）
  // 名称列用 flex:1 + min-width:0 + ellipsis 自动收缩，第二行可折行，
  // 结构上不可能再横向溢出。CSS 见 style.css 的「同类对比」段。
  const rows = peers.map(q => {
    const diff = (q.annualized_return_1y != null && self.annualized_return_1y != null)
      ? q.annualized_return_1y - self.annualized_return_1y : null;
    return `
      <div class="peer-row">
        <div class="peer-head">
          <span class="pr-name" title="${esc(q.name || q.product_id)}">${esc(q.name || q.product_id)}</span>
          <span class="pr-ret ${q.annualized_return_1y == null ? "" : (q.annualized_return_1y >= 0 ? "up" : "down")}">${pct(q.annualized_return_1y, 2, true)}<span class="pr-period">${esc(periodLabel(q.display_period))}</span></span>
        </div>
        <div class="peer-sub">
          <span class="prod-risk" data-rl="${esc(q.risk_level || "")}">${esc(q.risk_level || "—")}</span>
          <span>${esc(q.min_hold_label || "—")}</span>
          <span>回撤 ${q.max_drawdown_1y != null ? "-" + pct(q.max_drawdown_1y) : "—"}</span>
          <span class="pr-diff ${diff == null ? "" : (diff >= 0 ? "down" : "up")}">较本产品 ${
            diff != null ? (diff >= 0 ? "+" : "") + (diff * 100).toFixed(2) + "%" : "—"}</span>
        </div>
      </div>`;
  }).join("");
  // 数据来源如实标注 —— 这里此前**无条件**印着"数据为演示数据"，但上面的同类
  // 均值/年化/回撤全部来自真实产品档案（147 只，/api/products/{id}/peers）。
  // 那是"反向误导"：员工要么不敢用，要么从此不再信任系统上的任何标注 ——
  // 后者更糟，它把"演示数据"这个标记本身的可信度也污染了。
  // 现在按后端 meta 说话：真是演示库才说演示，否则给出真实来源与数据日期。
  const m = j.meta || {};
  const src = String(m.source || "");
  const isDemo = /demo|mock|sample|演示/i.test(src);
  let srcNote;
  if (isDemo) {
    srcNote = "⚠️ 本页数据为演示数据，实际展业请以产品公告与内部系统为准。";
  } else {
    const bits = [];
    if (src) bits.push(`来源 ${esc(src)}`);
    if (m.data_date) bits.push(`数据日期 ${esc(m.data_date)}`);
    srcNote = (bits.length ? bits.join(" · ") + "。" : "")
      + "实际展业请以产品公告与内部系统为准。";
  }
  $("exp-peers").innerHTML = `
    <div class="peer-list">${rows}</div>
    <div class="perf-note" style="margin-top:6px;">
      同类均值 <b>${pct(avg, 2, true)}</b> · 本产品 <b>${pct(self.annualized_return_1y, 2, true)}</b><span class="pr-period">${esc(periodLabel(self.display_period))}</span>
      · 共 ${j.peer_count} 只可比，此处列示前 ${peers.length} 只
      ${j.return_period_mixed ? '<br>⚠️ 这些产品的收益口径不一致（近1年 / 今年以来 / 成立以来混用），均值只作量级参考，不构成同口径比较。' : ""}
    </div>
    <div class="perf-note">${srcNote}</div>
  `;
}

// ================================================================== //
// 工具
// ================================================================== //
function switchTab(name) {
  qsa(".tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
  qsa(".tab-pane").forEach(p => p.classList.toggle("active", p.id === `pane-${name}`));
}

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 2200);
}

// ================================================================== //
// 理财助手 — 右下角气泡 + 流式对话
//
// 与推荐链路的区别: 这里**不走 pipeline**, 直接调 /api/chat 拿 SSE 流。
// 对话历史只存在内存里 (state.chatMsgs): 刷新页面即清空 —— 这是刻意的,
// 落库需要按经理隔离 + 审计留存, 是另一件事, 不在这次范围内。
// ================================================================== //

const chatState = {
  open: false,
  msgs: [],            // [{role:'user'|'assistant', content:'...'}]
  streaming: false,
  useContext: true,    // 是否带上当前客户资料
  abort: null,         // 当前请求的 AbortController
  stickToBottom: true, // 用户是否停在对话区底部（决定流式时是否跟随滚动）
};

//: 空状态下的推荐问题 —— 点一下就直接发出去
const CHAT_SUGGESTIONS = [
  "现金管理类和货币基金有什么区别？",
  "PR1 到 PR5 的风险等级怎么划分？",
  "组合配置里三个桶是什么意思？",
  "客户 5 年内要买房，适合什么期限的产品？",
];

function chatEls() {
  return {
    root: $("chat-root"),
    fab: $("chat-fab"),
    dot: $("chat-fab-dot"),
    panel: $("chat-panel"),
    body: $("chat-body"),
    input: $("chat-input"),
    send: $("chat-send"),
    ctxWrap: $("chat-ctx-wrap"),
    ctxToggle: $("chat-ctx-toggle"),
    ctxName: $("chat-ctx-name"),
    sub: $("chat-sub"),
  };
}

function initChat() {
  const e = chatEls();
  if (!e.fab || !e.panel) return;

  paintChatFab();                 // 气泡图标是画出来的，不是静态文件
  bindChatScrollTracking();       // 记用户是否停在底部，避免流式时抢走滚动条

  e.fab.addEventListener("click", () => toggleChat(true));
  $("chat-close").addEventListener("click", () => toggleChat(false));
  $("chat-clear").addEventListener("click", clearChat);

  e.send.addEventListener("click", sendChat);

  // Enter 发送 / Shift+Enter 换行
  e.input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      sendChat();
    }
  });
  // 输入框随内容长高 (上限由 CSS max-height 兜住)
  e.input.addEventListener("input", () => {
    e.input.style.height = "auto";
    e.input.style.height = Math.min(e.input.scrollHeight, 110) + "px";
  });

  e.ctxToggle.addEventListener("change", () => {
    chatState.useContext = e.ctxToggle.checked;
    renderChatContext();
  });

  // Esc 收起 —— 但输入框里有内容时不收, 免得误触丢掉正在打的字
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape" || !chatState.open) return;
    if ((e.input.value || "").trim()) return;
    toggleChat(false);
  });

  renderChatEmpty();
  syncChatContextUI();
}

function toggleChat(open) {
  const e = chatEls();
  chatState.open = open;
  e.panel.hidden = !open;
  e.root.classList.toggle("is-open", open);
  e.fab.setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    e.dot.hidden = true;           // 打开即视为已读
    syncChatContextUI();
    setTimeout(() => e.input.focus(), 60);
    scrollChatBottom();
  }
  e.input.style.height = "auto";
}

/** 客户选择变化时刷新"结合当前客户"这一行 —— 没选客户就整行隐藏 */
function syncChatContextUI() {
  const e = chatEls();
  if (!e.ctxWrap) return;
  const cust = state.currentCustomer;
  const hasCust = Boolean(state.currentUser && cust);
  e.ctxWrap.hidden = !hasCust;
  if (hasCust) {
    e.ctxName.textContent = (cust && cust.name) || state.currentUser;
    e.ctxToggle.checked = chatState.useContext;
  }
  renderChatContext();
}

function renderChatContext() {
  const e = chatEls();
  if (!e.sub) return;
  const on = !e.ctxWrap.hidden && chatState.useContext;
  e.sub.textContent = on
    ? `已结合 ${e.ctxName.textContent} 的资料`
    : "理财通识与系统概念，随问随答";
}

function renderChatEmpty() {
  const e = chatEls();
  if (chatState.msgs.length) return;
  e.body.innerHTML = `
    <div class="chat-empty">
      <div class="chat-empty-icon">💬</div>
      <div class="chat-empty-title">有什么想了解的？</div>
      <div class="chat-chips">
        ${CHAT_SUGGESTIONS.map(s =>
          `<button class="chat-chip" type="button">${esc(s)}</button>`).join("")}
      </div>
    </div>`;
  e.body.querySelectorAll(".chat-chip").forEach(btn => {
    btn.addEventListener("click", () => {
      e.input.value = btn.textContent;
      sendChat();
    });
  });
}

function chatMsgHtml(role, content, extraClass = "") {
  const isUser = role === "user";
  return `
    <div class="chat-msg ${isUser ? "is-user" : "is-bot"}">
      <div class="chat-avatar">${isUser ? "我" : "AI"}</div>
      <div class="chat-bubble ${extraClass}">${esc(content)}</div>
    </div>`;
}

function appendChatMsg(role, content, extraClass = "") {
  const e = chatEls();
  const emptyBox = e.body.querySelector(".chat-empty");
  if (emptyBox) emptyBox.remove();
  e.body.insertAdjacentHTML("beforeend", chatMsgHtml(role, content, extraClass));
  scrollChatBottom();
  return e.body.lastElementChild;      // 返回整条消息元素，调用方可能要滚动定位
}

/**
 * 滚动到底部 —— 但**只在用户本来就在底部时才滚**。
 *
 * 理由: 回答动辄几百字, 用户读到一半想往上翻看自己的提问时,
 * 每一帧 delta 都强制拉到底会把页面从手指下面"抢走"。
 * 所以记住"用户是否停在底部", 是才跟随, 不是就不打扰。
 */
function scrollChatBottom(force = false) {
  const e = chatEls();
  if (!force && !chatState.stickToBottom) return;
  e.body.scrollTop = e.body.scrollHeight;
}

/** 监听滚动位置, 更新"是否贴底"这个状态 */
function bindChatScrollTracking() {
  const e = chatEls();
  e.body.addEventListener("scroll", () => {
    const gap = e.body.scrollHeight - e.body.scrollTop - e.body.clientHeight;
    chatState.stickToBottom = gap < 40;      // 40px 容差, 免得太敏感
  });
}

function clearChat() {
  if (chatState.streaming) return;
  chatState.msgs = [];
  chatEls().body.innerHTML = "";
  renderChatEmpty();
}

function setChatBusy(busy) {
  const e = chatEls();
  chatState.streaming = busy;
  e.send.disabled = busy;
  e.send.textContent = busy ? "…" : "发送";
}

async function sendChat() {
  const e = chatEls();
  if (chatState.streaming) return;
  const text = (e.input.value || "").trim();
  if (!text) return;

  e.input.value = "";
  e.input.style.height = "auto";
  const userMsgEl = appendChatMsg("user", text);
  chatState.msgs.push({ role: "user", content: text });

  const ctxUser = (!e.ctxWrap.hidden && chatState.useContext) ? state.currentUser : "";
  const bubble = appendChatMsg("assistant", "", "is-streaming").querySelector(".chat-bubble");
  // 新问题发出后，把**用户自己那句**顶到可视区顶部，而不是一直盯着底部。
  // 否则一条长回答会把提问顶出屏幕，用户就看不到自己在问什么了。
  chatState.stickToBottom = true;
  if (userMsgEl) {
    const top = userMsgEl.offsetTop - e.body.offsetTop - 8;
    e.body.scrollTop = Math.max(0, top);
  }
  setChatBusy(true);

  const ctrl = new AbortController();
  chatState.abort = ctrl;
  let answer = "";
  let blocked = false;

  try {
    const r = await window.fetch("/api/chat", {
      method: "POST",
      credentials: "same-origin",
      signal: ctrl.signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        messages: chatState.msgs,
        user_id: ctxUser || "",
      }),
    });

    if (r.status === 401) { onSessionLost(); throw new Error("登录已失效，请重新登录"); }
    if (!r.ok) {
      let detail = `请求失败 (${r.status})`;
      try { const b = await r.json(); detail = (b && b.detail) || detail; } catch (_) {}
      throw new Error(detail);
    }

    await readChatStream(r, (ev) => {
      if (ev.event === "delta") {
        answer += (ev.data && ev.data.t) || "";
        bubble.textContent = answer;
        scrollChatBottom();
      } else if (ev.event === "replace") {
        // 后端全文审核判越界 → 整段换掉已流出的内容
        answer = (ev.data && ev.data.text) || "";
        blocked = true;
        bubble.textContent = answer;
        bubble.classList.remove("is-streaming");
        bubble.classList.add("is-blocked");
        scrollChatBottom();
      } else if (ev.event === "notice") {
        bubble.classList.remove("is-streaming");
        bubble.classList.add("is-error");
      } else if (ev.event === "error") {
        throw new Error((ev.data && ev.data.message) || "回答生成中断");
      }
    });

    bubble.classList.remove("is-streaming");
    if (blocked) bubble.classList.add("is-blocked");
    // 流式过程用 textContent（快且绝无注入风险），结束后才转 Markdown。
    // 不能边流边转: 半个 "**粗" 会被渲染成字面量星号，视觉上跳一下。
    if (answer) bubble.innerHTML = renderMiniMarkdown(answer);
    if (answer) {
      chatState.msgs.push({ role: "assistant", content: answer });
    }
  } catch (err) {
    bubble.classList.remove("is-streaming");
    if (err && err.name === "AbortError") {
      bubble.textContent = answer ? answer + "\n\n（已中断）" : "（已取消）";
      if (answer) chatState.msgs.push({ role: "assistant", content: answer });
    } else {
      bubble.classList.add("is-error");
      bubble.textContent = (err && err.message) || "请求出错了，请稍后再试";
    }
  } finally {
    chatState.abort = null;
    setChatBusy(false);
    syncChatContextUI();
  }
}

/**
 * 解析 SSE 帧流。
 *
 * 不用 EventSource 是因为它只支持 GET 且不能带 body。这里手工按
 * "空行分隔事件、event:/data: 前缀取字段" 的规则切帧。
 *
 * 两处容易踩的地方:
 *   1. 一个 chunk 可能**切在帧中间** —— 必须留 buffer 跨 chunk 拼接,
 *      不能对单个 chunk 直接 split("\n\n")。
 *   2. 大模型一次吐的字节可能被拆成多个 UTF-8 序列, 所以先用
 *      {stream:true} 解码, 再在处理残留字节时收尾。
 */
async function readChatStream(response, onEvent) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buf = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });

    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const raw = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      if (!raw.trim()) continue;

      let eventName = "message";
      const dataLines = [];
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) eventName = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      let data = null;
      if (dataLines.length) {
        try { data = JSON.parse(dataLines.join("\n")); } catch (_) { data = null; }
      }
      onEvent({ event: eventName, data });
    }
  }
  // 收尾: 个别服务端可能在最后一帧后不带空行
  buf += decoder.decode();
  if (buf.trim()) {
    let eventName = "message";
    const dataLines = [];
    for (const line of buf.split("\n")) {
      if (line.startsWith("event:")) eventName = line.slice(6).trim();
      else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
    }
    if (dataLines.length) {
      try { onEvent({ event: eventName, data: JSON.parse(dataLines.join("\n")) }); } catch (_) {}
    }
  }
}

/**
 * 极简 Markdown → HTML（只处理对话里实际会出现的几种标记）。
 *
 * 为什么不引 marked / DOMPurify: 对话内容只来自自家模型, 需要支持的语法也就
 * 粗体、行内代码、有序/无序列表这几种。引一个 30KB 的库再配一个 20KB 的
 * sanitizer, 换来的能力远超需要, 而且每多一个正则就多一处 XSS 风险面。
 *
 * **安全前提: 必须先 esc() 再替换**。顺序反了 (先替换 markdown 再 esc) 会把
 * 用户输入里的 <script> 当成标签保留下来 —— 这是这类"简易渲染器"最常见的洞。
 * 这里先整体转义, 于是所有 < > & 都已是实体, 后面插入的标签全部是我们自己
 * 生成的固定字符串, 不存在拼接用户输入的情况。
 */
function renderMiniMarkdown(raw) {
  let s = esc(raw || "");
  // 行内代码 `x` —— 先处理, 免得里面的星号被当成粗体
  s = s.replace(/`([^`\n]+)`/g, '<code>$1</code>');
  // 粗体 **x**
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  // 斜体 *x*（要求两侧不是星号，避免与粗体冲突）
  s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  return s;
}

/**
 * 画对话气泡的图标 —— 在 canvas 上画完转成 dataURL 塞进 <img>。
 *
 * 为什么不用内联 SVG: 抓换成图片时浏览器对矢量元素的渲染会出现轮廓丢失
 * （实测截图里气泡只剩渐变底、图标不见了）。位图则所见即所得。
 *
 * 用 devicePixelRatio 放大画布再缩小显示，与项目里其它 canvas
 * （图谱小地图 / 组合饼图）保持同一套高清做法。
 */
function paintChatFab() {
  const img = $("chat-fab-img");
  if (!img || !window.HTMLCanvasElement) return;
  const size = 56;
  const dpr = window.devicePixelRatio || 1;
  const c = document.createElement("canvas");
  c.width = Math.round(size * dpr);
  c.height = Math.round(size * dpr);
  const ctx = c.getContext("2d");
  if (!ctx) return;
  ctx.scale(dpr, dpr);

  // 渐变底
  const g = ctx.createLinearGradient(0, 0, size, size);
  g.addColorStop(0, "#4f46e5");
  g.addColorStop(1, "#818cf8");
  ctx.fillStyle = g;
  ctx.beginPath();
  ctx.arc(size / 2, size / 2, size / 2, 0, Math.PI * 2);
  ctx.fill();

  // 对话框轮廓（圆角矩形 + 左下角小尾巴）
  const w = 27, h = 20;
  const x = (size - w) / 2, y = (size - h) / 2 - 1;
  const r = 6;
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 2.1;
  ctx.lineJoin = "round";
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r + 5, y + h);
  ctx.lineTo(x + r, y + h + 4);       // 尾巴
  ctx.lineTo(x + r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
  ctx.stroke();

  // 三个圆点（"正在对话"的视觉暗示）
  ctx.fillStyle = "#ffffff";
  const cy = y + h / 2;
  [-6, 0, 6].forEach(dx => {
    ctx.beginPath();
    ctx.arc(size / 2 + dx, cy, 1.55, 0, Math.PI * 2);
    ctx.fill();
  });

  img.src = c.toDataURL("image/png");
}
