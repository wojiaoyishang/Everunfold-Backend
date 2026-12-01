# 后台通用设置插件接口

设置契约从 `1.70.0` 起发布 `GeneralMenu`、`GeneralPage`、`GeneralComponent`、`GeneralSource` 和对应的浏览器操作。菜单的 `type` 是 `general-settings`。`meta.page_id` 是页面身份，`meta.schema_version` 当前为 `1`。菜单标题可以翻译或修改。插件应保存稳定 ID，通过 `settings.page(menu.meta)` 查找页面。

## 后端插件登记自己的菜单

以下示例假设插件 ID 是 `example.search`。启用并登记这个版本后，管理员在「设置」侧栏看见带图标的「搜索服务」。宿主生成地址 `/admin/settings/general/backend.example.search.settings`。

```python
from app.plugin_sdk import (
    GeneralComponent, GeneralMenu, GeneralMeta, GeneralSection, GeneralSettings, PluginRegistry,
)


def contribute(settings: GeneralSettings) -> None:
    page = settings.register(GeneralMenu(
        meta=GeneralMeta(page_id="backend.example.search.settings"),
        label="搜索服务", icon="settings", permission="settings:read",
    ))
    page.sections.add(GeneralSection(id="example.search.display", label="展示"))
    page.components.add(GeneralComponent(
        id="example.search.title", section="example.search.display", kind="field",
        value_type="string", control="form.text", label="搜索标题",
    ))


def setup(registry: PluginRegistry) -> None:
    registry.general_settings.extend(contribute)
```

已有页面可用 `settings.menus()` 枚举，再用 `settings.page(meta)` 获取句柄。`sections.list()`、`components.list()`、`components.get(id)` 返回描述的副本。新增分区和组件的 ID 必须以插件 ID 加点开头。`components.update(id, GeneralPatch(...))` 可修改 `label`、`help`、`order` 和类型兼容的 `control`。字段归属、数据类型和菜单权限由原声明确定。贡献函数同步运行，只进行声明。单次回调失败时，宿主丢弃这次回调的修改。

## 控件与保存

| 类型 | 值或行为 |
| --- | --- |
| `field` | `string` 对应 `form.text`、`form.textarea`、`form.select`，下拉用 `choices` 声明可选字符串。`boolean` 对应 `form.boolean`，`integer` 对应 `form.number`。 |
| `panel` | 一组设置或带独立数据来源的管理表单，由具名浏览器组件渲染。 |
| `status` | 展示已有接口返回的状态或进度。 |
| `action` | 通过已登记的前端处理器触发专用命令，权限由命令接口再次核验。 |

图标使用宿主后台图标名，例如 `settings`、`media`、`distribution` 和 `node-settings`。新菜单只能出现在宿主的通用设置路由。控件描述只传标识和可展示元数据。自定义控件的组件实现随受信前端插件构建发布。

管理员浏览器通过 `GET /v1/admin/frontend-nodes/{node_id}/general-settings` 获取权限过滤后的页面目录。`sources[page_id]` 列出可编辑扩展字段的归属、构建和字段 ID。在此路径后追加 `/{page_id}/{side}/{owner}` 可 `GET` 当前值或 `PATCH` 修改。写入正文包含 `changes`、`source_epoch`、`expected_build`、`expected_revision`，并使用会话 CSRF。成功响应给出新的 `revision` 与可见 `values`。修订、构建或世代过期返回 409，来源已移除返回 404，越过本站管理员会话边界返回 403。

后端字段由同一站点共享，前端字段按目标节点隔离。一个来源的字段在 PostgreSQL 中一同保存，审计仅记字段名。停用再启用保留数据。同一页可能包含多个来源，统一保存条逐个提交，以各自回执更新基线。部分失败时保留对应草稿，重新保存只处理有改动的来源。扩展普通字段使用站点私有配置存储；口令、签名密钥、发布操作和 Worker 任务仍使用有专门校验的业务接口。

## 文件同步与升级

`app/plugins/media_mirror_sender/plugin.py` 将 `core.media-mirror-sender.sender` 状态组件放入 `core.settings.media-mirror.main`。前端接收插件向同一分区提供 `core.media-mirror.receiver`。管理员在同一页查看发送进度并保存所选节点的接收参数。点击全量同步才向 Worker 提交作业，进度来自匹配的接收回执。

先升级后端 API 并登记更新的插件构建，再升级管理前端和独立插件包。节点上报设置描述，预期工作进程确认所选插件构建及策略后，前端插件贡献出现在目录。该功能复用已有站点 JSON 和设置审计表，无新增数据库迁移。旧节点缺少模板清单时，使用已安装的同版前端重新上报。排查时分别核对后台菜单类型、权限、所选节点、构建和应用回执。

## 配对节点如何发现另一端的菜单

前端先向已配对的后端上报本机内置模板与插件声明，并在登记请求中发送 `X-Everunfold-General-Settings: 1`。后端重新核验配对，把已启用后端插件生成的模板也放入登记回执。回执只含页面描述。前端在下一轮上报前用这些描述执行 `generalSettings.extend`，因此前端插件也能为后端插件创建的菜单增加组件。后台浏览器读目录时，后端按用户权限和目标节点已确认的构建组合最终页面。

后端插件可在路由或 Worker 中使用 `await read_backend_general_values(session, "example.search", "backend.example.search.settings")`（从 `app.plugin_sdk` 导入）取得自己保存的 `values` 和 `revision`。从未保存的来源返回空值和修订 1。该读取复用调用者的数据库会话。
