媒体、字体与存储
================

从媒体库到文件
--------------

``app/modules/media/router.py`` 提供媒体管理与公开读取。
客户端先通过授权接口上传文件，再使用响应中的资源标识建立内容引用。

1. 用 ``POST /v1/admin/media/upload`` 上传原始文件字节，Content-Type 为
   ``application/octet-stream``。前端指定 ``defer=true`` 获取逐文件状态。
2. 服务检查尺寸、媒体类型和文件内容。校验入口见 ``upload_validation.py``、
   ``media_validation.py``，图像处理见 ``image_processing.py``。
3. 用 ``GET /v1/admin/media/upload?upload_id=...`` 读取本人的上传回执。
   入队尚未完成；只有 ``ready`` 状态含附件和链接。
4. 用 ``/v1/admin/media/detail`` 查看资源，或者用
   ``/v1/admin/media/query`` 查看媒体库列表。发布的媒体由
   ``/media/{object_key:path}`` 按对象键读取。路由只返回就绪且未删除的对象。

``app/modules/media/storage.py`` 的 ``LocalObjectStorage`` 使用部署配置的
``[media].uploads_path``。应用使用数据库记录识别对象，运维需同步备份数据库与媒体目录。
公开基础地址和底层磁盘目录分别按其用途配置。

同步到前端节点
--------------

在管理后台选中已配对的节点，打开「媒体同步」并启用。同步沿用节点已有的内部接收地址和凭据；
不需要再填投递网址、令牌或开放新端口。「后端发送」可启停全站投递，并显示部署配置的原件目录、
请求超时、最大尝试次数、投递批量和任务状态。全站停发不清除节点设置；关闭某节点的同步不影响其他节点，
也不删除该节点上已存文件。

页面自动检查接收端状态，分别显示待投递、失败和最近确认时间。「立即同步」会补扫已有媒体，
并重新排队已耗尽重试的项；仍在传输或已经确认的项不会因重复点击而重发。
操作结果以吐司提示；排队成功不等于文件已经落盘，应以接收回执为准。

新文件启用投递时，上传项单独等待接收节点确认，不用全站投递计数判断上传完成。
失败策略 ``[media_mirror].upload_failure_policy`` 默认为 ``continue``，保留原件并提示警告；
设为 ``rollback`` 则不发出链接，清理原件并登记镜像删除。新流程要求数据库显式迁移
``0071_media_upload_workflow``，再升级 API、Worker、Scheduler 并重新登记发送插件。

在所选节点保存「媒体库数据接收位置」和「资源访问方式」后，投递等待接收端进程确认新的节点策略。
接收位置留空沿用部署默认目录，例如 ``media-mirror/<node_id>/<source_epoch>/uploads``；
设置 ``library/archive`` 则写入默认目录旁的 ``<默认目录>.locations/library/archive/.objects``，
不能使用磁盘绝对路径或发布目录。目录变更会将已确认的对象重新排队，旧副本保留；
切换期间新的读取入口可能暂时找不到尚未重投的文件。备份前端副本时，应保留默认目录、其旁的
``<默认目录>.everunfold-mirror`` 状态目录及自定义目录所在的 ``<默认目录>.locations``。

资源访问可沿用部署、仅内部接收或使用站内路径，例如 ``/media-files``。
默认部署未设置公开路径则不对公网开放；仅内部接收会覆盖部署的公开路径。
公开读取只返回当前目录内就绪的公开对象，不改变投递地址或已发布内容的链接；只修改公开路径不会重投。
接收策略变更不改变发送方对本次上传已经冻结的节点集合。

引用、删除与导出
----------------

变更已有资源前，检查哪些文章、页面或设置在引用。
通过 ``/v1/admin/media/remove-preview`` 查看影响，再按预览结果提交删除。
引用与删除逻辑见 ``references.py``、``removal_plan.py`` 和 ``removal.py``。
记录恢复由 ``/v1/admin/media/restore`` 处理。验证时同时查看媒体库、读者端和节点快照。

字体管理入口在 ``app/modules/media/fonts.py`` 和同模块的路由中。
公开样式 ``GET /v1/fonts.css`` 根据有效字体生成。
个人头像使用单独的账号管理接口，见 ``app/modules/auth/avatar_router.py``。
