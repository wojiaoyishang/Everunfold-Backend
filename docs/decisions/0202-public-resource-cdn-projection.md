# ADR 0202 CDN 分发与公开资源解析

状态：已采纳。按用户要求，媒体库和主题自带资源独立分发，前端统一从资源解析入口应用插件重写。

- 管理接口增加可选 `settings.frontend.theme`（主题资源发布目录的 HTTPS 根）。例如 `https://static.example.com/themes` 配合前端仓 `public/themes/argon/background/campfire.webp`，公开地址为 `https://static.example.com/themes/argon/background/campfire.webp`。主题资源不回退到媒体库或通用前端图片 CDN。
- `settings-v1` 1.68.0 的公开 `cdn` 投影保留既有前端字段，并在媒体规则已启用时下发 `media` 及 `media_base_url`。后者只取已发布的媒体地址根，默认 `<BACKEND_BASE_URL>/media`；没有公开发布根时为 `/media`。不下发接收器、内部 API 地址、令牌或磁盘位置。
- 公开封面和媒体库作者头像使用现有媒体地址及稳定对象键，不改写数据库中的发布记录。媒体前缀仍按 `<HTTPS 前缀>/<object_key>` 出址，适配原件回源与镜像公开路径；手工输入的外部 URL 不作为媒体库记录。媒体 CDN 或主题 CDN 的有效规则变更随原公开设置可靠投递与审计提交。
- 保留后端原媒体接口的 `307` 和 `/_cdn/origin/media/<object_key>` 无跳转回源，兼容其他 API 消费者。原件权限与可用性判断、上传后自动同步不变。

无需数据库迁移。现有 CDN 配置保持原值；请先升级各前端节点的严格接收契约，再更新后台。保存新的有效 CDN 规则会自动发布；已有配置不需重填，可通过节点重新同步公开设置，让当前媒体规则下发。
