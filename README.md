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

**方式一:直接用预构建镜像**

```bash
docker pull 1768697959/interstellar-rift-server:1.0.0
```

**方式二:从源码构建**

```bash
git clone <this-repo> && cd <repo>/docker
cp .env.example .env
# 编辑 .env:填 STEAM_USER、ADMIN_PASSWORD
docker compose up -d --build
```

首次启动约 10–25 分钟(Wine 前缀 + winetricks + 下载游戏)。
之后打开 `http://<主机IP>:8080` 用面板管理。

### 只从镜像运行(不克隆仓库)

如果不想碰源码,一条 `docker run` 就够:

```bash
docker volume create ir-data

docker run -d --name ir-server \
  --restart unless-stopped \
  -p 8905:8905/udp \
  -p 8080:8080/tcp \
  -v ir-data:/srv/ir \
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
| `-v ir-data:/srv/ir` | **唯一有状态的地方**,删掉它游戏和存档就没了 |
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

## 持续集成

`.github/workflows/ci.yml` 有三个 job:

| Job | 内容 |
|---|---|
| `lint` | ShellCheck、`bash -n`、`py_compile`、compose 校验、**密钥泄漏检查** |
| `build` | 构建镜像 → 断言里面**没有游戏文件** → 跑冒烟测试 |
| `publish` | 推送到 Docker Hub(仅默认分支和 tag,PR 不推) |

冒烟测试(`docker/tests/smoke.sh`)本地也能跑:

```bash
./docker/tests/smoke.sh interstellar-rift-server:latest
```

它不需要游戏本体和 Steam 账号,验证的是我们自己的部分:面板能在无游戏时启动、认证被强制、
两个 API 返回结构正确、路径穿越被拦、未知配置键被拒、容器能优雅停止。

测试用的是 `ir-entrypoint.sh panel` 模式(只跑面板、不碰 Wine),因为 **GitHub 的 runner 上
`wineboot` 起不来** —— Wine 需要 runner 的沙箱没有提供的内核特性。这意味着 CI **不验证**
Wine 前缀的创建和游戏启动,那部分只能在真实 Docker 主机上验证。这也是为什么 `panel` 这个
子命令值得单独存在:安装坏了的时候,它仍然能给你一个只读面板去看日志。

### 启用自动推送

`publish` 需要两个仓库 secret,在 **Settings → Secrets and variables → Actions** 里加:

| Secret | 值 |
|---|---|
| `DOCKERHUB_USERNAME` | `1768697959` |
| `DOCKERHUB_TOKEN` | Docker Hub **Access Token**(Read & Write) |

没配这两个 secret 时 `publish` 会**立刻失败并提示缺什么**,不会静默跳过。

### tag 规则

| 触发 | 产生的镜像 tag |
|---|---|
| push 到 `main` | `latest`、`sha-<7位>` |
| 打 tag `v1.2.3` | `1.2.3`、`1.2`、`latest` |

发版只需:

```bash
git tag v1.1.0 && git push origin v1.1.0
```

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
