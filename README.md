# Interstellar Rift Dedicated Server (Docker)

在 Linux 上用 **Docker + Wine** 跑 [Interstellar Rift](https://store.steampowered.com/app/363360/) 专用服务器。
不需要 systemd、不需要在主机装任何依赖,一条 `docker compose up -d` 起服。

> Run the Interstellar Rift dedicated server on Linux with Docker and Wine.
> No systemd, no host-side packages, one `docker compose up -d`.

---

## 这是什么

Interstellar Rift 只有 Windows 版服务端,官方也不提供 Linux 支持。
这个项目把它封装成容器,并补上官方缺失的部分:

- **一键部署** —— 镜像里带 Wine、SteamCMD、.NET 运行时,主机只要 Docker
- **内置管理面板** —— 状态、日志、服务器配置(200 项全中文)、备份下载
- **网页登录 Steam** —— 首次下载在浏览器里完成,密码不落盘
- **自动存档与备份** —— 定时存档 + 归档,可下载
- **可复现的构建** —— 游戏文件不进仓库,`bake.sh` 从你自己的副本构建

## 快速开始

整个部署只有两个需要你碰的文件:**`.env`(你的配置和密码)** 和 **`docker-compose.yml`(编排)**。
下面把它们逐项讲清楚。

### 第 1 步:配置 `.env`

```bash
cd docker
cp .env.example .env
```

`.env` 里最常改的是这四个:

| 变量 | 作用 | 必须改吗 |
|---|---|---|
| **`ADMIN_PASSWORD`** | **管理面板的登录密码**。留空则面板不启动(fail-closed 设计) | **是** |
| `STEAM_USER` | 拥有 Interstellar Rift 的 Steam 账号。**密码不要写这里**,在网页里登录 | 是 |
| `SERVER_ID` | 服务器实例编号,会成为 `server_<id>.json` 的文件名 | 否 |
| `GAME_PORT` | 宿主上的游戏端口,默认 8905/UDP | 否 |

完整的 `.env` 长这样(注释已省略):

```ini
STEAM_USER=你的steam账号
STEAM_PASS=                    # 留空!密码在面板里输,不落盘

SERVER_ID=01
GAME_PORT=8905

ADMIN_PASSWORD=改成你自己的强密码
ADMIN_PORT=8080
ADMIN_BIND=0.0.0.0             # 0.0.0.0=局域网可访问;127.0.0.1=仅本机
```

> `.env` 已在 `.gitignore` 里。`STEAM_PASS` 一旦填了,它会出现在容器环境变量中,
> 任何能执行 `docker inspect` 的人都能看到 —— 所以默认留空。

### 第 2 步:看懂 `docker-compose.yml`

[`docker/docker-compose.yml`](docker/docker-compose.yml) 只有一个服务:

```yaml
name: interstellar-rift

services:
  ir:
    build:
      context: .
      target: runtime          # 只建"运行时"层,不含游戏
      args:
        PUID: "1000"
        PGID: "1000"
        BASE_IMAGE: "debian:trixie-slim"
        WINE_PACKAGES: "wine wine64 wine32:i386"
    image: interstellar-rift-server:latest
    container_name: ir-server

    environment:
      SERVER_ID: "01"
      TZ: "Asia/Hong_Kong"
      STEAM_USER: ""           # 来自 .env
      STEAM_PASS: ""
      ADMIN_PASSWORD: ""       # 来自 .env
      ADMIN_PORT: "8080"
      ADMIN_BIND: "0.0.0.0"
      WINE_SYNC: "fsync"
      IR_NOSSL: "1"
      SAVE_INTERVAL_SECONDS: "900"
      BACKUP_INTERVAL_SECONDS: "3600"

    volumes:
      - ir-data:/srv/ir         # 唯一有状态的地方

    ports:
      - "8905:8905/udp"        # 游戏
      - "0.0.0.0:8080:8080"    # 面板

    ulimits:
      nofile: { soft: 65535, hard: 65535 }

    stop_grace_period: 200s
    restart: unless-stopped

    volumes:
      - /home/docker/ir-data:/srv/ir   # 游戏 + 存档,唯一有状态的地方
```

每一段为什么这么写:

| 配置 | 原因 |
|---|---|
| `target: runtime` | Dockerfile 里有第三个 `baked` 阶段需要本地游戏目录;不指定的话普通构建会失败 |
| `volumes: /home/docker/ir-data:/srv/ir` | **唯一有状态的地方**,删掉它就丢游戏和存档。见下方「数据放哪」 |
| `-p 8905:8905/udp` | 必须是 **UDP**,写成 TCP 客户端连不上 |
| `-p 0.0.0.0:8080:8080` | 面板默认对局域网开放。改 `127.0.0.1` 变成只有本机能访问 |
| `ulimits.nofile: 65535` | Wine 的同步原语需要足够文件描述符,不够会**静默降级**变慢 |
| `stop_grace_period: 200s` | Docker 默认 10 秒就 SIGKILL,游戏来不及存档。这里给 200 秒 |
| `restart: unless-stopped` | 崩溃自动拉起;你手动停的不受影响 |
| `BASE_IMAGE` / `WINE_PACKAGES` | 万一 `IR.exe` 在某个 Wine 版本起不来,改这两个就能降级,不用改代码 |
| `IR_NOSSL: 1` | Wine 下主服 SSL 不通,`-nossl` 是让服务器列表能注册的开关 |

### 数据放哪(游戏本体与存档)

默认挂到 `/home/docker/ir-data`(可用 `.env` 里的 `IR_DATA` 改)。里面是:

```
ir-data/
├── prefix/drive_c/Games/InterstellarRift/      游戏本体,4.7 GB
├── prefix/drive_c/users/ir/AppData/Roaming/
│   └── InterstellarRift/                       存档:server_01/、userdb_01/
├── backups/                                    每小时归档
└── logs/console.log                            游戏控制台
```

**为什么用绑定目录而不是 Docker 卷:**

- 重建容器、`compose down`、换镜像都不影响它 —— **不用重新下载 4.7 GB**
- 能直接看到、复制、备份,不经过 Docker
- Windows 上可以打开 `\\wsl$\Debian\home\docker\ir-data` 浏览

**但绝不能放在 `/mnt/c` 或 `/mnt/e`。** 这两个是 9p 挂载,实测小文件操作比 WSL 的
ext4 慢 **4.7 倍**(2000 次创建+stat:ext4 1970 ms,`/mnt/e` 9169 ms)。Wine 恰恰是
海量小文件操作 —— 放过去会让存档和加载明显变卡。

想用 Docker 命名卷的话,把 compose 里那行换成 `- ir-data:/srv/ir` 即可(卷在文件底部已声明)。

**游戏本体可以重新下载,存档不能。** 所以真正该备份的是 `AppData/Roaming/InterstellarRift`
和 `backups/`:

### 第 3 步:启动

```bash
docker compose up -d --build     # 首次:构建 + 启动
docker logs -f ir-server         # 看实时日志
```

首次启动 10–25 分钟,依次做三件事:

1. 创建 Wine 前缀(`wineboot`)
2. 装 winetricks 组件(`corefonts vcrun2012 dotnet48`)
3. 尝试下载游戏 —— **这一步会失败**,因为需要你的 Steam 账号

失败是预期行为:入口会停在"等待游戏文件"状态(默认 30 分钟),这时面板已经可用:

```
http://<主机IP>:8080
```

用 `ADMIN_PASSWORD` 登录 → **下载** 页签 → 填账号密码 → **立刻去手机上的 Steam App 点批准**。
下载完成后会自动继续启动服务端。

### 常用操作

```bash
docker compose stop                    # 优雅停止(会存档)
docker compose start                   # 启动
docker compose logs -f                 # 跟随日志
docker exec -it ir-server ir-entrypoint.sh console   # 进游戏控制台
docker exec ir-server ir-entrypoint.sh save          # 手动存档
docker exec ir-server ir-entrypoint.sh backup        # 立刻备份
docker compose run --rm ir update      # 更新游戏
```

### 只从镜像运行(不克隆仓库)

如果不想碰源码,一条 `docker run` 就够:

```bash
mkdir -p ~/ir-data

docker run -d --name ir-server \
  --restart unless-stopped \
  -p 8905:8905/udp \
  -p 8080:8080/tcp \
  -v ~/ir-data:/srv/ir \
  --ulimit nofile=65535:65535 \
  --stop-timeout 200 \
  -e TZ=Asia/Hong_Kong \
  -e SERVER_ID=01 \
  -e ADMIN_PASSWORD='换成你自己的强密码' \
  -e SAVE_INTERVAL_SECONDS=900 \
  -e BACKUP_INTERVAL_SECONDS=3600 \
  1768697959/interstellar-rift-server:1.0.0
```

参数说明:

| 参数 | 作用 |
|---|---|
| `-p 8905:8905/udp` | 游戏端口,必须映射 UDP |
| `-p 8080:8080/tcp` | 管理面板。只想本机访问就改成 `-p 127.0.0.1:8080:8080` |
| `-v ~/ir-data:/srv/ir` | **唯一有状态的地方**,删掉它游戏和存档就没了。**不要放 `/mnt/c`、`/mnt/e`**,见上文「数据放哪」 |
| `--ulimit nofile=65535` | Wine 的同步原语需要足够文件描述符 |
| `--stop-timeout 200` | 给游戏留足存档与退出的时间,默认 10 秒会被强杀 |
| `ADMIN_PASSWORD` | 面板密码。**留空则面板不启动**,这是有意的 fail-closed 设计 |

**首次启动的流程:**

1. 容器起来后面板立刻可用(`http://<主机IP>:8080`)
2. 入口会先尝试匿名下载 Steam → 必然失败(该 appid 是带 EULA 的游戏本体),约 10 秒
3. 然后停在"等待游戏文件"状态(默认 30 分钟)
4. 你打开面板 → **下载** 页签 → 填 Steam 账号密码 → **立刻去手机批准**
5. 下载完成后自动继续启动服务端

所以**不需要把 Steam 密码写进任何地方**,面板里用完即弃。

常用操作:

```bash
docker logs -f ir-server                              # 看服务端日志
docker exec -it ir-server ir-entrypoint.sh console     # 进游戏控制台
docker logs ir-server 2>&1 | tail -40                  # 下载失败时看这里
```

## 详细文档

**完整文档见 [docker/README.md](docker/README.md)**,包括:

- Steam 登录(含手机令牌)与下载
- 面板各页签用法
- 200 项服务器配置的中文说明
- Wine 版本降级路线
- 性能测量方法(`profile/bench.sh`)
- 已知的两个 Wine 兼容性硬性要求

## 仓库结构

```
docker/                 容器方案(当前维护)
├── Dockerfile          Wine + SteamCMD + .NET + 管理面板
├── docker-compose.yml  单容器编排
├── entrypoint.sh       生命周期:装游戏、起服、存档、备份、优雅关服
├── admin.py            管理面板(标准库单文件,无第三方依赖)
├── bake.sh             把游戏烘进镜像(自包含部署)
├── profile/            性能采样与基准测试
├── tests/smoke.sh      CI 用的冒烟测试(本地也能跑)
└── README.md           完整文档
.github/workflows/ci.yml  lint + build + 发布到 Docker Hub
docs/
├── adr-0001-stay-on-wine.md   Wine 取舍决策记录(含实测数据)
└── ssl-investigation.md       主服 SSL 问题的调查步骤
```

## 说明

**这个游戏已经停止维护**(最后更新 2022 年),制作组 Split Polygon 表示不提供 Linux 支持、
也没有计划提供模组支持。本项目的定位是在这种前提下,尽量让专用服务器还能稳定跑起来。

服务端本体由 Steam 在运行时下载,**本仓库不包含任何游戏文件**。
使用前你需要在 Steam 拥有 Interstellar Rift。

## 关于旧版

本仓库的前身是 [7thCore 的 IsRSrv-Script](https://github.com/7thCore) —— 一套基于 systemd +
tmux 的 Bash 方案(2000+ 行)。它在裸机上验证过完整可用,本项目是在它的基础上重写为容器形态的。

旧版的脚本与 systemd 单元已在本仓库移除,但**仍保留在 git 历史中**:

```bash
git log --all --diff-filter=D --name-only | grep isrsrv
git show <commit>:isrsrv-script.bash
```

迁移到容器时遇到的问题与取舍写在 [docs/adr-0001-stay-on-wine.md](docs/adr-0001-stay-on-wine.md)。

## 许可

GPL-3.0,见 [LICENSE.md](LICENSE.md)。

原项目版权归 7thCore 所有;本容器化重写沿用同一许可证。
