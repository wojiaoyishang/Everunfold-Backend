# 后端插件开发

版本 backend-plugins-5。设计见 [ADR 0207](../decisions/0207-plugin-runtime-registration.md)。

## 插件目录与启用

在 `app/plugins/custom_note/` 中编写两个文件。宿主从 `plugin-index.json` 读取名称、版本、依赖和展示信息。首次登记默认停用，读取元数据和显示预览均无需执行 Python。目录使用小写 Python 标识符，`info.id` 是跨版本稳定的插件标识。

```json
{
  "format": 3,
  "info": {
    "id": "example.note",
    "title": "笔记",
    "version": "1.0.0"
  }
}
```

在同目录的 `plugin.py` 中导出 `plugin`。启用并确认本机版本及依赖后，宿主才导入该模块并调用同步的 `setup`。请求、数据库操作和外部网络访问放在相应的处理函数中。

```python
from app.plugin_sdk import Plugin, PluginRegistry, ShortcodeSource


class MyPlugin(Plugin):
    def setup(self, registry: PluginRegistry) -> None:
        registry.shortcodes.register(
            ShortcodeSource(
                name="example:note",
                title="笔记",
                kind="container",
                html='<aside class="note">{{content}}</aside>',
                css=".note{padding:1em;border:1px solid currentColor}",
            )
        )


plugin = MyPlugin()
```

函数式入口可写为 `plugin = define_plugin(setup=setup)`，并可传入 `startup` 和 `shutdown`。需要当前插件 ID 时，在 `setup` 中读取 `registry.id`。路由、短代码、任务、设置页、翻译和通知通过代码注册。部署前可在开发机检查元数据并预览安装清单。

```sh
uv run --locked python -m tools.build_plugin_indexes --check
uv run --locked python -m tools.register_backend_plugins
```

示例输出包含 `example.note 1.0.0`。格式错误、缺少依赖或重复 ID 会报告插件位置。启用时检查实际贡献冲突。自动部署遇到无效目录时会记录警告并保留已登记目录。

## 已实现的注册方法

| 方法 | 输入及行为 |
| --- | --- |
| registry.shortcodes.register(source, identity=None, revision=1) | ShortcodeSource模型；编译HTML和作用域CSS，可显式保留旧UUID，否则按插件ID和调用名生成稳定UUID |
| registry.captcha.register(provider) | CaptchaProvider(id,title,widget,verify)，verify为真实异步服务端校验 |
| `registry.router` | 原生 FastAPI `APIRouter`，插件声明完整路径与路由依赖 |
| `registry.routes.register(router, prefix="", access="session", permission=None, scope="all")` | 按插件声明的路径注册 HTTP 路由，并提供宿主管理的启停、鉴权和事务。详见[路由指南](backend-plugin-routes.md) |
| registry.locales.register(locale, messages) | 任意来源的字典；key自动加插件ID前缀，不规定语言文件位置 |
| registry.notifications.register_event(definition) | 声明插件命名空间内的通知事件、可用变量和接收对象模式；通过 SDK 在业务事务中发布 |
| registry.notifications.register(platform) | 注册可选通知投递平台；事件和平台可以独立扩展，详见[通知指南](notifications.md) |
| registry.cache_events.register(handler) | 每插件一个异步函数，接收已提交公开版本的缓存事件 |
| registry.business_events.register(handler) | 每插件一个同步函数，接收业务完成或失败事件 |
| `registry.media_events.register(handler)` | 每插件一个异步处理器，在媒体状态提交前登记持久任务 |
| `registry.media_uploads.register(step)` | 声明在媒体入库后、生成链接前执行的可恢复步骤 |

当前宿主界面提供zh-CN/en语言包；插件可登记其他字典，但不会自行扩展宿主界面语言列表。文案通过i18n.t("插件ID.key", locale=...)读取。任务通过registry.tasks.register(TaskDefinition)登记，包含Worker有限任务及Scheduler所属常驻子进程，见[任务指南](runtime-tasks.md)。HTTP路由已按[ADR0098](../decisions/0098-backend-plugin-http-routes.md)交付，通用插件资源/配置接口仍未交付。

单体kind="leaf"不需结束标记；容器必须有唯一正文插槽。参数用ShortcodeParameter，支持text/url/select/number/boolean。调用名不能使用为用户保留的custom:前缀，所有代码贡献跨插件检查重名。模板遵守[原生短代码](../architecture/shortcodes.md)的转义、HTML/CSS和按需样式边界；数据库用户模板仍可编辑，代码模板在后台只读。

完整示例app/plugins/example_cards/plugin.py同时演示类、容器/单体、参数、样例和文案；basic_shortcodes/plugin.py演示函数式入口和保留UUID。验证码入口可自由import原来的实现文件，宿主不扫描其文件名；回调参数StoredProvider也从app.plugin_sdk导入。

```text
{{< example:card title="阅读笔记" >}}
这里支持 **Markdown**，也能放置其他短代码。
{{< /example:card >}}

{{< example:badge text="更新" >}}
```

## 媒体事件

`registry.media_events.register(handler)` 接收异步处理器 `handler(session, asset, operation, settings)`。`MediaOperation` 从 `app.plugin_sdk` 导入。`put` 表示新文件已经持久化并进入 `ready`，`visibility` 表示回收站或恢复状态变化，`delete` 在实物清理后登记。宿主只调用已登记、启用且与部署摘要一致的插件。

处理器与媒体状态共用数据库事务。投递插件在该事务内写入可重试记录，将网络工作交给 Worker。处理器异常使本次数据库更改回滚。

## 上传步骤

从 `app.plugin_sdk` 导入 `MediaUploadStep`、`UploadStepStart`、`UploadStepResult`。在 `setup` 中登记稳定 `id`、用户可读 `label`、`order`、`timeout_seconds` 和 `failure_policy`。失败策略为 `"continue"`、`"rollback"` 或从部署设置读取这两种值的纯函数。宿主在入库时冻结适用的定义，按 `order`、完整步骤 ID 顺序执行。

```python
registry.media_uploads.register(
    MediaUploadStep(
        id="prepare-variants",
        label="生成图片变体",
        order=40,
        timeout_seconds=120,
        failure_policy="continue",
        start=enqueue_variants,
        check=read_variant_receipt,
        cleanup=cleanup_variants,
    )
)
```

- `async start(session, asset, settings)`：返回 `None` 表示不适用；否则在事务中登记持久任务并返回 `UploadStepStart(payload=..., total=..., message=...)`。可明确覆盖本次失败策略。任务数据是可 JSON 持久化的标识，不是凭据或文件内容。此时不可变原件已在磁盘，但不可选用。
- `async check(session, asset, settings, payload)`：从持久任务回执返回 `UploadStepResult(state=..., completed=..., total=..., message=...)`。`pending` 表示等待或重试，`succeeded` 必须代表真正完成，`failed` 表示终结失败。计数可留空；文案会展示给上传者，不能返回连接串、节点密钥或原始异常。
- `async cleanup(session, asset, settings, payload, rollback)`：继续时清理本步骤的部分结果，回滚时还会逆序清理先前已启动步骤。若 `start` 未成功提交，`payload` 可能为空。清理失败会重试，必须幂等，不能删除已被其他上传使用的文件，不能自行提交事务。

复用已就绪原件时，宿主只运行登记了可选 `start_reused(session, asset, settings)` 的步骤。它与 `start` 返回相同的结果。已完成的工作返回 `None`，尚缺的工作以原件和目标去重，通过 `check` 等待实际完成。同一原件可能正供其他请求使用，因此复用步骤只能登记可共享的持久任务。复用失败按策略影响本次请求，宿主保留原件与共享投递，不调用原件的清理回调。

这些回调只登记或读取数据库任务，不在事务内调用外部网络。实际派生处理和投递交给 Worker；持久数据必须兼容同一稳定步骤 ID 的升级。没有注册步骤时直接发链接。图片压缩可以在此生成派生资源，不允许覆盖已登记原件；替换入库字节需要独立的入库前接口。详见 [ADR 0203](../decisions/0203-media-upload-workflow.md)。

## 缓存事件

从 `app.plugin_sdk` 导入 `CacheEvent`。在 `setup` 中调用 `registry.cache_events.register(on_cache_event)`，其中 `on_cache_event` 是接受一个 `CacheEvent` 参数的异步函数。部署相同插件版本到 API 与 Worker，重启后显式同步插件目录。Scheduler 通过 `core.cache-events` 唤醒 Worker。

事件包含 ID、来源 epoch、资源、版本、原因及时间，可能带节点 ID、公开内容 ID 和受影响路径。变更路径时可能同时带旧路径和新路径。某些站点范围事件没有路径，应根据资源和原因处理。事件不包含草稿或正文，也不表示某个接收器已经落盘。

成功返回即确认。异常或超过 10 秒会重试，达到重试上限后标为失败。进程可能在执行回调后、确认前停止，因此用 `event.id` 去重。事件可能乱序，用 `(source_epoch, resource, node_id, revision)` 判断版本；批量路径清理仍需处理各事件包含的路径。回调不使用 API 的生命周期资源，也不在发布事务中执行。新订阅只接收登记且启用后的版本事件，旧记录不补发。

## 业务事件

从 `app.plugin_sdk` 导入不可变的 `BusinessEvent`。在 `setup` 中调用
`registry.business_events.register(handler)`。处理函数接收一个事件，适合记录日志或更新本进程计数。
FastAPI 记录登录、评论、账号和手动发布的结果，Worker 记录定时执行与通知投递。
成功事件以业务事务提交为准。HTTP 拒绝事件附带状态码，部分业务拒绝还带稳定的业务错误码。

回调与调用者同进程运行，应立即返回。宿主会隔离回调异常。事件用于监控，属于尽力投递，
需要持久处理的扩展沿用通知或缓存事件机制。回调可通过 `event.request` 读取与访问日志共用的 IP、路径和客户端信息。登录失败可带归一后的用户名或掩码邮箱。
邮件事件可带收件域名和发送配置 ID。回调没有请求对象、数据库会话或通知正文。
API 每 5 秒刷新已同步且启用的插件。Worker 按批次读取启用状态。安装与启停沿用插件目录同步和后台设置。

内置 `core.business-observability` 将事件输出到 `everunfold.business` logger。
业务级别由插件启停控制，普通 Worker 日志等级为 WARNING 时仍会记录成功事件。
`symbol` 采用 `business.<action>.<result>`，例如 `business.notification.failure`。

## 生命周期与发布

API 副本按依赖启动已启用插件，启动成功后发布实际路由。停用时移除路由并逆序调用关闭钩子。Worker 和 Scheduler 在调度、领取任务时按当前登记和开关选择处理函数。已导入的 Python 模块对象可保留到进程结束，更新源码时由部署程序替换 API、Worker 和 Scheduler 进程。

检查本地插件不连接数据库：

```sh
uv run --locked python -m tools.register_backend_plugins
```

Docker 更新在切换容器前用 `--deployment` 作只读预检。某个插件的元数据无效时，日志会指出目录，部署继续；随后执行 `--apply --deployment` 时会保留数据库中已有的登记。开发机上的默认检查仍以非零状态报告错误。

部署代码到所有API进程后重启，再显式同步目录：

```sh
uv run --locked python -m tools.register_backend_plugins --config config.toml --apply
```

登记复用站点锁、媒体引用保护、修订、审计和可靠Outbox。重复无变更不会增加修订。SiteSettings.data._backend_plugins保存私有部署快照，公开PublicSettings.shortcodes为启用代码模板与用户已应用模板的投影。私有短代码目录另提供applied字段，普通编辑者仅需shortcodes:read即可预览/插入已应用模板，不需读取站点设置。浏览器不能覆盖代码模板；保存普通设置只保留用户模板的原存储位置。没有新增数据库表/迁移，服务启动也不写数据库。

首次登记的后端插件默认停用，需站点管理员在「插件管理」显式启用。登记保留已有插件的启停选择和前端节点各自的启用策略；已登记的后端插件使用同一 ID 更新或暂时移除再登记时，仍沿用原启停选择。发现和登记插件声明不等于启用插件运行的功能。

后台“插件管理”展示前后端插件；后端登记与进程目录不一致时提示同步，不能重新启用。依赖冲突要求一同调整。使用检查覆盖已应用页面、已发布/定时正文和当前验证码引用；取消还原开关，停用保留数据。安全提供方失效不静默放行；正在验证的请求在提交前重新检查。

短代码具体定义不再由契约生成进前端主体。协议兼容时，部署 Python 插件、同步目录并启用插件后，新模板即可出现在插入库及公开 SSR；需要 React 交互时另部署对应前端插件。前后端注册重名会拒绝登记，前台对部署中的冲突优先使用后端已应用模板，不让新前端包覆盖其展示。

Python代码更新需要受控重启，不声称同进程热替换。插件内部资源计入构建摘要（隐藏文件和__pycache__除外）；不要把凭据、日志或运行文件写进插件目录。配置沿现有专有服务保存；当前没有通用插件配置/元数据写入API。

不包含在线安装包、第三方Python依赖安装、自动迁移或跨后端节点部署控制器。多副本部署须统一代码后同步；验证码在摘要不匹配时拒绝服务，模板阅读使用持久化的已应用版本。缓存与构建产物继续放忽略的var目录，后端根plugins目录不恢复。

## 部署目录展示元数据

在 `plugin-index.json` 的 `info` 中填写 homepage、license、preview、readme、version 和 author。预览可填写 `@assets/preview.webp` 或公开 URL。readme为Markdown正文；缺省不影响加载。后台统一详情弹窗不执行介绍中的HTML/脚本。特色图见[ADR0139](../decisions/0139-theme-plugin-recommendations.md)。任务注册方法、生命周期和检查点见[任务指南](runtime-tasks.md)。

## 任务参数声明

Worker有限任务可在TaskDefinition提供parameters=PydanticModel、default_parameters={...}，函数接收(config, validated_model)；未声明参数的既有函数不变。默认值须通过模型校验，传参严格JSON且私有持久；公开展示Schema和可展示默认值，Worker重新校验。同参活动任务复用、异参409；具体字段、敏感默认处理与部署见[任务参数指南](runtime-tasks.md)。可参考runtime_example/parameter_task.py及plugin.py登记，示例默认关闭，不要求作者采用固定文件名。

插件可通过 `registry.general_settings.extend` 注册模板菜单和设置项。完整例子见[后台通用设置插件接口](general-settings.md)。


## 插件公开资源

后端宿主直接从插件的 `assets/` 读取公开文件。发布时随源码携带该目录和 `plugin-index.json`。作者直接在 `info.preview` 填写 `@assets/preview.webp` 等别名，展示或输出时再按归属端生成 URL。公开文件的内容无需编译或计算摘要，可以在固定路径下更换。浏览器按后端的公开 `BACKEND_BASE_URL` 访问 `/plugin-assets/<插件ID>/<路径>`。

`@assets/preview.webp` 默认引用本插件。使用 `@plugin-assets/插件ID/文件` 引用同端文件，也可以加 `frontend/` 或 `backend/` 显式指定端。Python 使用 `asset_url(ref, plugin_id, origins=...)` 生成地址。短代码模板的 `src`、`href` 和 URL 参数默认值可直接使用引用，发布设置会按资源归属生成 URL。公开文件允许在插件停用时查看，读取时不会导入插件代码。

`SELF_DIR = plugin_root(__file__)` 获取安装目录。需要读取其他可用插件的本机目录时调用 `await active_plugin_directories(session)`。运行时写入的数据库或索引放在部署数据目录。隐藏路径、符号链接和 `assets/` 外的文件不会通过公开路由提供；需授权的下载走受管 API。

从旧版迁移时，将身份和展示字段移入格式 3 JSON，保留资源别名。从 Python 入口移除重复的身份参数，将能力登记在 `setup` 中。所有副本换用同一份源码后，再执行目录登记。
