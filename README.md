# LC_Recommend_System

> 基于 **AI Agent** 的理财产品智能推荐系统 · **产品经理工作台版** · **v0.11.1**
> 登录 → 客户查询 → 产品库检索 → 产品解释器（业绩归因 / 基准 / 同类位置）→ 知识图谱 → 多路召回 → LLM 精排 → 合规审查（**规则库可编辑**）→ 组合配置

> 版本号唯一来源是 `version.py`：包根 `__init__.py`、`api/server.py`（OpenAPI 文档）
> 与 `GET /api/health` 都从这里取，改版本只改一个文件。

面向**产品经理选品与产品运营场景**的辅助工具：产品库是主路径，客户与推荐流程保留用于联调。
产品数据来自**产品系统每日同步**（接口待接入，当前支持文件/Excel 过渡）；市场指数走**真实行情**
（腾讯/新浪，带缓存与降级）；**客户数据来自本地 MySQL** 的独立 schema（见下方「客户数据（MySQL）」）；
LLM 走 OpenAI 兼容协议（通义千问 DashScope 实测可用），**没配 key 时自动回落内置 mock**，离线也能跑。

---

## 🔐 登录与权限（v0.9.0 引入，v0.9.1 权限落表）

**理财经理必须先登录才能使用本系统**，且**只能看到自己名下的客户**。

| 项 | 说明 |
|----|------|
| 登录方式 | 工号 + 口令 → 服务端下发 **HttpOnly + SameSite=Strict** 的会话 Cookie（XSS 偷不走、跨站请求带不上）；脚本/联调另支持 `Authorization: Bearer <token>` |
| 会话 | 无状态 HMAC 签名 token，有效期 `LC_AUTH_TTL_HOURS`（默认 12h）；`--workers N` 也通用；改口令后旧 token 立即失效；登出即拉黑（**撤销名单落盘**，重启/多 worker 后仍然有效） |
| 数据权限 | 读账号表里的 `customer_scope`：`self` → `customer.manager_id == 登录人工号`，在**取数阶段**过滤（`find_customers`），不是查完再筛；`all` → 全部客户 |
| 越权响应 | 客户不存在与无权访问**返回同一个 404** —— 否则接口本身会成为"某客户号是否存在"的探测器 |
| 管理接口 | `products/reload`、`products/sync`、`products/sync/rollback`、`products/import` 需账号表里的 `can_manage_products=1`；每次操作留痕（`admin_audit` 表 + `data/admin_audit.jsonl`）。**规则编辑另有一道闸门**：只有管理员（`role='admin'` 且 `can_manage_rules=1`）能改合规规则库，见「🛡 合规规则库」 |
| 防爆破 | 连续失败 `LC_AUTH_MAX_FAIL` 次（默认 5）后按「工号 + IP」锁定 5 分钟；失败响应不区分"工号不存在"与"口令错" |
| 过载保护 | 推荐并发闸门（`LC_REC_RECOMMEND_MAX_CONCURRENCY`，拿不到立刻 429 而不是排队）、按经理 + 全局限流、推荐结果缓存（同客户同问题不重复计费）、LLM 日调用预算熔断 |

### 账号与权限表（`manager` 表）

**账号信息与权限是同一张表**——权限不是写死在代码里的角色判断，而是表里的两列数据。

| 列 | 取值 | 作用 |
|----|------|------|
| `manager_id` | 工号 | 账号唯一标识；客户档案的 `manager_id` 指向它 |
| `name` | 姓名 | 界面显示 |
| `password_hash` | PBKDF2-SHA256(24万次迭代) | 口令只存哈希，永不出现在任何响应里 |
| `role` | `manager` / `admin` | **账号类型 + 建号时的权限模板**，不是判定依据 |
| `customer_scope` | `self` / `all` | 客户数据范围：只看自己名下 / 全部客户 |
| `can_manage_products` | `0` / `1` | 产品库管理权（reload / sync / import / rollback） |
| `status` | `1` / `0` | 停用后登录直接被拒 |
| `last_login_at` / `created_at` / `updated_at` | 时间 | 运维排查用 |

两个权限位**互不牵连**:"能看多少客户"与"能不能动产品库"是两件事 —— 可以给运营放开客户范围但不给产品库写权限, 也可以只给一个人产品库管理权而让他继续只看自己名下客户。

**改权限就是改数据, 改完立即生效, 不需要重新登录、更不需要重启服务**：权限不进 token，每次请求回表取最新记录；账号库读取按文件时间戳失效，所以用 CLI（另一个进程）改完服务端立刻能看到。

```bash
# 单独调权限（不动角色、不动口令）
python3 scripts/manage_managers.py perm --id M003 --scope all              # 放开到全部客户
python3 scripts/manage_managers.py perm --id M003 --manage-products        # 给产品库管理权
python3 scripts/manage_managers.py perm --id M003 --scope self --no-manage-products   # 收回

# 建号时直接指定
python3 scripts/manage_managers.py add --id M004 --name 赵经理 --scope all

# 看当前所有账号与权限
python3 scripts/manage_managers.py list
```

> 旧库（v0.9.0 建的 `manager` 表 / `data/managers.json`）**启动时自动补列并回填**：
> 缺权限字段时按角色模板兜底（`manager` → `self`/`0`，`admin` → `all`/`1`），
> 认不出来的角色一律按**最小权限**处理，不会因为一次升级把数据范围悄悄放大。
> 角色被改动时权限位会重置为新角色的模板，所以"降级"是真的能降下去。

### 账号从哪来

```bash
# 交互式建账号（推荐，口令不进 shell 历史）
python3 scripts/manage_managers.py init

# 增 / 改密 / 停用 / 启用 / 删除 / 改权限
python3 scripts/manage_managers.py add --id M003 --name 王经理
python3 scripts/manage_managers.py passwd --id M001
python3 scripts/manage_managers.py disable --id M003
python3 scripts/manage_managers.py list
```

账号库默认写客户库 MySQL 的 `manager` 表（输出会明确显示 `MySQL (manager 表)`）；
MySQL 不可用时**回退本地文件但绝不自动建号**（`store=mysql` 时直接让服务起不来，
`auto` 则回退成"谁也登不进来"并大声告警）—— 演示账号只可能出现在
`LC_AUTH_STORE=local` 且**显式**设了 `LC_AUTH_AUTO_SEED=1` 这一种组合下
（该开关**默认关闭**）。

> 播种时的口令**不写在代码里**：没配 `LC_AUTH_DEFAULT_PASSWORD` 就每次随机生成一个
> 临时口令，只在启动日志里出现一次。源码 / 文档 / `.env` 中都不存在可复用的凭据。

> ⚠️ **没有自助注册接口**：客户数据的入口不该对任何人开放，账号由管理员下发。
>
> ⚠️ 上线前请：确认 `LC_AUTH_STORE=mysql` + `LC_AUTH_AUTO_SEED=0`（默认已是 0）/
> 配 `LC_AUTH_SECRET`（走密钥管理）/ HTTPS 下设 `LC_AUTH_COOKIE_SECURE=1` /
> 按需配 `LC_CORS_ORIGINS`（**留空 = 只允许同源**，绝不要写 `*`）。

---

## ✨ 功能亮点

| 能力 | 说明 |
|------|------|
| 🔐 **登录与权限** | 工号+口令登录（HttpOnly Cookie / Bearer 双通道）；**账号与权限同表**（`manager` 表 `customer_scope` / `can_manage_products`），改权限即改数据、立即生效不用重启；**经理默认只看自己名下客户**，越权统一 404 不泄露存在性；管理接口需权限位且全程留痕；防爆破锁定；推荐并发闸门 + 限流 + 结果缓存 + LLM 日预算 |
| 📦 **产品库（SSoT）** | `data/products.json` 单一数据源；147 只中邮理财净值型产品，字段口径统一（PR1~PR5 / 多周期年化） |
| 📥 **Excel 导入建库** | 顶栏上传业务表（《开放式产品业绩表现统计》等）**直接生成/更新产品库**：按表头文字自动识别列（列序调整、插列都不影响）、**先预检再落库**、**默认不误下架**表外产品；与接口同步共用同一套归一化/校验/合并/备份/审计内核 |
| 🔄 **每日同步** | 从产品系统拉数 → 校验 → 备份 → 原子落库 → **全链路刷新**；接口未接入时顶栏「🔗 接口同步」自动置灰，改用 Excel 导入 |
| 🧩 **全链路刷新** | 产品库一变，KG / 向量库 / 会话缓存 / 客户持仓校验 / 前端展示全部自动对齐，**服务不用重启** |
| 🗂 **生命周期** | 上游下架 → `status=inactive` + `delisted_at`，**不删档**；默认检索/图谱/向量库只含在售，审计可 `include_inactive` |
| 👤 **客户查询** | **客户号 + 姓名 + 风险等级 组合检索**（同时填 = 取交集，避免重名选错人）；数据直读 **MySQL**，一次最多渲染 20 条、命中数与被截断如实提示 |
| 🎯 **业绩比较基准解释** | 把基准文本解析成 固定数值 / 区间 / 加权组合 / 文字约定 四种形态，给出构成分项 + 大白话说明 + **超额收益**（跑赢/跑输多少 pct） |
| 📈 **产品业绩走势** | 产品解释器内置历史收益折线图（近 6/12/24 月），叠加同类基准（沪深300 / 中证银行 / 上证国债指数） |
| 📉 **市场指数条** | 首页展示沪深核心指数 + 银行/国债指数，**真实行情**（腾讯/新浪）+ 缓存 + 熔断降级，来源如实标注，涨红跌绿 |
| 🤖 **多智能体流水线** | 意图识别 → 风险评估 → 产品匹配 → 合规审查 → **组合配置**，五段式 Agent Pipeline |
| 🧠 **知识图谱推理** | 四元组图结构（节点/边/权值/置信度），支持多跳推理、时序有效性、**客户个性化节点** |
| 🎯 **多路召回** | 向量语义 + 知识图谱推理 + 规则过滤 + **个性化行为信号**，四路加权融合 |
| 📊 **组合配置** | 按风险模板分配 stable/balanced/growth 桶权重，校验单一发行人 ≤ 30%、单标 ≤ 25%、相关性约束 |
| 🧬 **行为信号** | 把浏览/搜索/持有/投诉等事件聚合成行为画像，驱动风险评估**投票**与个性化召回 |
| 🛡 **合规引擎** | 阻断级 + 警告级规则，5 条默认金融合规红线，可热更新 |
| 💻 **可视化前端** | 知识图谱（vis-network，**产品线 › 系列 › 产品 三层下钻**）+ 执行轨迹 + 推荐/行为/组合多面板 + 指数条 + 产品解释器 + 产品库同步入口；顶栏显示**后端进程版本**（前端资源实时读盘、后端需重启，版本徽标让"新旧对不上"一眼可见） |
| 🔌 **REST API** | FastAPI 暴露完整能力（含同步三件套与回滚），前端 / 第三方可接入 |
| 🧪 **单元测试** | 649 个用例覆盖核心模块，开箱即测（含"喂违规话术必须被拦"的端到端回归、"接口未配也能导表"的回归）；`scripts/verify_chain.py` 另有 41 项全链路断言（跑在临时副本上，不碰真实产品库）；规则库改动还要跑 `scripts/verify_rules_e2e.py`（32 项，打真实 HTTP） |

---

## 🗂 项目结构

```
LC_Recommend_System/
├── models/                    # 数据模型层
│   ├── behavior.py            #   ⭐ 客户动态行为事件 / 信号 / 画像 Tracker
│   ├── risk_level.py          #   ⭐ 风险等级统一口径（PR1~PR5，兼容历史 R1~R5）
│   ├── taxonomy.py            #   ⭐ 业务词表（意图/分类/开放方式 中英枚举 ↔ 中文标签）
│   └── knowledge_graph.py     #   知识图谱（节点/边/邻接/多跳/序列化）
├── agents/                    # 智能体层
│   ├── base_agent.py          #   Agent 基类（生命周期 / 契约校验 / 审计）
│   ├── contracts.py           #   shared_state 契约（TypedDict + 校验）
│   ├── intent_agent.py        #   意图识别 Agent
│   ├── risk_agent.py          #   风险评估 Agent（三段式投票）
│   ├── matching_agent.py      #   产品匹配 Agent（四路召回 + 精排 + 个性化）
│   ├── compliance_agent.py    #   合规审查 Agent
│   └── portfolio_agent.py     #   组合配置 Agent（桶权重 + 集中度/相关性约束）
├── engine/                    # 推荐引擎层
│   └── generator.py           #   推荐理由生成器（召回/排序已由 matching_agent 承担）
├── tools/                     # 工具层
│   ├── llm_client.py          #   LLM 客户端（Mock / OpenAI 兼容，⭐批量嵌入 + 自动降级）
│   ├── env_loader.py          #   ⭐ 读 .env（单测进程自动跳过，防真实 Key 泄漏进测试）
│   ├── vector_store.py        #   向量检索（InMemory / Chroma 持久化）
│   ├── kg_builder.py          #   知识图谱构建器（含 USER 节点 + 行为边）
│   ├── kg_view.py             #   ⭐ 图谱分层投影（产品线 › 系列 › 产品，只读不改图）
│   ├── rule_engine.py         #   规则引擎（可配置 / 可热更新 / 可审计）
│   ├── data_source.py         #   数据源抽象 + Mock 客户档案 / 行为事件（单测地基）
│   ├── mysql_data_source.py   #   ⭐ 客户域 MySQL 源（档案/目标/持仓/行为事件 + 降级）
│   ├── local_data_source.py   #   ⭐ 本地 JSON 产品库（唯一产品数据来源 + 在售过滤）
│   ├── hybrid_data_source.py  #   ⭐ 本地数据源封装（纯本地 / 可选外部行情插件）
│   ├── product_schema.py      #   ⭐ 产品统一口径（归一化 / 校验 / 库指纹）
│   ├── product_sync.py        #   ⭐ 同步服务（备份 / 原子落库 / 审计 / 回滚）
│   ├── catalog_manager.py     #   ⭐ 全链路刷新链 + 同步调度 + 按需自愈
│   ├── market_index.py        #   ⭐ 市场指数（真实行情：腾讯/新浪 + 缓存 + 熔断降级）
│   ├── product_performance.py #   ⭐ 产品历史收益序列（业绩折线图数据）
│   ├── benchmark.py           #   ⭐ 业绩比较基准解析（固定/区间/加权组合/缺失 + 超额收益）
│   ├── indexer.py             #   ⭐ 向量库灌库（产品档案 → 检索文档，⭐整库一次提交）
│   ├── auth.py                #   ⭐ 认证（PBKDF2 口令哈希 / HMAC Token / 登出撤销名单）
│   ├── audit.py               #   ⭐ 管理操作审计（双写: JSONL 文件 + MySQL，带轮转）
│   ├── rate_limit.py          #   ⭐ 限流 / 并发闸门 / LLM 日预算（线程内有效）
│   ├── rule_skeletons.py      #   ⭐ 规则骨架白名单（参数校验 + 严重级别不可降级）
│   ├── rule_store.py          #   ⭐ 规则库 MySQL 存储（热更新 / 版本回滚）
│   ├── excel_import.py        #   Excel 产品库导入（openpyxl 解析 + 校验）
│   └── online_data.py         #   外部行情插件接口（**在用**: hybrid_data_source 会 import 它, 别删）
├── integrations/              # 外部系统适配层
│   └── product_system.py      #   ⭐ 产品系统取数客户端（http / file / mock）
├── api/                       # HTTP API 层 (FastAPI)
│   ├── server.py              #   应用工厂 + 全局组件初始化（⭐mock/real 切换）
│   └── routes.py              #   路由：客户/推荐/图谱/产品/同步/指数/业绩/基准/轨迹/组合/行为
├── web/                       # 前端（无框架，纯 HTML/CSS/JS）
│   ├── index.html             #   指数条 + 同步入口 + 客户组合查询 + 三栏工作台
│   ├── style.css
│   ├── app.js                 #   ⭐ 客户组合查询 / 指数条+来源标注 / 产品库版本哨兵 / 业绩基准卡 / 收益折线图
│   └── vendor/vis-network.min.js
├── data/                      # ⭐ 产品库数据（唯一数据源）
│   ├── products.json          #   本地产品库（147 个中邮理财净值型产品）
│   ├── market_indices_cache.json #  指数行情缓存（运行时生成，已 gitignore）
│   ├── backups/               #   同步前自动备份（运行时生成，已 gitignore）
│   └── sync_audit.jsonl       #   同步审计日志（运行时生成，已 gitignore）
├── scripts/                   # ⭐ 运维脚本
│   ├── build_product_library.py  # 从业务 Excel 生成 products.json
│   ├── init_customer_db.sql  #   ⭐ 客户域建表 DDL（schema + 4 表 + 1 视图）
│   ├── build_customer_db.py  #   ⭐ 客户库建库/灌数/校验 CLI
│   ├── sync_products.py       #   产品库同步 CLI（health/run/status/backups/rollback/schedule/from-excel）
│   ├── verify_chain.py        #   ⭐ 全链路验收脚本（产品库变更 → 派生数据是否全部跟上）
│   └── manage_products.py     #   产品库 CLI：list/show/add/remove/refresh/status
├── tests/                     # 单元测试（649 例）
│   ├── test_core.py           #   核心模块 / Agent / 端到端
│   ├── test_v2.py             #   behavior / portfolio / contract / 个性化 / real-llm
│   ├── test_hybrid_data.py    #   本地数据源 + ⭐ 在售/下架过滤
│   ├── test_product_sync.py   #   ⭐ 归一化幂等 / 状态单调 / 备份审计 / 全链路刷新
│   ├── test_market_index.py   #   ⭐ 指数（含真实行情） / 产品业绩 / API 契约
│   ├── test_kg_view.py        #   ⭐ 图谱分层投影 / series 归一化 / 下钻 HTTP 契约
│   ├── test_benchmark.py      #   ⭐ 业绩基准解析 / 客户组合查询 API
│   ├── test_customer_db.py    #   ⭐ 客户域 MySQL 源（假连接离线测映射与降级）
│   └── test_auth.py           #   ⭐ 登录 / 权限 / 行级数据范围 / 令牌撤销
├── config.py                  # 全局配置（LLM / 向量库 / 风险参数 / 产品系统 / 指数 / 客户库）
├── orchestrator.py            # 主流程编排器（Pipeline + 行为注入 + 客户图谱）
├── main.py                    # CLI 入口（Demo）
├── .env.example               # ⭐ 环境变量模板（复制成 .env 填 Key）
├── requirements.txt
└── pytest.ini
```

---

## 🚀 快速开始

### 0. 环境要求
- **Python 3.13** —— 实测通过的组合是 `3.13.9 (Anaconda)`。**不要用受管的裸 Python 3.12/3.13**
  启动服务：`chromadb` 只装在 Anaconda 那份解释器里，换一个解释器会**静默**回落到内存向量库
  （每次重启重新嵌入 147 只产品 = 真实调用费用）。启动后用
  `lsof -p <pid> | grep txt` 确认解释器路径。
- **MySQL 8.0**（客户档案 / 行为事件的数据源）。不装也能跑 —— 连不上会自动回退内置演示数据，
  但界面上会如实标注数据来源不是 MySQL
- 依赖（推荐用虚拟环境）。`requirements.txt` **已锁死版本**（`==`），不要再改成 `>=`：

```bash
python -m pip install -r requirements.txt
```

客户库首次使用需要初始化（建库 + 灌数据）：

```bash
python3 scripts/build_customer_db.py --init --seed
```

### 1. 创建登录账号（**不做这一步，服务起得来但没人能登录**）

账号库初始是**空的**，所有登录都会返回 401。先建出首批账号（管理员 + 经理，
口令会交互式询问；种子清单见 `tools/auth.py::default_seed_accounts`）：

```bash
python3 scripts/manage_managers.py init

# 逐个改成自己的口令 —— 种子口令只用于初始化，上线前必须换掉
python3 scripts/manage_managers.py passwd --id M001

# 建一个管理员（规则库 / 产品库编辑都要求管理员）
python3 scripts/manage_managers.py add --id ADMIN001 --name 管理员 \
        --role admin --scope all --manage-products --manage-rules

python3 scripts/manage_managers.py list        # 核对
```

> 规则库编辑权的口径是 **`role=admin` 且 `can_manage_rules=1`**，两个条件都要满足；
> 给非管理员加 `--manage-rules` 是无效配置，脚本会当场拦下。

### 2. 跑 CLI Demo
```bash
python main.py
```
>> 输出两个场景的完整推荐流程（张三教育金、李四高收益）及执行报告。

### 3. 启动可视化 Web 服务
```bash
python api/server.py          # 默认端口 8765
# 端口可通过环境变量覆盖: LC_PORT=9000 python api/server.py
```

> ⚠️ **必须单 worker 部署**（`uvicorn.run` 未传 `workers`，这是**有意**的）。
> 限流、推荐并发闸门、登录锁定、登出撤销名单、推荐会话缓存、内存向量库**全部是进程内实现** ——
> 加 `--workers 4` 或套 gunicorn 会让这些保护**集体失效**（限流量放大 4 倍、登出后仍能登录、
> 同一用户两次推荐落到不同 worker 全部缓存 miss），而且**不会报任何错**。
> 要横向扩展，必须先把这些状态外置到 Redis / 独立向量库。

> ⚠️ **改了后端代码 / 换了 `data/products.json` 后必须重启服务**（或点顶部「🔄 刷新数据」重读产品库）。
> 旧进程仍在监听 8765 时，浏览器会连到旧代码 —— 典型症状是"新增的接口 404、产品数还是旧的"。
> 查占用：`lsof -nP -iTCP:8765 -sTCP:LISTEN`。

打开浏览器访问 **http://localhost:8765** ，产品经理工作台包含：

| 区域 | 内容 |
|------|------|
| 顶部 | 运行模式徽章 + **市场指数条**（沪深 / 银行指数，**真实行情** 腾讯/新浪，来源如实标注） |
| 左栏 | **客户查询**（客户号 + 姓名 组合 / 风险等级）→ 客户信息卡 → 需求描述 → 发起推荐 → 推荐卡片 / 行为信号 / 组合配置 |
| 中栏 | 🌐 知识图谱（**默认只画产品线级**，点节点逐级下钻到系列/产品，可拖拽缩放）、⚡ 执行轨迹、📋 推荐详情、📜 规则库 |
| 右栏 | 产品库检索 → **产品解释器**（基本要素 / 🎯 业绩比较基准 / 关键业绩 / 多周期归因 / 资产配置 / 📈 历史收益走势 / 同类对比（两行式列表，见下）/ 选品维度 / 适当性校验） |

### 4. 运行单元测试
```bash
python -m pytest -q                       # 649 例（basetemp 在 /tmp，不污染项目目录）
```

### 5. 全链路验收（改了同步 / 产品库相关逻辑后跑）
```bash
python scripts/verify_chain.py             # 41 项断点, 退出码 0 = 全绿
```
在 `data/products.json` 的临时副本上跑一遍完整的"新增 1 只 + 上游下架 1 只 → 同步 →
全链路刷新 → 幂等复跑 → 备份/审计/回滚"，**绝不碰真实产品库**。

改了规则库 / 权限相关逻辑后另跑（打真实 HTTP，非 TestClient）：
```bash
python scripts/verify_rules_e2e.py         # 32 项端到端断言
```

---

## 🔌 API 一览

| Method | Path | 说明 |
|--------|------|------|
| `GET`  | `/api/health` | 健康检查 |
| `GET`  | `/api/runtime_mode` | 当前 LLM / 向量库运行模式（mock/live）+ **后端 `version`**（顶栏版本徽标的数据源） |
| `GET`  | `/api/stats` | 全局统计（图谱/向量/规则/产品/客户数）· 前端已不再消费，保留为诊断接口 |
| `GET`  | `/api/indices?points=30&refresh=1` | **市场指数**（沪深 + 银行/国债指数，**真实行情** 腾讯/新浪，带缓存与降级；`refresh=1` 绕过缓存） |
| `GET`  | `/api/users?user_id=&name=&risk_level=&keyword=` | **客户查询**（客户号 + 姓名 组合取交集；`keyword` 为自由模糊检索，向后兼容） |
| `GET`  | `/api/users/{id}` | 单个客户画像 |
| `GET`  | `/api/users/{id}/behavior` | 客户行为事件 + 行为画像 |
| `GET`  | `/api/users/{id}/kg` | **客户专属知识图谱**（含 USER 节点） |
| `GET`  | `/api/products` | 产品列表（支持关键词/分类/风险/开放方式筛选 + 分页；默认只在售，`include_inactive=true` 看已下架） |
| `GET`  | `/api/products/{id}` | 单个产品 |
| `GET`  | `/api/products/facets` | 产品库筛选项全集（系列/分类/风险/开放方式） |
| `GET`  | `/api/products/{id}/peers` | 同类产品对比（同分类 + 同开放方式） |
| `GET`  | `/api/products/{id}/performance?months=6\|12\|24` | **产品历史收益序列 + 同类基准** |
| `GET`  | `/api/products/status` | 产品库状态（在售/库内数 / 指数行情来源 / 上次同步 / catalog 指纹） |
| `POST` | `/api/products/import?dry_run=&sheet=&missing_policy=&data_date=` | **上传 Excel 直接建库**（multipart，前端「📥 导入产品库」走这里）：表头自适应解析 → 差量合并 → 备份 → 原子写 → 自动重建 KG / 向量库；`dry_run=true` 只预检 |
| `POST` | `/api/products/reload` | 重读本地产品库 + **重建 KG / 向量库**（全链路刷新，前端「🔄 刷新数据」走这里） |
| `POST` | `/api/products/sync?dry_run=&since=` | **从产品系统拉数 → 更新产品库 → 自动全链路刷新**（前端「🔗 接口同步」；未配 `LC_PS_*` 时按钮置灰） |
| `GET`  | `/api/products/sync/status` | 同步配置 / 客户端信息 / 同步历史 / 备份列表 |
| `GET`  | `/api/products/sync/health` | 产品系统连通性自检（只拉数不落库） |
| `POST` | `/api/products/sync/rollback?backup=` | 从备份回滚产品库（回滚前先另存 `.pre-rollback`） |
| `GET`  | `/api/rules` | **合规规则库**（规则列表 + 骨架清单 + 来源 `source` + `can_manage_rules`；登录即可读） |
| `GET`  | `/api/knowledge_graph/tree?level=&line=&series=&include_common=` | **分层图谱**（产品线 › 系列 › 产品，前端可视化入口） |
| `GET`  | `/api/knowledge_graph` | 完整知识图谱（174 节点全量，调试/核对用；147 支产品全铺开不可读） |
| `POST` | `/api/recommend` | **主入口**，发起推荐（返回含 portfolio / behavior_boosted） |
| `GET`  | `/api/sessions/{id}` | 查询某次推荐的完整结果 |
| `POST` | `/api/explain` | 解释"为什么推荐某产品"（含 `benchmark_detail` 业绩基准结构化解释） |
| `GET`  | `/api/rules/audit_view` | 规则库的**可编辑视图**（含参数坏掉的行与骨架失效的孤儿行；与 `/api/rules` 的区别是不做降级兜底） |
| `POST` | `/api/rules` | 新增规则（选骨架 + 填参数） |
| `PUT`  | `/api/rules/{id}` | 修改规则（局部更新，骨架不可改） |
| `DELETE` | `/api/rules/{id}` | 删除规则（内置规则返回 409） |
| `POST` | `/api/rules/{id}/reset` | 单条恢复内置默认 |
| `POST` | `/api/rules/reset` | 整库恢复内置默认（删掉全部自建） |

> 上面 6 个 `/api/rules*` 管理端点全部要求**管理员**（`role='admin'` 且 `can_manage_rules=1`），
> 每次写操作都会原地重载规则引擎并写审计（改前值 / 改后值），详见「🛡 合规规则库」。

> **已下线端点**（前端与脚本均已核对无消费方，不保留兼容路径）：
> v0.5 起 `/api/state_contract`、`/api/products/source`；本次清理 `/api/products/refresh`
> （与 `/api/products/reload` 是同一函数的旧别名）、`/api/market`（已被 `/api/indices` 真实行情取代）、
> `/api/regulations`、`/api/knowledge_graph/concepts`（精简图谱，可视化已改走 `/api/knowledge_graph/tree`）。

---

## 🎯 业绩比较基准怎么讲清楚

产品档案里的基准是业务表原样搬来的字符串，形态很杂。`tools/benchmark.py` 把它解析成产品经理能直接讲的四件事：

| 形态 | 例子 | 系统给什么 |
|------|------|-----------|
| **固定数值** | `1.60%` | 基准数值 + **超额收益**（如"跑赢基准 +0.39pct" / "跑输基准 -0.11pct"，符号与方向一致） |
| **区间型** | `1.50%~2.20%` | 达标区间 + 量尺（产品当前收益落在区间何处 → 超出上限 / 区间内 / 未达下限） |
| **加权组合型** | `中债-新综合全价（1-3年）指数收益率×88% + 沪深300指数收益率×12%` | 拆出各分项权重；**需要分项标的实际收益才能折算，系统不臆造超额收益** |
| **文字约定 / 未提供** | `以说明书为准` / 档案为空 | 原样展示约定文本；缺失时明确提示"未提供"，不代为假设 |

> 对比口径统一取产品多周期收益中最近的一个可用值（近1年 → 今年以来 → 成立以来 → 近6月），并在前端标注所用周期。
> **退化区间**（业务表把"下限/上限"两列填成同一个值，如 `2.10% / 2.10% / 2.10%`）按**固定数值**讲，
> 不会输出"区间型 2.10% ~ 2.10%"。当前真实库分布：missing 65 / composite 51 / **fixed 16** / range 12 / text 3。

推荐请求示例：
```bash
curl -X POST http://localhost:8765/api/recommend \
  -H "Content-Type: application/json" \
  -d '{"user_id": "U001", "user_query": "我想给孩子准备一笔教育金，大概3年后用"}'
```

---

## 🧠 推荐流程（Pipeline）

```
理财经理查询客户（姓名 / 客户号 / 风险等级）
  │
  ▼
客户需求输入
  │
  ▼
[1] IntentAgent      意图识别 ──► {investment_goal, time_horizon, risk_preference, liquidity}
  │
  ▼
[2] RiskAgent        风险评估 ──► 三段式投票 {base, intent, behavior} ──► final_risk_level
  │                    └─ base(画像) + intent(自述) + behavior(行为信号) 加权
  ▼
[3] MatchingAgent    多路召回 + 精排
  │                    ├─ 语义召回：向量相似度（过滤到客户风险等级以内）
  │                    ├─ 图谱召回：concept ─SUITABLE_FOR→ product 多跳推理
  │                    ├─ 规则召回：风险等级兜底
  │                    ├─ 个性化召回：行为信号 + 图谱 USER 节点协同过滤
  │                    └─ LLM 精排 → top_k
  ▼
[4] ComplianceAgent  合规审查 ──► 规则过滤 + 强制风险披露
  │
  ▼
[5] PortfolioAgent   组合配置 ──► stable/balanced/growth 桶权重 + 集中度/相关性约束
  │
  ▼
[6] Generator        生成推荐理由（含风险提示、数据来源）
  │
  ▼
[7] 话术复审         ──► ComplianceAgent.screen_texts：违规话术红线
  │                       （话术到这一步才存在，所以必须在生成之后**再查一遍**）
  ▼
  输出推荐结果（可解释 / 合规 / 可审计 / 可配置）
```

---

## ⏱ 一次推荐要等多久（性能）

产品经理点一次「开始推荐」，后端依次跑：意图识别 → 多路召回 + LLM 精排 → **逐条**生成话术。
接了真实模型（qwen-plus）之后的实测耗时与优化前后对比（2026-09-16）：

| 环节 | 优化前 | 优化后 | 说明 |
|------|--------|--------|------|
| 意图识别 | ~4.6s | ~4.6s | 1 次 chat，必要开销 |
| 匹配（召回 + 精排） | 18 ~ 277s | **~8.5s** | 精排 prompt 曾要求"给 40 个候选各写一句理由"，实测输出从 576 字符涨到 2960 字符 |
| 话术生成（5 条） | ~17s | **~4s** | 由串行 `for` 改为并发（`ThreadPoolExecutor`，并发度 4） |
| **合计** | **40 ~ 298s** | **~20s** | |

三条踩过的坑，改之前先读：

1. **精排 prompt 不要 reasons。** 下游 `_llm_rerank` 只读 `ranked_ids`，让模型顺带写 40 条理由
   纯属浪费 —— 对照实验：`40候选+reasons = 45.8s` / `40候选+仅ids = 10.6s`。
   输出 token 是自回归逐个生成的，多写的字全是实打实的等待时间。
2. **话术并发的线程安全前提。** `OpenAIClient.last_chat_degraded` / `last_chat_error` 必须是
   **线程局部**（`threading.local`）。否则线程 A 在 `chat()` 开头那次复位，会把线程 B 刚置上的
   "已降级"标记冲掉 —— 结果就是"真降级了却标成正常"，恰好是这条标记要防的事。
3. **服务进程不要继承 `HTTP_PROXY` / `HTTPS_PROXY`。** 若代理不通，每次 LLM 调用都会
   30s 超时 ×3 次重试，一次推荐能拖到 5 分钟 —— 表现就是"**一直卡在推荐中**"。
   直连实测 `chat 0.65s` / `embed 0.15s`；走坏代理是 30s 起。
   判断方法：看日志有没有 `Retrying request to /chat/completions`，
   或 `HTTPConnectionPool(host='127.0.0.1', port=<代理端口>): Read timed out`。
   启动前先确认：`env | grep -i proxy`。

前端的兜底（`web/app.js::onRecommend`）：按钮上**秒级计时**、240s **硬超时中止**、
失败原因**渲染进推荐卡片**（不再是只弹一个 toast）。这样即使后端真慢，用户也能分清
"正在跑"和"已经挂了"。

---

## 📁 产品库架构（纯本地）

```
data/products.json        ←  唯一产品数据源 (SSoT)
         │
         ├─ 权威字段（人工维护 / 产品系统同步，不会被任何外部行情覆盖）
         │    product_id / name / product_type / risk_level / min_investment /
         │    liquidity / is_principal_guaranteed / issuer / benchmark /
         │    status / first_seen_at / delisted_at / linked_concepts
         │    + 派生引擎字段 annualized_return_1y / max_drawdown_1y（读时摊平，落库剔除）
         │
         ├─ 多周期口径（returns / drawdowns / win_rates 的 m1,m3,m6,m12,ytd,since）
         │
         └─ 生命周期字段：上游下架 → status=inactive + delisted_at（**不删档**）
         │
         ▼
tools/local_data_source.py    LocalJSONDataSource（读取 + 热加载 + 写回）
         │
         ▼
tools/hybrid_data_source.py   HybridDataSource
         ├─ 默认 online_client=None → 纯本地模式，不发起任何网络请求
         ├─ 5 分钟缓存，reload_local() 可强制重读
         └─ 保留 OnlineDataClient 插件接口：传入自定义实现即可接回真实行情
```

**市场指数（`tools/market_index.py`）**
- 上证指数 / 深证成指 / 沪深300 / 创业板指 / 上证50 / 中证银行 / 上证国债指数
- **真实行情**：腾讯行情（`qt.gtimg.cn`，主）→ 新浪（备）→ akshare（可选），无需 API key
- 报价 60s 缓存 / 日线 6h 缓存，落盘 `data/market_indices_cache.json`；连续失败 3 次熔断 300s
- 降级链：实时 → 上次成功的缓存 → 内置演示快照；`source` / `source_label` / `is_realtime` 如实标注，前端照此显示
- 控制开关见 `LC_INDEX_*` 环境变量（`provider=local` 可强制回到确定性演示模式，单测用这个）

**产品业绩（`tools/product_performance.py`）**
- 由产品档案字段（年化收益 / 最大回撤 / 最新净值）确定性推导历史收益曲线
- 端点严格等于 `annualized_return_1y`（按月份折算），回撤幅度逼近 `max_drawdown_1y`
- 自动匹配同类基准：股票/混合 → 沪深300；债券/银行理财 → 中证银行；固收 → 上证国债指数
- 基准曲线取**真实指数行情**；产品曲线是演示数据（档案里没有逐日净值），前端已明确标注
- 返回体里 `meta` **只描述曲线自身**（`source=local-anchored-interpolation`、
  `is_realtime=false`、`synthetic=true`、`source_label=档案业绩插值还原`），
  行情/基准的来源单独放在 `meta.market_meta` —— 两者不混，避免拿"腾讯行情(实时)"
  的标签去描述一条插值还原的演示曲线

**不编造数据（全系统原则）**
- 有数据源就如实标注来源；**没有数据源就不返回那个字段**，而不是填一个常量充数
- 已知的两处历史遗留已清理：`market_context` 里的 `lpr_rate` / `cpi`（曾硬编码
  `3.45 / 2.1`，与真实口径不符，已摘除）、风险评分里的 `market_factor=0.5` 占位常量
- `tests/test_v2.py::TestNoFabricatedData` 与 `test_market_index.py` 的
  `test_explain_market_snapshot_drops_lpr` / `test_perf_endpoint_meta_not_marked_realtime`
  是这组约定的回归锁

**管理产品库（CLI）**
```bash
python scripts/manage_products.py list        # 列出（含 1y 收益）
python scripts/manage_products.py show P002   # 详情
python scripts/manage_products.py add P006 --name "高分红策略" --type mixed_fund --risk R3 \
      --issuer "XX基金" --return-1y 0.045 --drawdown 0.03 --nav 1.12 --scale 88.5
python scripts/manage_products.py remove P006
python scripts/manage_products.py refresh     # 重读本地库 + 打印指数快照
```

**环境变量**
| 变量 | 默认 | 说明 |
|------|------|------|
| `LC_PRODUCTS_JSON` | `data/products.json` | 本地产品库路径 |
| `LC_PORT` | `8765` | Web 服务端口 |
| `LC_LLM_ENABLED` | `0` | 设为 `1` 启用真实 LLM（需配 Key；兼容旧名 `LC_USE_REAL_LLM`） |
| `LC_LLM_API_KEY` | — | API Key（也认 `DASHSCOPE_API_KEY` / `OPENAI_API_KEY`） |
| `LC_LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容接口地址 |
| `LC_LLM_MODEL` | `gpt-4o` | 对话模型 |
| `LC_LLM_EMBED_MODEL` | `text-embedding-3-small` | 嵌入模型 |
| `LC_LLM_EMBED_DIM` | `0` | 嵌入维度，`0` = 服务商默认 |
| `LC_LLM_EMBED_BATCH` | `10` | 单次嵌入条数上限 |
| `LC_USE_CHROMA` | `0` | 设为 `1` 启用 Chroma 持久化向量库 |
| `LC_PS_ENABLED` | `0` | `1` = 服务内开启每日定时同步 |
| `LC_PS_PROVIDER` | `file` | 取数方式：`http`（接口开通后用） / `file`（过渡） / `mock` |
| `LC_PS_FILE_PATH` | — | `file` 模式的源文件（xlsx / csv / json） |
| `LC_PS_BASE_URL` / `LC_PS_PATH` | — | `http` 模式的接口地址与路径 |
| `LC_PS_AUTH_TYPE` / `LC_PS_AUTH_TOKEN` | `none` | 鉴权：`none` / `bearer` / `header` / `basic` / `query` |
| `LC_PS_RUN_AT_HOUR` | `6` | 每天几点跑（`interval_hours>=24` 时生效） |
| `LC_PS_SYNC_ON_STARTUP` | `0` | 服务启动时先同步一次 |
| `LC_PS_PRUNE` | `0` | `0` = 上游缺失即**下架**（保留档案）；`1` = 物理删除 |
| `LC_INDEX_PROVIDER` | `auto` | `auto` / `tencent` / `sina` / `akshare` / `local`（离线演示） |
| `LC_INDEX_OFFLINE` | `0` | `1` = 强制不联网（允许用上次成功的缓存） |
| `LC_INDEX_SYMBOLS` | — | 只展示指定指数（code 或 symbol，逗号分隔） |
| `LC_INDEX_CACHE_FILE` | `data/market_indices_cache.json` | 行情缓存路径 |

---

## 👤 客户数据（MySQL）

客户档案与行为事件**不在代码里**，存在本地 MySQL 的独立 schema（默认 `lc_recommend`）。

```
lc_recommend
├── customer             客户档案（客户号 / 姓名 / 年龄 / 人生阶段 / 风险等级 / 收入 / 资产 / 归属经理 / 测评时间）
├── customer_goal        投资目标（一对多：教育金 / 养老 / 应急 / 资本增值 …）
├── customer_holding     持仓明细（一对多：产品代码 + 持仓金额 + 首次持有日）
├── behavior_event       行为事件（view / search / compare / hold / purchase / complaint）
└── v_customer_overview  客户全景视图 —— 理财经理日常查询入口
```

独立 schema 的理由：产品是"静态知识库 + 定时同步"，客户是随时变动的交易/行为数据，
两者生命周期不同，混在一起会让权限与备份策略都难受。

### 初始化与灌数

```bash
python3 scripts/build_customer_db.py --init          # 建 schema + 4 表 + 1 视图（幂等，可重复跑）
python3 scripts/build_customer_db.py --seed          # 灌入客户与行为数据（表非空则跳过）
python3 scripts/build_customer_db.py --seed --force  # 清空重灌
python3 scripts/build_customer_db.py --check         # 只读校验：行数 + 产品 ID 引用完整性
```

`--seed` 前会校验**所有被引用的产品 ID 都真实存在于 `data/products.json`**，
对不上直接中止 —— 免得行为画像挂到不存在的产品上。

### 配置

```bash
LC_CUSTOMER_SOURCE=mysql      # mysql = 读真实库 | mock = 内置演示数据
LC_MYSQL_HOST=127.0.0.1
LC_MYSQL_PORT=3306
LC_MYSQL_USER=root
LC_MYSQL_PASSWORD=***         # 放在 .env（已在 .gitignore 里）
LC_MYSQL_DATABASE=lc_recommend
LC_MYSQL_CACHE_TTL=30         # 档案/行为的进程内缓存秒数
```

### 数据来源与降级

| 场景 | 行为 |
|------|------|
| `mysql` 且库可用 | 从 MySQL 读；`/api/runtime_mode` 的 `customer_source` = `mysql` |
| 配了 `mysql` 但连不上 | **ERROR 告警 + 回退内置演示数据**，来源标 `mysql-fallback`，服务照常可用 |
| `LC_CUSTOMER_SOURCE=mock` | 直接用内置演示数据（离线演示 / 单测用） |

降级**不静默**：真实来源在 `/api/runtime_mode` 的 `customer_source` / `customer_health`
（含客户数、查询次数、降级次数、最近一次错误）里实时反映。

### 客户查询的条数限制

`GET /api/users` 把"**命中总数**"和"**返回条数**"分开返回（`total` / `returned` / `truncated`）：

- 客户量到几千几万条时，按姓名或风险等级一筛就是成百上千条，不可能全铺给前端；
- 前端一次最多渲染 **20 条**，超出时在列表底部提示
  「共命中 N 位，仅显示前 20 位 —— 请补充客户号或姓名缩小范围」，而不是让人以为"就这么多"；
- 聚焦输入框**不会**列出全部客户（数据量大时既没用又会卡）；
- 客户号精确唯一，命中 0 或 1 条，永远不触发截断提示。

### 行为事件的时间语义

行为事件带 `event_time`，参与行为画像的**半衰期衰减**计算（默认 14 天）。
落库的时间戳是固定的，会随时间自然变旧 —— 这本来就是真实数据应有的表现。
需要"新鲜"的演示数据时重跑 `--seed --force` 即可。

---

## 🔄 产品库每日同步 + 全链路刷新

产品系统的接口**定下来之后**，只需改环境变量，不需要动代码。

### 1. 每日拉数 → 落库

```bash
# 服务内定时同步（进程内线程，每日 06:10，异常不会中断调度）
LC_PS_ENABLED=1 LC_PS_PROVIDER=http \
LC_PS_BASE_URL=https://product-system.example.com LC_PS_PATH=/api/v1/products \
LC_PS_AUTH_TYPE=bearer LC_PS_AUTH_TOKEN=xxxx LC_PS_RECORDS_PATH=data.list \
python api/server.py

# 或交给系统计划任务（不占用服务进程）
python scripts/sync_products.py run            # 拉数 + 落库 + 全链路刷新
python scripts/sync_products.py run --dry-run  # 只算变更清单，不写库
python scripts/sync_products.py run --notify http://localhost:8765   # 落库后通知服务端立即刷新
python scripts/sync_products.py health         # 连通性自检
python scripts/sync_products.py status         # 配置 + 库状态 + 同步历史
python scripts/sync_products.py backups        # 备份列表
python scripts/sync_products.py rollback <备份文件名>
python scripts/sync_products.py schedule       # 常驻定时同步（等价于服务内调度）
python scripts/sync_products.py from-excel <xlsx>   # 接口未通时用每日导出 Excel 过渡
```

接口不通时用 `file` 模式过渡（xlsx / csv / json 都吃），字段口径与最终接口一致，
届时只把 `LC_PS_PROVIDER` 改成 `http` 即可。

### 2. 落库的安全垫

- **先备份后写**：`data/backups/products-<时间戳>.json`，保留 14 份，可 `rollback`
- **原子替换**：写 `.tmp` → `fsync` → `os.replace`，读端不会看到半截文件
- **审计留痕**：`data/sync_audit.jsonl` 每行一次同步的完整报告
- **上游返回 0 条不清库**：宁可报错也不把产品库洗空
- **状态单调**：上游说"停售/下架" → `status=inactive` + `delisted_at`，**档案保留**（可审计、可回滚）
- **幂等**：同一份上游数据重复同步 → `changed=0`，不写库、不刷新、不产生多余备份

### 3. 全链路刷新（`tools/catalog_manager.py`）

产品库是 SSoT，但有 6 处派生状态不会自己更新。任何写库动作之后都接一次 `reload()`：

```
重读产品库 → 重建知识图谱 → 清空并重建向量索引 → 把新 kg 引用回填给编排器/匹配 Agent
          → 清空会话缓存（里面的推荐结果引用着老产品）
          → 校验客户持仓是否悬空（只报告，不自动改客户数据）
          → 刷新 runtime_mode / catalog_version
```

- **服务不重启也生效**：每个 `/api/*` 请求前做一次 `stat()`，发现产品库被改（定时脚本 /
  别的进程 / 手工 vim）就自动重挂一遍刷新链；代价只是一次 `stat()`
- **前端自动对齐**：`catalog_version` 是产品库内容指纹，前端每 60s 对一次，变了就重拉
  产品列表 / 筛选项 / 图谱 / 统计并重新渲染，产品经理不用手动点刷新
- **在售过滤**：默认检索、KG、向量库一律只含 `status=active` 的产品；下架产品
  仍可通过 `include_inactive=true` 查到（审计用）

### 4. 前端入口

顶部指数条右侧：`📥 同步产品库`（拉数 + 全链路刷新）、`🔄 刷新数据`（只重读本地库）、
`刷新行情`（绕过缓存拉一次指数）。指数条同时显示 `本地产品库 N 个在售（库内 M · 已下架 K）`
与 `上次同步 时间 · 新增 X · 下架 Y`，服务重启后从审计日志回读，不会误报"待首次运行"。

---

## 🛡 合规规则库（v0.10.0：从代码搬到 MySQL）

v0.10.0 之前 5 条合规规则是**代码里的常量**，改阈值要发版。现在它们住在
`lc_recommend.compliance_rule` 表里，产品经理能在界面上调 —— 但**判定逻辑仍然锁在代码里**。

### 为什么不能自由写条件表达式

规则 = **骨架（代码）+ 参数（数据库）**：

| | 存在哪 | 谁能改 | 举例 |
|---|---|---|---|
| **判定逻辑**（骨架） | `tools/rule_skeletons.py` 白名单 | 改代码 + 发版 | "客户风险等级 >= 产品风险等级" |
| **阈值 / 词表**（参数） | `compliance_rule.params` (JSON) | 界面可改 | `max_ratio=0.3`、`forbidden_words=[...]` |

如果允许在界面上拼表达式，就一定有一天会有人配出 `risk >= 3 OR TRUE` 这种把闸门
整个绕过去的规则，而且**看起来是"配置"而不是"改代码"，没人会去评审**。骨架模式把
"能改什么"从结构上限定死：界面上的表单是按 `params_schema` **动态生成**的
（int / ratio / str_list 三类），参数名、范围、单位全部来自代码，配不出语义错误的规则。

### 编辑权限：只有管理员

判定单点在 `tools/auth.can_edit_rules()`：**`role='admin'` 且 `can_manage_rules=1`**。

- 对非管理员，把 `can_manage_rules` 改成 1 **不生效**，一律按 0 处理
  （`scripts/manage_managers.py perm --manage-rules` 会直接拒绝并提示）；
- 管理员把它改成 0 = "冻结规则编辑"，服务照常跑，但没人能改规则；
- 后端的 403 与前端按钮显隐**共用这一个函数**，不会出现"按钮亮着但点下去 403"。

### 内置 5 条只能禁用，不能删除

`builtin=1` 的规则（RISK_MATCH / CONSERVATIVE_PROTECTION / LIQUIDITY_MATCH /
CONCENTRATION_LIMIT / NO_GUARANTEE）界面上是 `🔒 内置不可删`，删除接口返回 409。
理由很直白：**删空规则库 = 推荐完全不设防**，而那是一个看起来"系统正常"的状态。
真要停用请用"禁用"——它是显式的，且界面上会有醒目告警。

### 三级降级（绝不静默）

| `runtime_mode.rules.source` | 含义 | 界面表现 |
|---|---|---|
| `mysql` | 正常从库读 | 绿色提示条 |
| `builtin` | 显式配置 `LC_RULE_SOURCE=builtin`，只用代码内置 | 普通提示条，编辑入口隐藏 |
| `builtin-fallback` | **连不上库**，回落内置 | 红色"规则库降级"条 |
| `builtin-empty-guard` | **库为空 / 全部认不出来**，回落内置 | 红色"规则库降级"条 |

后两种是**降级** —— 此时在库里做的修改不会生效，所以必须让使用者一眼看见，否则会
出现"界面上 5 条规则整整齐齐，实际改了半天没人读"。空表在启动时会自动播种内置 5 条
（`LC_RULE_SEED_IF_EMPTY=1`，默认开）。

另有一条独立告警：**规则被全部禁用**（`enabled=0` 条）。它不是降级（这是使用者的显式
选择），但后果一样严重，界面文案会明确区分这两件事。

### 规则集为空 → 全量阻断（fail-closed，v0.11.1）

"全部禁用"只是告警还不够：此前**空规则集时 `evaluate_all` 返回空列表 → `has_blocking_violation`
恒为 False → 所有产品全部"合规通过"**，而这在界面上和一个健康的规则库长得一模一样。

现在 `ComplianceAgent` 增加了硬兜底：**本次评估没有任何一条启用规则（或规则集为空）时，
一律按全量阻断处理**，而不是静默放行。响应里同时带：

| 字段 | 含义 |
|------|------|
| `compliance_degraded` | `true` = 本次合规判定不可信 |
| `degraded_reason` | `no_enabled_rules` / `empty_rule_set` 等 |

前端会渲染成红色告警条。**这是刻意选的方向**：宁可"推荐被拦下来让人去查为什么"，
也不要"看起来通过了、其实没有规则在跑"。

### 配置

```bash
# .env
LC_RULE_SOURCE=mysql          # mysql(默认) | builtin
LC_RULE_AUTO_CREATE=1         # 自动建表
LC_RULE_SEED_IF_EMPTY=1       # 空表播种内置 5 条
```

建表脚本在 `scripts/init_customer_db.sql`（与 `tools/rule_store.py::RULE_DDL` 逐列一致）。
老库升级时 `manager` 表缺 `can_manage_rules` 列会自动补（`MySQLManagerStore._ADDED_COLUMNS`）。

### 验收

改完规则库相关逻辑后，**除单测外必须跑一次真实 HTTP 的端到端验收**（TestClient 走的是
进程内 ASGI，与浏览器实际路径差一层）：

```bash
python3 scripts/verify_rules_e2e.py          # 需服务已在跑
```

32 条断言：匿名 401 / 经理 403 / 管理员可改 / 越界参数 400 / 内置删除 409 /
自建增删 / 文案是否跟着参数变 / 降级来源是否如实上报。

---

## 🔧 替换为真实服务

所有外部组件都提供抽象基类与可替换实现：

### 1. 真实 LLM（OpenAI 兼容协议）

**一句话**：复制 `.env.example` 成 `.env`，填上 Key 就行。

```bash
cp .env .env
# 编辑 .env: 填 LC_LLM_API_KEY，确认 LC_LLM_ENABLED=1
pip install -r requirements.txt          # 需要 openai 包
python api/server.py
```

`.env` 的完整字段说明都在 `.env.example` 里（含注释），默认值已按**通义千问**填好：

| 变量 | 示例 | 说明 |
|------|------|------|
| `LC_LLM_ENABLED` | `1` | 总开关；`0`/未设 = 用内置 mock（离线可跑） |
| `LC_LLM_API_KEY` | `sk-xxx` | Key。也认 `DASHSCOPE_API_KEY` / `OPENAI_API_KEY` |
| `LC_LLM_BASE_URL` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 换服务商只改这里 |
| `LC_LLM_MODEL` | `qwen-plus` | 对话模型（`qwen-max` / `qwen-turbo`…） |
| `LC_LLM_EMBED_MODEL` | `text-embedding-v4` | 嵌入模型 |
| `LC_LLM_EMBED_DIM` | `1024` | 嵌入维度，留空 = 服务商默认 |
| `LC_LLM_EMBED_BATCH` | `10` | 单次嵌入条数上限（通义千问硬上限就是 10） |

**其他服务商**（同为 OpenAI 协议，只改 `LC_LLM_BASE_URL` + 模型名）：

| 服务商 | base_url | 对话 / 嵌入 |
|--------|----------|-------------|
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` / `text-embedding-v4` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` / ⚠️ 无嵌入接口 |
| Kimi | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` / ⚠️ 无嵌入接口 |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` / `text-embedding-3-small` |

> 服务商没有嵌入接口时，嵌入调用会失败并**自动回退到内置哈希词袋向量**（维度自动对齐，
> 不会把向量库搞坏）。此时对话仍是真实模型。悬停界面左上角徽章可以看到
> 「嵌入降级 N 次」的提示。

**安全与降级**
- `.env` 已在 `.gitignore` 里，**不会**被提交。
- 没配 Key / 配了开关但漏了 Key → 启动时打 ERROR 并回落 mock，系统照常能跑。
- 对话或嵌入调用失败 → 单次自动重试 + 指数退避，最终降级到 mock，
  **不会把 500 抛给前端**。降级次数记录在 `/api/runtime_mode` 的 `llm_health` 里
  （该字段**实时**读取，不是启动快照）。
- **降级不静默**：每条推荐理由都带 `source` 标记 —— `llm`（真模型生成）/
  `llm_fallback`（模型调用失败）/ `rule`（模型输出无法解析）/ `mock`（压根没接模型）。
  凡不是真模型写的，推荐卡片上会直接显示「⚠️ 降级生成」角标并附原因。
  降级话术不允许冒充模型结论。
- **Chroma 起不来不会拖垮服务**：目录不可写 / 磁盘满 / sqlite 损坏时自动退回内存库
  （`vector_store` 显示 `in-memory-fallback`），启动日志里有明确告警。
  ⚠️ 内存库每次重启都要重新嵌入全部产品，会产生调用费用。
- **测试进程永远不读 `.env`**（`tools/env_loader.py` 里检测到 pytest 直接跳过），
  所以 649 个用例不会真的去拨外部 API；账号库与登出撤销名单也一律落到 `/tmp`。


### 2. 持久化向量库（Chroma）
```bash
LC_USE_CHROMA=1 LC_VECTOR_DIR=./vector_db python api/server.py
```
需安装 `pip install chromadb`。启动时自动往里灌入产品向量；同样支持降级到 InMemory。

灌库不是每次都做：`vector_db/index_manifest.json` 记着上次灌的是什么（产品库指纹 /
嵌入模型 / 维度 / 条数），四项全对得上就**跳过重新嵌入** —— 否则每次改代码、重启都要
真实调用十几次嵌入接口（花钱且拖慢就绪）。改了产品库或换了嵌入模型会自动判定并重灌；
换了嵌入维度则自动重建 collection（不会留下一个读不出东西的空库）。

### 3. 接回真实行情（可选）
```python
# tools/online_data.py 保留了 OnlineDataClient 抽象 + MockOnlineClient
# 只要实现 fetch_one，并把它传给 HybridDataSource 即可, 上层 API 无需改动:
HybridDataSource(local=local_source, online_client=MyRealMarketClient())
```

- **客户数据**：`tools/data_source.py` → 实现 `BaseDataSource`，可对接真实 CRM / 核心系统。
- **知识图谱**：`models/knowledge_graph.py` 的 `to_dict()` 可直接导出给 `vis-network` / `Cytoscape` / `G6` 渲染；
  **展示层**另有 `tools/kg_view.py` 做"产品线 › 系列 › 产品"三级投影（机构节点移出展示、按区分度筛掉高频概念、
  按产品线/系列聚合），它**只读不写** —— `state.kg` 始终是 agent 召回用的全量图。

---

## 🚦 生产部署红线（v0.11.1 起由启动自检强制）

这些不是"建议"，是**启动时会拦下来**的项 —— 因为它们一旦配错，系统会安静地
给出看起来正常、实际不合规的结果。跑 `python3 -c "from config import describe; print(describe())"`
可以看到当前配置的全部判定。

| 红线 | 行为 | 怎么解除 |
|------|------|----------|
| **多 worker / 多进程部署** | 默认**抛错，启动失败** | 限流、推荐闸门、登录锁定、登出撤销名单、推荐会话、内存向量库**全是进程内实现**，多进程会让它们集体失效且不报错。真要把状态外置了，再显式设 `LC_ALLOW_MULTI_WORKER=1` |
| **对外监听但 Cookie 不 Secure** | 自检报 ERROR | 依据是"是否真的终结了 TLS"而不是"监听地址是不是 localhost"。设 `LC_AUTH_COOKIE_SECURE=1`（HTTPS 反代场景） |
| **配了可信身份头但没配代理白名单** | 自检报 ERROR | `LC_AUTH_TRUSTED_HEADER` 必须与 `LC_AUTH_TRUSTED_PROXIES` 同时给；且**运行时**还会再校验请求来源 IP 是否在白名单内 —— 只配头不配白名单等于任何人都能伪造管理员身份 |
| **推荐超时小于 LLM 预算** | 自检报 WARNING | `LC_RECOMMEND_TIMEOUT` 默认 300s（一次推荐 ≈ 7 次 LLM 调用），小于 `单次 LLM 超时 × 7` 就**必然**超时 |

另有两条与"信息泄露"有关的约定：

- **`/products/status` 与 `/stats` 对无产品库管理权的人不再返回服务器绝对路径**
  （`product_file` / `backup_dir` / `audit_path` 等）。此前 `/runtime_mode` 摘了、
  另外两个口子在漏 —— 同一个信息换个门出去等于没脱敏。判据是 `can_manage_products`，
  与"能看多少客户"（`customer_scope`）分开判。
- **审计日志 `data/admin_audit.jsonl` 含操作人 IP 与工号**，请确保文件权限收敛
  （建议 `chmod 600`，与 `.env` 同口径）。

### 适当性与展示口径（v0.11.1 两条硬约束）

1. **风险测评结果是硬上限**：`final_risk_level` 同时被召回过滤与 `RISK_MATCH` 判定消费。
   此前"客户说一句要高收益"就能把它抬高，于是**召回与合规同时放宽**。
   现在客户自述与行为信号**只能向下收紧**；自述高于测评时不禁声，而是
   在响应里置 `needs_review=true` + `declared_above_assessment=true` 并写入合规告警，
   让人去重新测评，而不是悄悄封顶。
2. **收益一律带展示口径**：147 只产品里没有一只带 `annualized_return_1y` 原始字段，
   全部由 `m12 → ytd → since → m6 → current` 派生。因此卡片必须同时给出
   `display_period`（近1年 / 今年以来 / 成立以来），**缺数据显示"未提供"而不是 `0.00%`**
   —— 把"没有数据"渲染成 0 在客户面前就是一次失实陈述。

---

## 🧰 开发约定
- 采用 `AgentContext.shared_state` 作为 Agent 间共享数据的契约（而非直接传参）。
- **shared_state 契约**定义在 `agents/contracts.py`，每个 Agent 声明 `READS/WRITES`（前端契约面板已在 v0.5 下线，契约仍是 Agent 间数据流规范）。
- 规则引擎支持 `有效起始/截止时间`，便于合规规则的定时生效。
- 所有子包均有 `__init__.py`，可 `from tools.llm_client import ...` 方式导入。
- 前端配色遵循国内市场习惯：**涨/收益为正 → 红，跌 → 绿**。

---

## 📌 License
仅供学习 / 演示使用。金融场景上线前请务必接入真实数据源、真实 LLM 与经监管审核的合规规则。
