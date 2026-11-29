# 0195 · 节点工作区、字段作用范围与前端标识

完整远端后台的渲染与会话机制已更新，见 [ADR 0196](0196-node-admin-gateway.md)。

后台使用两个标识。本机标识来自部署配置中的 `FRONTEND_NODE_ID`。管理目标保存在当前标签页的会话存储中，按账号和后端地址隔离。切换目标会重新挂载后台，保留当前 URL，并重新收集菜单、卡片和字段扩展。

## 工作区与字段

FastAPI 的 `GET /v1/admin/frontend-nodes/{node_id}/workspace` 读取已鉴权上报的清单。目标节点在同一配对周期内的所有 worker 都确认策略版本和插件构建后，该插件才进入工作区。管理端优先使用本机已验证的同版本渲染器，也可使用本机构建时保存的管理资源。目标独有的版本通过登记的页面、字段和隔离的 `management.panel_html` 提供配置。自定义 React 编辑器、卡片及回调需要管理端具有对应构建。

文章、页面和全站设置共享。节点策略单独保存。站点设置中的作者格言、公告标题、公告内容支持逐字段覆盖，空字符串是有效的本地值，恢复继承后跟随全站默认值。节点覆盖随配对周期、节点 ID 和策略版本一起校验。CDN 的媒体规则与静态资源默认值在全站设置中管理，前端的资源前缀可按节点覆盖。插件配置字段可用 `requires_plugin` 声明依赖。被隐藏的历史配置保留，宿主只接受当前声明允许写入的字段。

## 插件识别节点

- 浏览器 SDK 的 `readFrontendIdentity()` 和公开的 `GET /__plugins/node-identity` 返回服务当前请求的物理节点，例如 `{"node_id":"web-a"}`。后台插件使用 `useManagedNode()?.selected` 读取当前管理目标。
- 后端插件路由通过 `await ctx.verify_frontend(node_id)` 核验目标。后台任务也能调用 `app.plugin_sdk.verify_frontend_node(runtime, session, node_id)`。宿主从配对目录取内部接收地址，调用 `GET /internal/cache/v1/identity`，核对返回的节点 ID 和来源周期。
- 需要鉴别请求来自哪台前端时，后端在 `registry.routes.register(router, access="frontend")` 注册托管路由，读取 `ctx.frontend_node_id`。前端服务端插件从 `ServerPluginContext.requestBackend("/v1/my-plugin/check")` 发起请求。宿主按私有连接配置添加节点标识和对应方向的 Bearer 凭据。接收方核验真实 socket 来源和节点凭据。浏览器返回的公开标识只用于展示和选择。
- 升级顺序为后端、前端宿主及其插件包。现有设置与策略表可以直接承载本次数据。
