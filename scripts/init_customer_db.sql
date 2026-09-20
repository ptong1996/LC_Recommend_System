-- ============================================================================
-- LC_Recommend_System — 客户域 schema 初始化
-- ----------------------------------------------------------------------------
-- 目标库 : lc_recommend  (本地 MySQL 8.0)
-- 用途   : 客户档案 / 投资目标 / 持仓 / 行为事件 的唯一权威存储。
--          理财经理查询客户数据时, 直接查这里的表即可。
--          v0.9.0 起还包含: manager (登录账号) / admin_audit (管理操作审计)。
--
-- 设计说明
--   1. 与 products.json(产品库) 分离: 产品是"静态知识库 + 定时同步",
--      客户是"交易/行为数据", 两者生命周期不同, 因此独立 schema。
--   2. 一对多关系拆表 (goal / holding), 便于按目标或按产品反查客户,
--      例如 "哪些客户持有 X 产品" 或 "哪些客户目标是教育金"。
--   3. 行为事件表保留 product_ids / payload 两个 JSON 列, 用来承载
--      compare(多产品) 等变长结构，单产品事件走 product_id 列建索引。
--   4. 所有表 InnoDB + utf8mb4, 支持中文客户名与事务。
--
-- 幂等: 全部 IF NOT EXISTS, 可重复执行。
-- 执行: python3 scripts/build_customer_db.py --init
-- ============================================================================

CREATE DATABASE IF NOT EXISTS `lc_recommend`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_0900_ai_ci;

USE `lc_recommend`;

-- ---------------------------------------------------------------------------
-- 1. 客户档案
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `customer` (
  `user_id`              VARCHAR(16)      NOT NULL                 COMMENT '客户号',
  `name`                 VARCHAR(32)      NOT NULL                 COMMENT '客户姓名',
  `age`                  TINYINT UNSIGNED                          COMMENT '年龄',
  `life_stage`           VARCHAR(32)                               COMMENT '人生阶段: early_career / family_growth / pre_retirement / retired',
  `risk_level`           VARCHAR(8)       NOT NULL                 COMMENT '风险承受等级 PR1~PR5',
  `monthly_income`       DECIMAL(14,2)                             COMMENT '月收入(元)',
  `total_assets`         DECIMAL(16,2)                             COMMENT '在我行金融资产合计(元)',
  `last_risk_assessment` DATETIME                                  COMMENT '最近一次风险测评时间(超 365 天会被提示重新评估)',
  `manager_id`           VARCHAR(16)                               COMMENT '归属理财经理工号',
  `status`               TINYINT          NOT NULL DEFAULT 1       COMMENT '1=有效客户 0=已销户',
  `created_at`           DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`           DATETIME         NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`user_id`),
  KEY `idx_customer_risk`    (`risk_level`),
  KEY `idx_customer_stage`   (`life_stage`),
  KEY `idx_customer_manager` (`manager_id`),
  KEY `idx_customer_name`    (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户档案';

-- ---------------------------------------------------------------------------
-- 2. 投资目标 (一对多)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `customer_goal` (
  `id`         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`    VARCHAR(16)     NOT NULL COMMENT '客户号',
  `goal`       VARCHAR(32)     NOT NULL COMMENT '目标代码: education_fund / retirement_fund / emergency_fund / capital_growth / steady_income / wealth_preservation / house_fund / marriage_fund / big_purchase',
  `sort_order` TINYINT         NOT NULL DEFAULT 0 COMMENT '展示顺序',
  `created_at` DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_goal_user` (`user_id`, `goal`),
  KEY `idx_goal_code` (`goal`),
  CONSTRAINT `fk_goal_customer` FOREIGN KEY (`user_id`)
    REFERENCES `customer` (`user_id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户投资目标';

-- ---------------------------------------------------------------------------
-- 3. 持仓明细 (一对多)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `customer_holding` (
  `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`        VARCHAR(16)     NOT NULL COMMENT '客户号',
  `product_id`     VARCHAR(32)     NOT NULL COMMENT '产品代码(对应 data/products.json 的 product_id)',
  `holding_amount` DECIMAL(16,2)            COMMENT '持仓金额(元)',
  `hold_since`     DATE                     COMMENT '首次持有日期',
  `status`         TINYINT         NOT NULL DEFAULT 1 COMMENT '1=持有中 0=已赎回',
  `created_at`     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_holding_user_product` (`user_id`, `product_id`),
  KEY `idx_holding_product` (`product_id`),
  CONSTRAINT `fk_holding_customer` FOREIGN KEY (`user_id`)
    REFERENCES `customer` (`user_id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户持仓明细';

-- ---------------------------------------------------------------------------
-- 4. 行为事件
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `behavior_event` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`     VARCHAR(16)     NOT NULL COMMENT '客户号',
  `event_type`  VARCHAR(24)     NOT NULL COMMENT 'view / search / compare / hold / purchase / complaint / income_update',
  `event_time`  DATETIME        NOT NULL COMMENT '事件发生时间(参与半衰期 14 天的兴趣衰减计算)',
  `product_id`  VARCHAR(32)              COMMENT '关联产品(单产品事件)',
  `product_ids` JSON                     COMMENT '关联产品列表(compare 等多产品事件)',
  `query`       VARCHAR(255)             COMMENT '搜索关键词(search 事件)',
  `payload`     JSON                     COMMENT '扩展字段',
  `created_at`  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_event_user_time` (`user_id`, `event_time`),
  KEY `idx_event_type`      (`event_type`),
  KEY `idx_event_product`   (`product_id`),
  CONSTRAINT `fk_event_customer` FOREIGN KEY (`user_id`)
    REFERENCES `customer` (`user_id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='客户行为事件';

-- ---------------------------------------------------------------------------
-- 5. 推荐审计日志 — 每次推荐结果(含理由/合规结论/组合)落库, 供审计与回溯
--    故意不加 FK 到 customer: 推荐日志的 user_id 可能是联调/演示用的临时
--    客户号, 不一定存在于 customer 表; 强制 FK 会让这类推荐写入失败, 反而
--    让审计漏记。完整性由应用层保证 (写入失败不阻塞推荐, 仅告警)。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `recommendation_log` (
  `id`                 BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `session_id`         VARCHAR(16)     NOT NULL COMMENT '推荐会话 ID(orchestrator 生成, 8 位)',
  `user_id`            VARCHAR(16)     NOT NULL COMMENT '客户号',
  `user_query`         VARCHAR(500)             COMMENT '用户原始自然语言 query',
  `intent_goal`        VARCHAR(32)              COMMENT '识别出的投资目标',
  `final_risk_level`   VARCHAR(8)               COMMENT '本次评估最终风险等级 PR1~PR5',
  `success`            TINYINT         NOT NULL DEFAULT 0 COMMENT '1=推荐成功 0=失败/降级',
  `recommend_count`    TINYINT         NOT NULL DEFAULT 0 COMMENT '最终推荐产品数',
  `total_time_ms`      DECIMAL(12,2)             COMMENT '端到端耗时(毫秒)',
  `recommendations`    JSON                     COMMENT '完整推荐列表(含理由/分数/渠道)',
  `compliance_report`  JSON                     COMMENT '合规审查结论(通过/拦截/警告)',
  `portfolio`          JSON                     COMMENT '组合配置(桶权重/持仓)',
  `behavior_boosted`   JSON                     COMMENT '行为增强命中的产品 ID 列表',
  `source`             VARCHAR(24)              COMMENT '话术来源: llm / llm_fallback / rule / mock',
  `created_at`         DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_recsession` (`session_id`),
  KEY `idx_reclog_user_time` (`user_id`, `created_at`),
  KEY `idx_reclog_goal`      (`intent_goal`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='推荐审计日志(每次推荐结果落库)';

-- ---------------------------------------------------------------------------
-- 6. 理财经理账号 (v0.9.0) — 登录用
--    · 只存 PBKDF2-SHA256 口令哈希, 绝不存明文 (tools/auth.hash_password);
--    · 一个工号对应一位经理, 客户档案的 manager_id 指向它 —— 行级数据权限
--      ("经理只能看到自己名下客户") 就建立在 customer.manager_id = 登录工号 上。
--    · v0.9.1 起**权限也在这张表里**: customer_scope (能看哪些客户) /
--      can_manage_products (能否管产品库) / can_manage_rules (能否改合规规则库)。
--      role 只是建号时的权限模板, 判定一律读这几列 ——
--      改权限就是改数据, 立即生效, 不用改代码。
--    · can_manage_rules 自 v0.10.0 起**只有 admin 生效**(见 tools/auth.can_edit_rules):
--      管理员对该列显式置 0 可"冻结规则编辑", 但对非管理员置 1 不生效, 一律按 0 处理。
--    · 不做自助注册: 账号由管理员用 scripts/manage_managers.py 下发
--      (建号 add / 改密 passwd / 改权限 perm)。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `manager` (
  `manager_id`    VARCHAR(16)  NOT NULL                 COMMENT '理财经理工号(登录名)',
  `name`          VARCHAR(32)  NOT NULL                 COMMENT '姓名',
  `role`          VARCHAR(16)  NOT NULL DEFAULT 'manager' COMMENT '账号类型/权限模板: manager=理财经理 / admin=管理员',
  `customer_scope` VARCHAR(8)  NOT NULL DEFAULT 'self'  COMMENT '客户数据范围: self=仅本人名下 / all=全部客户',
  `can_manage_products` TINYINT NOT NULL DEFAULT 0      COMMENT '1=可管理产品库(reload/sync/import/rollback)',
  `can_manage_rules`    TINYINT NOT NULL DEFAULT 0      COMMENT '1=可编辑合规规则库(仅 admin 账号生效, v0.10.0)',
  `status`        TINYINT      NOT NULL DEFAULT 1       COMMENT '1=启用 0=停用(登录直接拒绝)',
  `password_hash` VARCHAR(255) NOT NULL                 COMMENT 'PBKDF2-SHA256 口令哈希(绝不明文)',
  `last_login_at` DATETIME                              COMMENT '最近一次登录时间',
  `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`manager_id`),
  KEY `idx_manager_role` (`role`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='理财经理账号';

-- ---------------------------------------------------------------------------
-- 7. 管理操作审计 (v0.9.0) — 谁在什么时候动了产品库
--    reload / sync / rollback / import 都是破坏性操作, 必须能回答"是谁改的"。
--    与 recommendation_log 分工不同: 那张是"给客户出了什么方案",
--    这张是"谁改了系统"。应用层写入失败不阻塞操作本身 (仅告警)。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `admin_audit` (
  `id`         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `manager_id` VARCHAR(16)     NOT NULL COMMENT '操作人工号',
  `action`     VARCHAR(48)     NOT NULL COMMENT '动作: products.reload / products.sync / ...',
  `target`     VARCHAR(255)             COMMENT '操作对象(产品库版本/备份名/文件名)',
  `detail`     JSON                     COMMENT '请求参数与结果摘要',
  `client_ip`  VARCHAR(64)              COMMENT '来源 IP (取自 X-Forwarded-For)',
  `created_at` DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_audit_manager_time` (`manager_id`, `created_at`),
  KEY `idx_audit_action`       (`action`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='管理操作审计';

-- ---------------------------------------------------------------------------
-- 8. 客户全景视图 — 理财经理日常查询入口
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW `v_customer_overview` AS
SELECT
  c.`user_id`                                AS 客户号,
  c.`name`                                   AS 姓名,
  c.`age`                                    AS 年龄,
  c.`risk_level`                             AS 风险等级,
  c.`total_assets`                           AS 总资产,
  c.`monthly_income`                         AS 月收入,
  c.`manager_id`                             AS 理财经理,
  (SELECT COUNT(*) FROM `customer_goal`    g WHERE g.`user_id` = c.`user_id`) AS 目标数,
  (SELECT COUNT(*) FROM `customer_holding` h WHERE h.`user_id` = c.`user_id` AND h.`status` = 1) AS 持仓数,
  (SELECT COUNT(*) FROM `behavior_event`   e WHERE e.`user_id` = c.`user_id`) AS 行为事件数,
  (SELECT MAX(e.`event_time`) FROM `behavior_event` e WHERE e.`user_id` = c.`user_id`) AS 最近活跃时间,
  c.`last_risk_assessment`                   AS 最近风险测评
FROM `customer` c
WHERE c.`status` = 1;

-- ---------------------------------------------------------------------------
-- 9. 合规规则库 (v0.10.0) — 规则可编辑, 但判定逻辑不可编辑
--    · 架构: **骨架(skeleton) + 参数(params)** 两段式。
--      骨架是 Python 里的白名单函数(tools/rule_skeletons.py), 决定"怎么判";
--      参数是本表里的 JSON, 决定"阈值多少" —— 例如
--          {"max_risk_num": 3, "min_hold_days": 30, "banned_words": [...]}
--      这样产品经理能调阈值, 但**拼不出语义错误的条件表达式**, 因为根本没有表达式。
--    · builtin=1 的 5 条内置规则(RISK_MATCH / CONSERVATIVE_PROTECTION /
--      LIQUIDITY_MATCH / CONCENTRATION_LIMIT / NO_GUARANTEE)
--      **只能禁用(enabled=0), 不能删除** —— 防止把合规闸门删空。
--    · 本表为空时, 服务启动会自动播种内置 5 条 (config: LC_RULE_SEED_IF_EMPTY);
--      连不上库或读不出可用规则时, 回落到代码里的内置规则并**显式标注降级**
--      (runtime_mode.rules.source = builtin-fallback / builtin-empty-guard)。
--    · 编辑权限只有管理员: role='admin' 且 can_manage_rules=1
--      (tools/auth.can_edit_rules)。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `compliance_rule` (
  `rule_id`         VARCHAR(48)  NOT NULL                  COMMENT '规则标识(内置沿用 RISK_MATCH 等原名)',
  `name`            VARCHAR(64)  NOT NULL                  COMMENT '规则名称',
  `description`     VARCHAR(255) NOT NULL DEFAULT ''       COMMENT '一句话说明',
  `skeleton`        VARCHAR(48)  NOT NULL                  COMMENT '判定骨架(代码白名单, 决定逻辑)',
  `params`          JSON         NOT NULL                  COMMENT '骨架参数(可编辑的阈值/词表)',
  `severity`        VARCHAR(8)   NOT NULL DEFAULT 'warning' COMMENT 'block/warning/info',
  `enabled`         TINYINT      NOT NULL DEFAULT 1        COMMENT '1=参与评估',
  `source`          VARCHAR(128) NOT NULL DEFAULT ''       COMMENT '依据出处; 空=内部经验值',
  `builtin`         TINYINT      NOT NULL DEFAULT 0        COMMENT '1=内置(可禁用,不可删除)',
  `sort_order`      INT          NOT NULL DEFAULT 100      COMMENT '展示顺序',
  `effective_from`  DATETIME     NULL                      COMMENT '生效起(NULL=立即)',
  `effective_until` DATETIME     NULL                      COMMENT '生效止(NULL=长期)',
  `error_message`   VARCHAR(255) NOT NULL DEFAULT ''       COMMENT '违规提示文案(空=按骨架渲染)',
  `updated_by`      VARCHAR(32)  NOT NULL DEFAULT ''       COMMENT '最后修改人工号',
  `updated_at`      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                                 ON UPDATE CURRENT_TIMESTAMP COMMENT '最后修改时间',
  PRIMARY KEY (`rule_id`),
  KEY `idx_rule_enabled` (`enabled`),
  KEY `idx_rule_skeleton` (`skeleton`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci COMMENT='合规规则库(骨架固定,参数可编辑)';

-- 老库升级备注: MySQL 8.0 无 "ADD COLUMN IF NOT EXISTS", 重复执行会报 1060,
-- 可忽略。应用层启动时也会按 tools/auth.MySQLManagerStore._ADDED_COLUMNS 幂等补列。
--   ALTER TABLE `manager` ADD COLUMN `can_manage_rules` TINYINT NOT NULL DEFAULT 0
--     COMMENT '1=可编辑合规规则库(仅 admin 账号生效, v0.10.0)'
--     AFTER `can_manage_products`;

