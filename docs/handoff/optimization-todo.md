# Everunfold 三仓审计与优化 Todo

审计日期：2026-11-29。后端 `83069aa`，前端 `0b9703e`，独立部署程序 `c14cd10`。这是待办清单，不是已发布功能。每项只在负责仓库勾选；完成时附上测试或验收记录。

## 从哪里开始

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
| Everunfold-Deploy | [DEP-01 至 DEP-09](https://github.com/wojiaoyishang/Everunfold-Deploy/blob/main/docs/handoff/optimization-todo.md) | 修复原生首次启动；同一轮修正交给外部前端的配对命令。 |
| Everunfold-Backend | 本页 BE-01 至 BE-05、跨仓 QA-01 | 统一迁移就绪判定，修复中文 Windows 下语言包读取失败。 |
| Everunfold-Frontend | [FE-01 至 FE-05](https://github.com/wojiaoyishang/Everunfold-Frontend/blob/main/docs/handoff/optimization-todo.md) | 隔离单个公开插件的加载失败，用现有设置保存栏消除重复实现。 |

三个独立检出的清单位置都是 `docs/handoff/optimization-todo.md`。上表的跨仓链接对应各仓 `main`，本地交付不依赖推送。

**建议顺序：** 第一批处理 DEP-01 至 DEP-05、BE-01、BE-02、FE-01，并接入 QA-01 的快速检查。第二批用一个真实的后端短代码和一个前端页面走通作者流程（BE-04、FE-02），同时交付部署简版流程和首批共享设置组件（DEP-06、FE-03）。剩余拆分与构建提速各自独立提交。P0 表示已核实的正常流程阻断；P1 表示应优先处理的正确性或常用工作流；P2 表示有明确边界、可以随后交付的维护改进。

## 审计范围与证据

- 盘点 Git 跟踪的后端 `app/` 下 350 个 Python 文件、前端 `src/` 下 1,031 个 TS/TSX 文件、统一部署 `deploy/` 下 20 个 Python 文件。另读了三个 setup 入口、Docker/原生执行器、锁文件、测试和 CI。数字是盘点范围，不代表逐行审过每个文件。
- 沿实际调用核对了配置保存、构建、停止、就绪、配对；两端插件的发现、登记、独立构建和加载；后台保存、错误及权限状态。保留已有效的机制：已存在的库显式迁移、插件按稳定 ID 登记、后端发布契约、前端宿主和插件分开构建。本次比对的 16 个前端锁定 Schema 与后端工作树按 LF 归一后的 SHA256 全部一致。
- 本轮只做源码审计、定向检查和文档交付。没有操作线上实例或 WordPress 备份，没有把历史验收当成本轮实测。Docker 容器全流程、真实数据库迁移及前台视觉验收均不在本次通过项内。

## 后端 Todo

- [x] **AOCI · 后端代码卷完整索引。** 991 个受管对象均已写入，AOCI 终态结构及治理校验通过，无剩余候选。范围与机器证据见 [STATUS](STATUS.md#2026-11-30-后端-aoci-索引首建)；不代表已检查运行数据库，也不替代业务验收。
- [x] **BE-01 · P1 · 让 API 和部署助手对迁移就绪给出同一个答案。** [运行时](../../app/core/database.py#L39)现在与[预检](../../deploy/config_probes.py#L68)都要求版本集合仅含目标 head。[隔离 PostgreSQL 回归](../../tests/test_readiness_postgres.py)验证了空表、旧版、目标版和两种插入顺序的混合版本。
  **验收：** 无版本、旧版本、仅目标版本、含目标的多版本分别覆盖；只有「仅目标」可以就绪；`/health/ready` 和部署预检一致。使用隔离库，不自动修复或改写迁移记录。
- [x] **BE-02 · P1 · 让 UTF-8 资源读取不依赖操作系统区域设置。** [语言包加载器](../../app/core/i18n.py#L44)以二进制读取标准 TOML、以 UTF-8 读取 JSON；运营和页面契约导出也固定 UTF-8/LF。没有改变用户上传内容。
  **验收：** Windows 默认中文代码页、不设置 `PYTHONUTF8` 能加载中英文语言包并完成公开接口测试；Linux 也通过。记录真实文件路径，但错误信息不回显私有配置。
- [ ] **BE-03 · P2 · 明确哪些第一方插件可移除，消除未声明的强依赖。** [维护服务](../../app/modules/maintenance/service.py#L30)、[AI 写作](../../app/plugins/ai_writing/service.py#L23)和 [Alembic 环境](../../migrations/env.py#L33)直接导入具体插件模块。后台「停用」与从发行包「移除源码」不是同一回事。先列宿主必带、可选、仅迁移需要的依赖，再给可选调用建立窄接口；不把 ORM 整体放进 SDK。
  **验收：** 最小发行包能装配 API 并读取历史迁移；缺少可选插件时，仅对应能力不可用或得到具名诊断。既有数据和迁移历史不删除，已启用插件的行为不变。
- [ ] **BE-04 · P1 · 给作者一条单文件、离线可验的起步路径。** [示例卡片](../../app/plugins/example_cards/plugin.py)已只用 `app.plugin_sdk`；[Google 验证码](../../app/plugins/captcha_google/captcha.py)和 [Turnstile](../../app/plugins/captcha_turnstile/captcha.py)仍从宿主私有模块导入 SDK 已导出的类型和函数。以短代码做最小模板，路由、任务作为按需示例；沿用[现有只读登记命令](../../tools/register_backend_plugins.py#L27)，为单个插件提供带目录、ID、贡献名的诊断。说明自定义目录默认被 Git 忽略，如何独立管理源码。
  **验收：** 从空目录按一页指南写一个插件，仅需 `plugin.py`；不配库、不加 `--apply` 就可验证成功登记、命名冲突和错误定位。简单示例不导入 `app.modules.*`；类式与函数式旧插件继续可用。
- [ ] **BE-05 · P2 · 按用例拆术语服务，不按行数硬切。** [术语 service](../../app/plugins/glossary/service.py)的 1,131 行同时承担写入与重放、公开发现、文章匹配、钩子管理。先分出公开查询和文章匹配，再移动钩子用例；为维护模块保留明确入口。通知服务也较大，本项不捎带重写它。
  **验收：** 原路由、权限、事务提交点及返回契约不变；覆盖公开/受限内容匹配、幂等重试，以及维护模块仍能导出术语。涉及事务的改动在隔离 PostgreSQL 验证。

## 跨仓质量 Todo

- [ ] **QA-01 · P1 · 把已有规范变成每个仓库都能独立运行的检查。** 后端 GitHub 工作流仅[构建文档](../../.github/workflows/docs.yml)，[pytest 默认目录](../../pyproject.toml)不含 `deploy/`；前端现有 CI 跑 npm 检查和构建，但不跑其 Python 部署助手；Deploy 无提交到仓库的 GitHub 工作流。后端、Deploy 的 Ruff 规则也不同，前端 `.editorconfig` 的默认两格缩进没有为 Python 单列例外。
  **验收：** 后端 PR 跑锁定的 Ruff lint/format、类型检查和无外部服务的测试。mypy 先修[网关响应类型](../../app/modules/settings/workspace_gateway.py#L207)和[部署入口导入](../../deploy/container_entry.py#L10)，再按测试模块消化基线；过渡期禁止新增诊断，不全局忽略错误。两端各跑自己的单端助手测试；Deploy 在 Linux 跑锁定测试。前端保留已有 ESLint、Prettier、宿主/插件类型检查。明确 Python 四格、TS 两格、文本 UTF-8、Shell 使用 LF，分批清理格式差异。发布前另跑真实 Docker、systemd 用户服务、隔离 PG/Redis 的冒烟测试；不能静默跳过后报全绿。

## 本轮检查

| 范围 | 实际结果 |
| --- | --- |
| 后端定向测试 | `python -m pytest -q tests/test_backend_plugins.py tests/test_public_contract.py tests/test_operations_contract.py` 在本机默认编码下收集失败；同一命令用 `python -X utf8 -m pytest` 运行，10 项通过。 |
| 后端插件 | `python -X utf8 -m tools.register_backend_plugins` 成功列出 10 个常规插件，未加 `--apply`，未写数据库。节点控制台有单独装配入口，不计入此数。 |
| 风格 | Ruff 0.17.3：后端 `ruff check app deploy tests tools` 通过，`ruff format --check` 同范围报 3 个文件；统一部署 `deploy tests` lint 通过、格式检查报 2 个文件。未自动格式化。 |
| 后端类型 | `python -X utf8 -m mypy --no-pretty --no-color-output`（仓库默认严格配置）：检查 499 个源文件，31 个文件共 254 个错误；252 个位于 `tests/`，其余是上述网关与部署入口各 1 个。这是类型检查结果，不是 254 个运行时故障。 |
| 前端 | ESLint、Prettier、宿主/插件两个 TypeScript 项目通过；插件、节点管理、共享控件等 25 项定向测试通过。未重跑生产构建或前端全量测试。 |
| 独立部署 | WSL / Python 3.12 锁定测试 73 项通过、2 项环境跳过；另核实未安装测试 unit 的 `stop` 退出 5、前端无模式的文件导入命令退出 2。无 Docker daemon 访问权限，未提权或切换实际服务。 |
