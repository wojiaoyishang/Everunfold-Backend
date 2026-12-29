# Everunfold 三仓审计与优化 Todo

- [x] 2026-12-29 Cloudflare 插件支持区域诊断、按类型搜索公开内容、按绑定版本校验并手动清理指定路径。

- [x] 2026-12-27 发布快照复用、回执摘要、投递租约恢复、术语索引与媒体批查、通知派发拆分。见 [ADR 0209](../decisions/0209-release-references.md)、`tests/test_delivery_references.py` 和 `tests/test_publication_receipts.py`。

- [x] 2026-12-27 术语关联公开文章、页面标签和按篇追加标签。见 `tests/test_glossary_articles.py`、`tests/test_managed_pages.py` 和 `tests/test_content_management.py`。

- [x] 2026-12-27 术语标签与双向关联、文章及术语 AI 标签建议。见 `tests/test_glossary_tags.py`、`tests/test_ai_writing.py`。

审计日期：2026-11-29。后端 `83069aa`，前端 `0b9703e`，独立部署程序 `c14cd10`。这是待办清单，不是已发布功能。每项只在负责仓库勾选；完成时附上测试或验收记录。

## 仓库文章同步

- [x] 按分支和路径把 GitHub、Gitee 的 Markdown 导入草稿，保留人工编辑和公开版本。[使用说明](../source/usage/extensions.rst) · [同步回归](../../tests/test_git_blog_sync_engine.py)

## 登录

- [x] 密码和二步验证支持记住登录 30 天，会话与 Cookie 共用截止时间。

## 节点状态

- [x] 节点选择器可获取成功同步的直连 IP，服务端从连接读取，忽略转发头，旧客户端沿用原响应。

## 阅读联调演示

- [x] 删除模拟接口并发布真实阅读计数契约。

## 首页摘要字体

- [x] 将首页摘要媒体字体加入主题设置契约和节点投递。

## 字体预览与跨域访问

- [x] 为后台提供字体原件路径，支持版本化维护可信来源并对 API 请求即时应用。

## 从哪里开始

- [x] 媒体上传前可读取已启用插件注册的步骤；逐文件回执保留等待和跳过的状态。

- [x] **登记与扩展后台通用设置。** 发布受节点、构建、会话和修订约束的目录与字段接口，媒体同步发送端已接入。[作者指南](../development/general-settings.md) · [隔离事务回归](../../tests/test_general_settings.py)。

- [x] **媒体同步免单独配置。** 按[ADR 0197](../decisions/0197-paired-media-sync.md)复用节点配对、报告真实接收状态，并对所选节点提供手动补扫；[跨端回归](../../tests/test_paired_media_flow.py)使用临时 PostgreSQL 和实际前端接收器验证落盘、事务与租约。此项不替代下方其他待办。
- [x] **显示发送配置并支持节点接收位置和资源路径。** [ADR 0198](../decisions/0198-media-sync-receiver-settings.md)保留配对投递，目录变化时重新投递已确认对象；[交接状态](STATUS.md)记录 PostgreSQL 与 Node 的隔离实测。
- [x] **避免媒体状态在跨版本升级时被客户端拒绝。** [ADR 0199](../decisions/0199-media-sync-api-compatibility.md)保留旧状态接口，新客户端显式读取完整配置；[定向测试](../../tests/test_media_mirror_settings.py)覆盖响应和管理员权限。
- [x] **增设按节点全量投递与实况。** [ADR 0200](../decisions/0200-media-mirror-full-sync.md)区分已入队和接收确认；[配对回归](../../tests/test_paired_media_flow.py)验证已确认文件重传、真实接收目录与独立节点范围。生产未迁移。
- [x] **修复管理员读取媒体同步进度时误报无权限。** 补登记进度读取与全量同步路由；[HTTP 回归](../../tests/test_media_mirror_settings.py)通过真实鉴权依赖验证会话、角色和 CSRF，不放宽非管理员或 API Key 权限。
- [x] **媒体 CDN 公网前缀直接拼接对象键。** [ADR 0201](../decisions/0201-media-cdn-public-prefix.md)区分公网重定向与后端回源；[HTTP 回归](../../tests/test_cdn_settings.py)覆盖已保存配置、旧配置与缺失文件。
- [x] **公开投影区分主题与媒体库 CDN。** 按[ADR 0202](../decisions/0202-public-resource-cdn-projection.md)发布 `settings-v1` 1.68.0；[回归](../../tests/test_cdn_settings.py)验证两类规则独立投递和站点设置写入边界。
- [x] **验证新上传自动同步。** [配对回归](../../tests/test_paired_media_flow.py)验证同事务入队、无需补扫和实际落盘；[交接状态](STATUS.md#2026-11-30-媒体-cdn-路径与上传后投递)记录真实 Scheduler 与 Worker 的隔离时延。
- [x] **新上传等待该文件的镜像回执。** [ADR 0203](../decisions/0203-media-upload-workflow.md)和[配对回归](../../tests/test_paired_media_flow.py)覆盖逐文件确认、等待、警告与回滚；既有数据库需显式迁移。
- [x] **首次登记的后端插件默认停用。** [登记事务回归](../../tests/test_backend_plugins.py)覆盖旧禁用名单、新允许名单、同 ID 重装、投递和回滚；不改变已登记插件的启停。

| 负责仓库 | 待办 | 第一件事 |
| --- | --- | --- |
| Everunfold-Deploy | [DEP-01 至 DEP-09](https://github.com/wojiaoyishang/Everunfold-Deploy/blob/main/docs/handoff/optimization-todo.md) | 在具备用户级 systemd 的隔离机完成原生首次启动验收，再验证候选版本就绪与恢复。 |
| Everunfold-Backend | 本页 BE-01 至 BE-05、跨仓 QA-01 | BE-01 至 BE-05 已完成。QA-01 跟踪服务级持续验收和遗留测试的严格类型检查。 |
| Everunfold-Frontend | [前端清单及验收记录](https://github.com/wojiaoyishang/Everunfold-Frontend/blob/main/docs/handoff/optimization-todo.md) | FE-01 至 FE-05 已完成，后续优化和浏览器验收见前端清单。 |

三个独立检出的清单位置都是 `docs/handoff/optimization-todo.md`。上表的跨仓链接对应各仓 `main`，本地交付不依赖推送。

原始审计用 P0 标记已核实的正常流程阻断，P1 标记影响正确性或常用工作流的问题，P2 标记可以随后交付的维护改进。当前优先项见上表，详细验收条件由各仓清单维护。

## 2026-11-29 审计范围与证据

- 盘点 Git 跟踪的后端 `app/` 下 350 个 Python 文件、前端 `src/` 下 1,031 个 TS/TSX 文件、统一部署 `deploy/` 下 20 个 Python 文件。另读了三个 setup 入口、Docker/原生执行器、锁文件、测试和 CI。数字是盘点范围，不代表逐行审过每个文件。
- 沿实际调用核对了配置保存、构建、停止、就绪、配对；两端插件的发现、登记、独立构建和加载；后台保存、错误及权限状态。保留已有效的机制：已存在的库显式迁移、插件按稳定 ID 登记、后端发布契约、前端宿主和插件分开构建。本次比对的 16 个前端锁定 Schema 与后端工作树按 LF 归一后的 SHA256 全部一致。
- 本轮只做源码审计、定向检查和文档交付。没有操作线上实例或 WordPress 备份，没有把历史验收当成本轮实测。Docker 容器全流程、真实数据库迁移及前台视觉验收均不在本次通过项内。

## 后端 Todo

- [x] **AOCI · 后端代码卷完整索引。** 991 个受管对象均已写入，AOCI 终态结构及治理校验通过，无剩余候选。范围与机器证据见 [STATUS](STATUS.md#2026-11-30-后端-aoci-索引首建)；不代表已检查运行数据库，也不替代业务验收。
- [x] **BE-01 · P1 · 让 API 和部署助手对迁移就绪给出同一个答案。** [运行时](../../app/core/database.py#L39)现在与[预检](../../deploy/config_probes.py#L68)都要求版本集合仅含目标 head。[隔离 PostgreSQL 回归](../../tests/test_readiness_postgres.py)验证了空表、旧版、目标版和两种插入顺序的混合版本。
  **验收：** 无版本、旧版本、仅目标版本、含目标的多版本分别覆盖；只有「仅目标」可以就绪；`/health/ready` 和部署预检一致。使用隔离库，不自动修复或改写迁移记录。
- [x] **BE-02 · P1 · 让 UTF-8 资源读取不依赖操作系统区域设置。** [语言包加载器](../../app/core/i18n.py#L44)以二进制读取标准 TOML、以 UTF-8 读取 JSON；运营和页面契约导出也固定 UTF-8/LF。没有改变用户上传内容。
  **验收：** Windows 默认中文代码页、不设置 `PYTHONUTF8` 能加载中英文语言包并完成公开接口测试；Linux 也通过。记录真实文件路径，但错误信息不回显私有配置。
- [x] **BE-03 · 基础发行与插件的依赖边界。** 节点配对和持久化术语发现由宿主负责。维护、AI 写作和公共快照共用宿主的术语记录。常规升级直接运行历史迁移。开发时的完整 ORM 清单补齐两个短代码区域表，并与已迁移的 AI 写作索引名称对齐。部署控制台 UI 仍由其独立部署开关装配。[移除所有可选包后的空库升级回归](../../tests/test_database_init.py)覆盖 API 装配、核心配对入口、Alembic head 及历史插件表。
- [x] **BE-04 · 插件作者首次登记。** 格式 3 元数据由作者维护，首次登记默认停用。CI 检查格式、标识和依赖；启用时从 Python 入口注册能力。参见[作者指南](../development/backend-plugins.md)和[登记回归](../../tests/test_plugin_build.py)。
- [x] **BE-05 · 按用例拆分术语服务。** 词条管理保留在 [service](../../app/plugins/glossary/service.py)，[公开展示](../../app/plugins/glossary/public_terms.py)、[正文匹配](../../app/plugins/glossary/content_matching.py)和[跨页钩子](../../app/plugins/glossary/hooks.py)各有入口。批量目标校验分别查询页面和内容，保留内容种类、可见性和发布状态约束。[真实 PostgreSQL 测试](../../tests/test_glossary.py)覆盖受限内容、重放、错误种类及先筛本页再取前 50 条钩子。
- [x] **统一插件执行条件。** [可用状态](../../app/core/plugins/state.py)区分站点登记、有效启用及本机可以执行的构建。路由、任务、生命周期、通知、验证码、通用设置和媒体回调共用依赖检查。[跨任务和订阅回归](../../tests/test_business_observability.py)验证上游构建过期时下游保持惰性。
- [x] **复用发信配置和安全邮件结果。** 三类账号邮件共用[按修订选择发件人](../../app/modules/settings/mail_service.py)和[投递结果记录](../../app/modules/auth/security_delivery.py)。通知批处理用同一次解析得到的 SMTP 列表选择各收件人的配置。[发件人回归](../../tests/test_mail_settings.py)包含旧单配置、显式选择、停用和修订失配。

## 跨仓质量 Todo

- [ ] **QA-01 · 独立持续检查与集成验收。** [后端检查](../../.github/workflows/checks.yml)在 Linux 使用 Python 3.12 和锁定依赖运行 Ruff、应用及工具类型检查、发布索引核对、自包含 pytest 和后端部署助手。前端也已增加单端 Python 部署助手检查，以及 Python 四空格约定。三个仓库的部署与服务级冒烟仍须按各自环境执行。
  **剩余工作** 包括逐步修复全仓严格 mypy 中历史测试注解、为需要真实服务的套件提供持续验收环境。现有开发检查记录了测试跳过项。

## 2026-11-29 检查记录

| 范围 | 实际结果 |
| --- | --- |
| 后端定向测试 | `python -m pytest -q tests/test_backend_plugins.py tests/test_public_contract.py tests/test_operations_contract.py` 在本机默认编码下收集失败；同一命令用 `python -X utf8 -m pytest` 运行，10 项通过。 |
| 后端插件 | `python -X utf8 -m tools.register_backend_plugins` 成功列出 10 个常规插件，未加 `--apply`，未写数据库。节点控制台有单独装配入口，不计入此数。 |
| 风格 | Ruff 0.17.3：后端 `ruff check app deploy tests tools` 通过，`ruff format --check` 同范围报 3 个文件；统一部署 `deploy tests` lint 通过、格式检查报 2 个文件。未自动格式化。 |
| 后端类型 | `python -X utf8 -m mypy --no-pretty --no-color-output`（仓库默认严格配置）：检查 499 个源文件，31 个文件共 254 个错误；252 个位于 `tests/`，其余是上述网关与部署入口各 1 个。这是类型检查结果，不是 254 个运行时故障。 |
| 前端 | ESLint、Prettier、宿主/插件两个 TypeScript 项目通过；插件、节点管理、共享控件等 25 项定向测试通过。未重跑生产构建或前端全量测试。 |
| 独立部署 | WSL / Python 3.12 锁定测试 73 项通过、2 项环境跳过；另核实未安装测试 unit 的 `stop` 退出 5、前端无模式的文件导入命令退出 2。无 Docker daemon 访问权限，未提权或切换实际服务。 |
