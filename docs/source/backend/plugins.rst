开发后端插件
============

后端插件是与应用一起部署的可信 Python 代码。入口 ``app/plugins/<目录>/plugin.py`` 导出 ``plugin`` 对象，作者在同目录维护 ``plugin-index.json`` 供宿主登记。目录名使用字母开头的小写 Python 标识符，插件 ID 使用独立而稳定的命名空间。

注册最小插件
------------

在 ``app/plugins/example_dev_note/plugin-index.json`` 中声明身份。

.. code-block:: json

   {"format": 3, "info": {"id": "example.dev-note", "title": "开发笔记", "version": "1.0.0"}}

在同目录编写 ``plugin.py``。只有启用、部署版本和依赖均满足时，宿主才会导入入口。``setup()`` 登记能力，数据库操作留在请求和任务中。

.. code-block:: python

   from app.plugin_sdk import PluginRegistry, ShortcodeSource, define_plugin


   def setup(registry: PluginRegistry) -> None:
       registry.shortcodes.register(
           ShortcodeSource(
               name="exampledev:note",
               title="开发笔记",
               kind="container",
               html='<aside class="dev-note">{{content}}</aside>',
               css=".dev-note{padding:1em;border:1px solid currentColor}",
           )
       )


   plugin = define_plugin(setup=setup)

插件启用后，在支持短代码的内容中调用。

.. code-block:: text

   {{< exampledev:note >}}
   这里是笔记正文。
   {{< /exampledev:note >}}

在宿主代码中可对照 ``app/plugins/basic_shortcodes/plugin.py`` 和 ``app/plugins/example_cards/plugin.py``。需要依赖其他插件时，用 ``info.requires`` 声明稳定 ID。渲染模板使用宿主的 HTML 与 CSS 处理规则。

.. _backend-plugin-public-assets:

公开资源与 JSON 声明
--------------------

图片、字体、音视频和公开下载文件放在插件的 ``assets/`` 下。例如 AI 写作助手的
作者在 ``plugin-index.json`` 的 ``info.preview`` 中填写 ``@assets/preview.webp``，对应
``app/plugins/ai_writing/assets/preview.webp``。

.. code-block:: json

   {
     "info": {
       "id": "core.ai-writing",
       "preview": "@assets/preview.webp"
     }
   }

``@assets/`` 以声明所属的插件为准。``@plugin-assets/<插件 ID>/<路径>``
引用同端另一个插件；写成 ``@plugin-assets/frontend/<插件 ID>/<路径>``
或 ``@plugin-assets/backend/<插件 ID>/<路径>`` 时由指定端提供文件。
例如，当前端公开站点为 ``https://lovepikachu.top``，
后端公开地址为 ``https://api.lovepikachu.top`` 时，上例会在后台展示为
``https://api.lovepikachu.top/plugin-assets/core.ai-writing/preview.webp``。
若要同名的前端插件封面，使用 ``@plugin-assets/frontend/core.ai-writing/preview.webp``，
对应 ``https://lovepikachu.top/plugin-assets/core.ai-writing/preview.webp``。

短代码模板的 ``src``、``href`` 以及 URL 参数的默认值可直接填写别名。
在 Python 中动态生成链接时，把配置中的公开源站传给 SDK。例如，
站点提供 PDF 下载时可以将 ``assets/downloads/guide.pdf`` 的链接写入响应。

.. code-block:: python

   from app.plugin_sdk import asset_url


   def guide_link(backend_origin: str) -> str:
       return asset_url(
           "@assets/downloads/guide.pdf",
           "example.dev-note",
           origins={"backend": backend_origin},
       )

这里的 ``backend_origin`` 取部署配置的 ``BACKEND_BASE_URL``。
若函数引用前端文件，在 ``origins["frontend"]`` 提供目标节点的公开地址。
后端直接提供已经安装的普通文件，前端独立编译并发布自己的资源。两端各自按
``/plugin-assets/<插件 ID>/<相对路径>`` 回源，支持 GET、HEAD 和范围请求。
同名文件更新后 URL 固定，浏览器和 CDN 的公开缓存期为 300 秒。PDF、ZIP 等以附件下载。

停用的插件仍可提供公开文件，读取文件不会导入 Python 入口。内部数据库、密钥和需鉴权的下载应放在
``assets/`` 外。读取随代码发布的内部文件时，用 SDK 取得实际安装目录。

.. code-block:: python

   from app.plugin_sdk import plugin_root

   SELF_DIR = plugin_root(__file__)
   schema_file = SELF_DIR / "schema.sql"

需要读取另一个已启用后端插件的本机文件时，在请求或任务内调用
``await active_plugin_directories(session)``，按返回映射中的插件 ID 查找目录。
运行中会变化的数据库和索引使用部署指定的数据目录。

扩展点
------

.. list-table::
   :header-rows: 1
   :widths: 46 54

   * - 注册方法
     - 用途
   * - ``registry.shortcodes.register(source)``
     - 登记代码维护的短代码和参数。
   * - ``registry.routes.register(router, ...)``
     - 注册 FastAPI 路由，在插件命名空间内使用会话或能力权限。
   * - ``registry.captcha.register(provider)``
     - 注册后端验证码校验提供方。
   * - ``registry.locales.register(locale, messages)``
     - 登记插件文案，读取时使用带插件 ID 的键。
   * - ``registry.notifications.register_event(definition)``
     - 登记通知事件、可用变量和受众模式。
   * - ``registry.notifications.register(platform)``
     - 登记通知发送平台。
   * - ``registry.tasks.register(definition)``
     - 登记有限期任务或常驻任务，入口通过 ``模块:函数`` 引用。
   * - ``registry.cache_events.register(handler)``
     - 订阅已提交的公开缓存版本事件。

HTTP 接口按 ``/v1/plugins/<插件 ID>/`` 挂载。注册默认使用 ``access="session"``，如需权限约束可以声明 ``access="permission"`` 和 ``permission="settings:read"`` 等能力。请求函数通过 ``PluginRequest`` 读取当前身份和 ``AsyncSession``。宿主负责插件状态、鉴权与提交，处理函数复用请求事务。

为上面的开发笔记插件添加一个配置读取入口时，可定义响应模型和路由，再在原有 ``setup()`` 中调用 ``registry.routes.register(router, access="permission", permission="settings:read")``。登记并启用后，请求 ``GET /v1/plugins/example.dev-note/metadata``。

.. code-block:: python

   from fastapi import APIRouter

   from app.plugin_sdk import JSONResponseSuccess, PluginRequest, PublicModel, PublicResponse


   class NoteMetadata(PublicModel):
       plugin_id: str


   router = APIRouter()


   @router.get("/metadata", response_model=PublicResponse[NoteMetadata])
   async def read_metadata(ctx: PluginRequest) -> JSONResponseSuccess:
       return JSONResponseSuccess(data=NoteMetadata(plugin_id=ctx.plugin_id))

宿主内的完整示例见 ``app/plugins/route_example/plugin.py`` 和 ``api.py``。

有限期任务由 Worker 执行。``TaskDefinition`` 的任务 ID 应属于插件命名空间，可用 ``parameters`` 绑定 Pydantic 模型。常驻任务由 Scheduler 启动的子进程执行，通过 ``ResidentContext`` 收到停止事件并保存检查点。实现可对照 ``app/plugins/runtime_example/``。

缓存回调是接收 ``CacheEvent`` 的异步函数。投递可能重试，业务侧应按事件 ID 去重，并用来源和修订识别过时事件。事件携带公开版本与受影响路径等元数据，节点应用结果通过回执查询。

本地检查与部署
--------------

1. 在开发环境检查手写元数据，将清单、Python 源码和 ``assets/`` 一起交付。

   .. code-block:: bash

      uv run --locked python -m tools.build_plugin_indexes --check
      uv run --locked python -m tools.register_backend_plugins

2. Docker 后端更新会用 ``tools.register_backend_plugins --deployment`` 只读预检候选包。插件元数据错误会记录警告，后续自动登记会保留已有目录。手动检查仍以失败状态报告错误。

3. 在目标实例部署插件，并重启读取该插件的进程。在相同部署配置下登记清单。

   .. code-block:: bash

      uv run --locked python -m tools.register_backend_plugins --config config.toml --apply

4. 在后台「插件管理」查找登记后的插件并启用。使用测试内容调用示例短代码，确认发布后的公开渲染。
   如果插件含路由，用具有所需权限的会话检查响应；如果含任务，到「运行与任务」核对执行结果。

停用时会保留插件数据。项目按目录追踪内置插件，日常开发可以在仓库内新增已忽略的目录。
独立分发的插件可单独维护源码。配置、密钥和动态数据应保存在插件目录之外。

.. toctree::
   :maxdepth: 1

   notification-delivery
   ai-writing
