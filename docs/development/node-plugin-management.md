# 从任意前端管理节点插件

在管理后台右上角选择目标节点，展开列表可以看到节点地址、状态和浏览器本地时间。绿色表示接收器已通过身份核对，黄色表示需要复核，红色表示离线或认证失败。切换会同步更新节点缓存与策略页面的目标，插件卡片优先列出所选节点。浏览器标签页分别记住选择。

在「插件管理」展开「启用范围」，可以分别启停后端服务和各前端的插件。在「设置 → 内容分发 → 媒体镜像」，后端发送开关控制全站发送区，所选前端的接收开关控制该节点接收区。切换后台时，所选节点提供自己的完整界面和插件资源。工作区域名部署方法见 [ADR 0196](../decisions/0196-node-admin-gateway.md)。

保存后等待节点的 worker 回执。逐个加载时显示已就绪数和总数。离线或认证失败时保留最近上报的清单。投递耗尽可在恢复连接后点「重试」。插件可先启用和配置，实际运行服务端入口还需加入目标部署的 `plugins.server_enabled`。发生配置冲突时可以保留编辑，比对后重新读取最新配置。

## 为插件声明节点设置

在 `definePlugin` 的元数据中声明表单，宿主随安装清单登记。字段由部署的目标包决定。后台使用项目现有的开关、下拉框、调色盘和源码编辑器。

```ts
management: {
  fields: [
    { key: "caption", label: "标题", kind: "text", public: true },
    { key: "accent", label: "强调色", kind: "color", public: true },
    { key: "layout", label: "布局", kind: "select", choices: ["grid", "list"] },
  ],
},
```

支持 `text`、`url`、`switch`、`color`、`select`、`css` 和 `html`。在 Node 服务入口可调用 `readPluginSettings()` 取得本插件的当前配置。在浏览器组件使用 SDK 的 `usePluginSettings("example.plugin")` 获取当前启用节点中标记为 `public: true` 的值。只有标记为公开的字段可以进入浏览器目录。服务端令牌继续使用节点部署环境。

需要自定义交互时，可在 `management.panel_html` 提供独立 HTML，并在 `fields` 声明允许读写的字段。宿主使用隔离 iframe 加载面板。面板监听来自父窗口的 `everunfold.plugin-settings` 消息，从 `event.ports[0]` 接收专用端口。初始化消息包含 `fields` 和 `values`，后续推送为 `{ type: "settings", values }`。面板通过该端口发送 `{ type: "change", key, value }` 更新草稿，保存由宿主按钮完成。面板使用内联脚本和样式、数据 URI 图片，后台认证和网络操作由宿主处理。

每个节点的配置项分别保留。插件移除时关闭该节点相应入口，保留此前的选项以供重新安装。需要变更插件源码、部署目录、监听器或凭据时，继续使用该节点的部署工具。
