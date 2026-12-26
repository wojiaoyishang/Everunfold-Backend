<p align="center">
  <img src="docs/assets/everunfold-banner.webp" alt="Everunfold · 星夜中展开的书页" width="880">
</p>

<h1 align="center">Everunfold Backend</h1>

<p align="center">
  <strong>后端短暂离线，已同步的公开内容仍可阅读。</strong><br>
  Everunfold 是一套可自行部署的博客与轻量 CMS。
</p>

<p align="center">
  <a href="https://github.com/wojiaoyishang/Everunfold-Deploy">安装整站</a> ·
  <a href="https://wojiaoyishang.github.io/Everunfold-Backend/welcome/quickstart.html">快速开始</a> ·
  <a href="https://wojiaoyishang.github.io/Everunfold-Backend/">后端手册</a> ·
  <a href="https://github.com/wojiaoyishang/Everunfold-Frontend">前端仓库</a> ·
  <a href="https://wojiaoyishang.github.io/Everunfold-Frontend/">前端手册</a>
</p>

<p align="center">
  <strong>预发布 · 初步测试中</strong> · <a href="docs/source/release/prerelease.rst">预发布说明</a>
</p>

## 第一次搭建，先选安装方式

**想在一台机器上安装完整博客，建议从 [Everunfold Deploy](https://github.com/wojiaoyishang/Everunfold-Deploy) 开始。** 它会把前后端一起部署，并自动配对第一个前端节点。公开阅读页和管理后台 `/admin` 都由前端提供。

| 使用场景 | 进入哪个目录 | 安装入口 |
| --- | --- | --- |
| 同机运行完整博客 | [Everunfold-Deploy](https://github.com/wojiaoyishang/Everunfold-Deploy) | 按整站安装说明选择 Docker 或原生方式 |
| 单独运行后端 API、Worker 和 Scheduler | Everunfold-Backend（本仓库） | `./setup.sh --docker install` 或 `./setup.sh --native install` |
| 给已运行的后端增加前端节点 | [Everunfold-Frontend](https://github.com/wojiaoyishang/Everunfold-Frontend) | 先在后端[邀请前端](#接入独立前端)，再到前端目录运行安装向导 |

一个实例只用一套工具维护。下文以**单独安装后端**为例。已有站点请先看[备份、接管与升级](#备份接管与升级)。

## 安装独立后端

准备 Linux 或 WSL、Bash 4+ 和 Git。提前备好 PostgreSQL 和 Redis，安装程序会检查两者的连接。新站使用专用空库，数据库账号需要有建表和修改表结构的权限。

```bash
git clone https://github.com/wojiaoyishang/Everunfold-Backend.git
cd Everunfold-Backend
```

### 用 Docker 安装

需要 Docker Engine 和 Compose v2。如果 PostgreSQL 和 Redis 已经在同一个自定义 Docker 网络，运行下面的命令，把 `everunfold-network` 换成实际网络名。

```bash
EVERUNFOLD_INSTALL_NETWORK=everunfold-network ./setup.sh --docker install
```

安装向导和运行容器都会使用这个网络。网页中填数据库和 Redis 的服务名及容器内部端口，例如 `postgresql`、`5432` 和 `redis`、`6379`。主网络名随配置保存，已安装的实例可在 `./setup.sh --docker configure` 中调整。

若两项服务都有容器可直达的地址，也可直接运行 `./setup.sh --docker install`。默认 `bridge` 网络无法按容器名查找服务。容器内的 `127.0.0.1` 指向容器自身。

### 直接在主机上安装

准备 Python 3.12 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)，确认 `uv --version` 可用。若 PostgreSQL 和 Redis 也在本机监听，可以在向导中填写 `127.0.0.1`。

```bash
./setup.sh --native install
```

### 在浏览器中完成安装

保持终端打开，在浏览器访问 `http://127.0.0.1:3080/setup`，输入终端显示的**一次性安装码**，有效期 10 分钟。在远程服务器上安装时，可在自己的电脑另开一个终端做 SSH 端口转发。

```bash
ssh -N -L 3080:127.0.0.1:3080 user@server
```

把 `user@server` 换成自己的登录地址，再在本机浏览器打开上面的安装页。若端口冲突，启动安装前设置 `EVERUNFOLD_INSTALL_PORT`，并同步调整转发命令和浏览器地址。

1. **连接数据服务。** 分项填写 PostgreSQL 和 Redis 的主机、端口、账号、密码和数据库名。密码按原文填写，向导会处理特殊字符。运行 Redis 使用 0 号库，任务队列默认使用 1 号库。
2. **设置博客。** 填写站点名称、默认语言、时区和后端 API 地址。公网填写完整 HTTPS 根地址，例如 `https://api.example.com`，省略 `/v1`。前端来源填写后端实际看到的内部调用来源 IP 或 CIDR。
3. **设置两个密码。** 在「管理员」中设置登录名和至少 12 个字符的密码，稍后在前端 `/admin` 登录。展开「节点控制台与 HTTPS 反代」，给后端 `/_nodes` 设置另一个至少 12 个字符的密码，首次添加前端时会用到。如果留空，系统会随机生成，之后可以在终端助手中重设。
4. **检查配置并创建站点。** 核对连接检测和数据库状态，点「创建站点」。网页出现「配置已保存」后，到终端查看构建、迁移、创建管理员、登记插件和启动服务的结果。原生方式在前台运行三个进程，保持终端打开，按 Ctrl+C 可停止。

如果保存配置后构建中断，先解决终端报错。确认目标仍是本次新建的空库，可在同一目录执行 `./setup.sh --docker init-deploy` 或 `./setup.sh --native init-deploy` 继续。若已完成初始化，直接用 `deploy` 构建并启动。网页安装保存的配置会关闭日后启动时的空库自动初始化。

### 让节点控制台可以访问

独立后端默认发布到宿主机 `127.0.0.1:8001`。API 与节点控制台共用端口。先在服务器上检查服务，`live` 表示进程可响应，`ready` 返回 HTTP 200 且 `data.status` 为 `ready` 表示数据库、Redis 和表结构检查已通过。

```bash
curl -i http://127.0.0.1:8001/health/live
curl -i http://127.0.0.1:8001/health/ready
```

按安装时填写的后端发布地址访问 `/_nodes`。原生本机调试可用 `http://127.0.0.1:8001/_nodes`。HTTP 回环访问还要求后端看到的直连来源也是回环地址。Docker 端口转发后来源可能变成网桥网关，推荐使用 HTTPS 反向代理。

以 `https://api.example.com` 为例，宿主机反代转发到 `http://127.0.0.1:8001`，保留原始 `Host`，覆盖设置 `X-Forwarded-Proto: https`。在「直连 HTTPS 反代的来源 IP」填写**最后一跳代理连接后端时的实际 IP**，多个 IP 用逗号分隔。例如请求经过隧道和 Nginx 后才到应用，核对后端拒绝日志的 `peer_ip`，可能是 Nginx 地址或 Docker 网桥网关。前端调用 API 的来源规则与此分开设置。

## 接入独立前端

**新增节点可用邀请，已有固定配对继续沿用。** 每个前端使用独立的节点 ID 和双向令牌。后端 Worker 通过「内部接收器」投递内容，前端通过后端 API 拉取数据、上报发布地址。两个方向都要能连通，并分别配置允许的直连来源。

### 方法一　在后端邀请新节点

安装时可以在「前端节点」里多次点「添加待邀请前端」，预填不同的 ID。例如，一个后端可以同时服务 `web-east` 和 `web-west`，也可以先单独启动，之后再加前端。预填时要设置后端控制台密码。安装完成后，已规划的 ID 会出现在节点控制台。每台机器单独邀请，核对时可以切换不同的申请。每个 ID 同时只允许一份有效邀请。

1. 用后端控制台密码登录 `https://api.example.com/_nodes`。点「邀请前端」，输入未登记、未配对的节点 ID，例如 `web-remote`，生成 10 分钟内有效的一次性邀请码。关闭窗口后不会再显示该码。
2. 在[前端仓库](https://github.com/wojiaoyishang/Everunfold-Frontend)运行 `./setup.sh --docker install` 或 `./setup.sh --native install`。输入前端终端的安装码解锁后，填写后端发布地址、邀请码、前端发布地址和内部接收器根地址。接收器与前端网页共用端口，例如同一自定义网络内的 `http://everunfold-frontend:3000`。
3. 在后端核对两边的校验码、节点 ID、前端发布地址、内部接收器和来源 IP。使用可信私网 HTTP 接收器时勾选相应选项。点「授权接入」后，前端向导会领取一次性凭据，后端自动登记并启用节点，安排首次同步。
4. 在前端填写允许后端调用此节点的来源 IP 或 CIDR。必要时指定后端内部地址，例如 `http://everunfold-backend:8001`。完成检查和启动后，在后端查看该节点的同步结果。

邀请使用前可在后端撤销。若领取后安装中断，先查节点清单和前端配置，已兑换的邀请不能再次使用。需要停用时在节点清单操作。

### 方法二　保留固定配对或导入 Base64

如果在部署配置中已经指定了节点 ID 和接收器，去 `/_nodes` 找到对应的待登记配对，选择「配置并登记」并启用。已启用的节点无需重新登记。整站 Deploy 配对的本机节点也应保留，用另一个 ID 邀请其他前端。

要手动建立固定配对，在后端 `./setup.sh --docker configure` 的「前端配对」中填写节点 ID、内部接收器和来源，保存后运行 `./setup.sh --docker export-node`。原生方式把命令中的 `--docker` 换成 `--native`。若新增令牌，重新启动后端，使 API 和 Worker 加载它们。

在新前端安装页选择 Base64 导入，或在前端目录执行 `./setup.sh --docker --connection-base64`，按提示粘贴单行编码。编码含双向令牌，请按密钥保管。完成后在后端登记并启用对应配对。通过控制台修改的节点绑定存入 PostgreSQL，覆盖同一节点的部署默认值。

### 确认首次发布

前端启动后，检查前端的 `/health/ready`，打开 `https://blog.example.com/admin`，用建站时设置的管理员账号登录。发布一篇测试文章，确认节点已应用目标版本，再打开公开文章页核对正文。Worker 投递快照后，还要等前端校验、落盘并返回回执。[了解发布与节点回执](https://wojiaoyishang.github.io/Everunfold-Backend/backend/nodes.html)

已有完整有效快照时，前端能在后端短暂离线时继续提供已同步的公开文章和页面。登录、评论等实时操作仍需连接后端。

## 备份、接管与升级

### 先备份原站

暂停写入，备份 PostgreSQL、根配置 `config.yaml`、应用与 TOTP 主密钥、节点连接和自有插件。另存上传文件及实际数据目录。独立 Docker 默认使用 `docker/data/`，原生方式默认使用 `var/instance/`。确认[备份可恢复](docs/source/operations/recovery.rst)后再迁移数据库。部署工具不会替你备份数据库，切换代码版本也不会撤销数据库变更。

可通过 `CONFIG_FILE` 指定配置路径，建议使用绝对路径。安装、检查和后续升级应使用同一文件。相对路径从后端仓库根目录计算。避免手动修改助手生成的 `config.runtime.toml`、`.env` 和 `runtime.env`。[配置字段说明](docs/source/operations/configuration.rst)

### 接管已有站点

恢复原配置和密钥，核对数据目录、目标数据库和 Docker 网络。按原运行方式执行 `./setup.sh --docker install` 或 `./setup.sh --native install`。识别已有配置时会进入「接管已有站点」，核对原站信息后确认接管。向导只接受迁移版本匹配的原库，保留原账号和节点。若出现「创建站点」或提示原库为空，先检查配置路径和库名。若提示需要迁移，先执行下面的升级步骤。

### 更新独立后端

独立 Docker 使用只读挂载的后端源码。先停止旧容器，再更新其挂载的代码。下例的 `everunfold-backend` 是默认容器名，已改名时请替换。逐条执行，前一步成功后再继续。

```bash
docker stop --time 130 everunfold-backend
git pull --ff-only
./setup.sh --docker migrate
./setup.sh --docker start
```

Docker 的 `migrate` 会构建镜像、移除旧容器、执行数据库迁移和检查。无需迁移时，可用 `./setup.sh --docker deploy` 代替最后两条命令。

原生部署先停止旧的 API、Worker 和 Scheduler。执行以下命令，无需迁移时可跳过 `migrate`。

```bash
git pull --ff-only
./setup.sh --native build
./setup.sh --native migrate
./setup.sh --native start
```

更新后重新检查后端就绪状态和前端同步回执。整站部署的升级按 [Everunfold Deploy](https://github.com/wojiaoyishang/Everunfold-Deploy) 的说明执行。

## 常见问题

| 遇到的情况 | 先检查 |
| --- | --- |
| 安装时无法连接数据库 | 检查应用所在网络里的主机名、端口、凭据及目标库权限。Docker 网络在首次安装时通过 `EVERUNFOLD_INSTALL_NETWORK` 指定。 |
| `live` 正常，`ready` 返回 503 | 查看响应中的 `data.checks`。构建后用 `./setup.sh --docker check` 或 `./setup.sh --native check` 检查连接和迁移状态。 |
| `/_nodes` 返回 404 | 检查控制台开关、发布地址、反代的 Host、HTTPS 转发头和实际直连 IP。若忘记控制台密码，在终端配置助手的「节点控制台」中重新设置，保存后重启。 |
| 发布后前台仍显示旧版 | 检查节点启用状态、Worker 和 Scheduler 日志。遇到 `peer_not_allowed` 或 `token_mismatch` 时，按请求方向核对实际来源和对应令牌。可在控制台对目标节点重试同步。 |

更多操作见[后端部署教程](deploy/README.md)、[后端镜像说明](docker/README.md)和[故障排查](docs/source/backend/troubleshooting.rst)。

## 关于开发

后端使用 FastAPI 和 PostgreSQL 管理内容、草稿、账号权限、两步验证、评论和通知。发布时在同一事务中登记待投递记录，支持公开查询缓存、站点维护和后端插件。

Everunfold 是一个 **vibe coding 项目**。项目发起人 [@wojiaoyishang](https://github.com/wojiaoyishang) 确定架构、模块边界和关键设计，借助 AI 实现，并通过代码审查和联调持续优化。

在后端开发环境运行检查。

```bash
uv run --locked ruff check .
uv run --locked pytest
```

## 源码入口

| 路径                                                             | 职责                                    |
| ---------------------------------------------------------------- | --------------------------------------- |
| [`app/entrypoints/`](app/entrypoints/)、[`app/core/`](app/core/) | API、Worker、Scheduler 的入口和运行基础 |
| [`app/modules/`](app/modules/)、[`app/plugins/`](app/plugins/)   | 业务模块、插件运行时和内置扩展          |
| [`migrations/`](migrations/)、[`contracts/`](contracts/)         | Alembic 数据库迁移和版本化接口契约      |
| [`tools/`](tools/)、[`tests/`](tests/)                           | 运维命令、契约导出和测试                |

后台操作见 [站点使用指南](https://wojiaoyishang.github.io/Everunfold-Backend/usage/index.html)。手册源码和发布方法见 [RST 文档](docs/source/index.rst) 与 [文档构建说明](docs/source/release/documentation.rst)。技术决策与交接记录见 [设计索引](docs/README.md)。

开发交接见 [AI 开发协作约定](docs/handoff/AGENTS.md)和[当前状态](docs/handoff/STATUS.md)。

## 致谢与许可

- 感谢 **WordPress**。内容管理、媒体库和后台编辑流程参考了 WordPress，原项目采用 GNU GPL v2 或更新版本。 [源码仓库](https://github.com/WordPress/wordpress-develop) · [许可声明](https://wordpress.org/about/license/)
- 感谢 **solstice23 的 WordPress Argon 主题**。Everunfold 的默认阅读主题借鉴了 Argon 1.3.5 的横幅、侧栏和阅读交互，以 React 和 Next.js 实现。Argon 上游声明采用 **GNU GPL v3.0**。 [源码仓库](https://github.com/solstice23/argon-theme) · [LICENSE](https://github.com/solstice23/argon-theme/blob/v1.3.5/LICENSE)
- **Elementor** 的组件面板和实时画布为可视化编辑器提供了交互参考。 [源码仓库](https://github.com/elementor/elementor)

Everunfold 的项目级许可证尚待确定。前端随附来自 Argon 1.3.5 的贴纸，其中「花！」的来源项目声明使用 CC BY 4.0。主题背景和演示图片另有来源记录，部分素材的再分发授权仍待核实。 [花！素材库与许可](https://github.com/k4yt3x/flowerhd#开源许可) · [前端主题素材清单](https://github.com/wojiaoyishang/Everunfold-Frontend/blob/main/src/themes/argon/assets/sources.json) · [演示图片来源](https://github.com/wojiaoyishang/Everunfold-Frontend/blob/main/public/reference/sources.json)
