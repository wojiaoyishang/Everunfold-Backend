# 从任意前端管理节点插件

在管理后台右上角选择目标节点，展开列表可以看到节点地址、状态和浏览器本地时间。绿色表示接收器已通过身份核对，黄色表示需要复核，红色表示离线或认证失败。切换会同步更新节点缓存与策略页面的目标，插件卡片优先列出所选节点。浏览器标签页分别记住选择。

进入「插件管理」，使用「全部」「前端插件」「后端插件」「前后端插件」筛选。在卡片中展开节点列表，找到要修改的节点并使用该行的「配置」或开关。后端全站服务单独显示。媒体镜像发送目标和站点 CDN 默认值可以从「站点配置」打开。各前端的媒体访问路径和静态资源分发地址在节点行分别设置。

保存后等待节点的 worker 回执。逐个加载时显示已就绪数和总数。离线或认证失败时保留最近上报的清单。投递耗尽可在恢复连接后点「重试」。服务端插件须先加入目标部署的 `plugins.server_enabled`。发生配置冲突时可以保留编辑，比对后重新读取最新配置。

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
