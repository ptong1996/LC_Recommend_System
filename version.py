"""系统版本号 —— 单一事实来源 (single source of truth).

**改版本只改这一个文件**, 其它地方一律从这里取, 避免出现
"包根写 0.2.0、API 写 0.7.0" 这种对不上的情况:

    __init__.py      →  from version import __version__      (包对外版本)
    api/server.py    →  APP_VERSION = __version__            (FastAPI app.version)
    api/routes.py    →  GET /api/health 回显 __version__     (运行时自证)
    README.md        →  顶部版本行                            (文档)
"""
from __future__ import annotations

__version__ = "0.11.1"

# 版本代号 — 与 README 副标题、api/routes.py 模块注释保持一致
VERSION_NAME = "产品经理版"

# 0.11.0 (2026-09-17): 生产就绪修复轮 —— 2 个 P0（事件循环阻塞）+ 11 个 P1。
# **对外可见的行为变化**（所以版本号必须动）:
#   · 推荐响应新增 semantic_source / semantic_error; 嵌入不可用时改为 503 而非静默降级
#   · /api/users 响应新增 hint / degraded; /api/runtime_mode 的 customer_source
#     在取数失败时变 "mysql-degraded"
#   · get_holdings() 默认 strict=True (失败抛错, 不再返回 [])
#   · 前端 index.html 资源版本 ?v=43
# 顶栏 #version-badge 显示的是**后端进程**的版本: 重启前它不会变成 0.11.0。

# 0.11.1 (2026-09-17): 第二轮审查的 1 个 P0 + 12 个 P1 —— 本轮问题全是
# "服务活着但答案是错的": 风险档位 / 收益口径 / 合规规则 / 界面残留数据。
# **对外可见的行为变化**（所以版本号必须动）:
#   · P0-1 风险等级不再被客户口述抬高: 自述高于测评时按测评档位**封顶**,
#     并在响应里带 needs_review / declared_above_assessment
#   · P1-2 规则库的违规词表真正作用到话术审查 (此前改了一点用都没有)
#   · P1-3 规则全禁用/规则集为空 → 合规闸门 fail-closed 全量阻断, 响应带
#     compliance_degraded / degraded_reason
#   · P1-4 缺风险等级 → 取最严档 PR1 (此前是 PR2, 库内 101 只产品受影响)
#   · P1-1 收益一律带展示口径 (display_period), 缺数据返回 null 而非 0
#     (前端渲染成 "—" 而不是 "0.00%"); 推荐卡片新增 display_period 字段
#   · P1-11 /products/status 与 /stats 对无产品库管理权的人不再回绝对路径
#   · P1-12 检测到多 worker 部署默认**阻断启动** (LC_ALLOW_MULTI_WORKER=1 可显式放行)
#   · P1-7 / P1-8 启动自检加严: TLS 终结场景 Cookie 必须 Secure;
#     可信身份头必须配 trusted_proxies 才生效 (运行时也校验来源 IP)
#   · 前端 index.html 资源版本 ?v=44
# 顶栏 #version-badge 显示的是**后端进程**的版本: 重启前它不会变成 0.11.1。

# 对外展示用的一行 (CLI banner / 健康检查)
VERSION_LINE = f"v{__version__} ({VERSION_NAME})"
