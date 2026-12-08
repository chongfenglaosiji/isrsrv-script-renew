# Interstellar Rift Dedicated Server (Docker)

在 Linux 上用 **Docker + Wine** 跑 [Interstellar Rift](https://store.steampowered.com/app/363360/)
专用服务器。主机只要 Docker,一条 `docker compose up -d` 起服。

> Runs the Interstellar Rift dedicated server on Linux with Docker + Wine.

## 这是什么

游戏只有 Windows 版服务端,官方不提供 Linux 支持。这个项目把它封装成容器,并补上官方缺的部分:

- 镜像自带 Wine、SteamCMD、.NET 运行时,**主机不需要装任何依赖**
- 内置管理面板:状态、日志、**200 项配置的中文表单**、备份下载、重启、控制台命令
- **网页登录 Steam**,密码不落盘
- 定时存档 + 归档,可下载

## 快速开始

```bash
cd docker
cp .env.example .env
```

`.env` 里**只需要改两项**:

| 变量 | 说明 |
|---|---|
| `ADMIN_PASSWORD` | 面板密码。**留空则面板不启动**(fail-closed) |
| `STEAM_USER` | 拥有该游戏的 Steam 账号。**密码留空** —— 在网页里登录 |

然后:

```bash
docker compose up -d --build
```

首次启动 10–25 分钟:建 Wine 前缀 → 装 winetricks 组件 → 尝试下载游戏。

**下载会失败,这是预期行为** —— 该 appid 需要你的 Steam 账号。此时面板已经可用:

```
http://<主机IP>:8080
```

用 `ADMIN_PASSWORD` 登录 → **下载** 页签 → 输入账号密码 → **立刻在手机 Steam App 点批准**。
下载完成后自动继续启动服务端。

## 数据在哪

默认 `/home/docker/ir-data`,可用 `.env` 的 `IR_DATA` 改:

```
ir-data/
├── prefix/drive_c/Games/InterstellarRift/     游戏本体 4.7 GB
├── prefix/drive_c/users/ir/AppData/Roaming/
│   └── InterstellarRift/                      存档(server_01、userdb_01)
├── backups/                                   归档
└── logs/console.log                           控制台日志
```

重建容器、换镜像、`compose down` 都不会动它 —— **游戏不用重新下载**。
Windows 上可以打开 `\\wsl$\Debian\home\docker\ir-data` 直接浏览。

⚠️ **不要放 `/mnt/c` 或 `/mnt/e`。** 那是 9p 挂载,实测小文件操作比 ext4 慢 **4.7 倍**
(2000 次创建+stat:1970 ms vs 9169 ms),而 Wine 全是小文件操作。

## 常用操作

```bash
docker compose stop                              # 优雅停止(会存档)
docker compose start                             # 启动
docker compose logs -f                           # 跟随日志
docker exec ir-server ir-entrypoint.sh save      # 手动存档
docker exec ir-server ir-entrypoint.sh backup    # 立刻备份
docker exec -it ir-server ir-entrypoint.sh console   # 进游戏控制台
docker compose run --rm ir update                # 更新游戏
```

以上这些(除进控制台外)面板上都能点,还额外支持**重启服务端**(只重启游戏进程,面板和容器不断)。

## 只用镜像(不克隆仓库)

```bash
mkdir -p ~/ir-data

docker run -d --name ir-server --restart unless-stopped \
  -p 8905:8905/udp -p 8080:8080/tcp \
  -v ~/ir-data:/srv/ir \
  --ulimit nofile=65535:65535 --stop-timeout 200 \
  -e ADMIN_PASSWORD='换成强密码' \
  1768697959/interstellar-rift-server:1.0.0
```

首次启动流程与上面完全相同(匿名下载失败 → 面板登录 → 自动继续)。

## 仓库结构

```
docker/         容器方案:Dockerfile、entrypoint、面板、compose、tests
docs/           决策记录(ADR)与调查笔记
```

完整文档 → [docker/README.md](docker/README.md)

## 说明

游戏 2022 年后已停止更新,制作组不提供 Linux 支持、也没有模组计划。
本仓库**不含任何游戏文件**,使用前需在 Steam 拥有 Interstellar Rift。

本仓库的前身是 [7thCore 的 IsRSrv-Script](https://github.com/7thCore)(systemd + tmux 的 Bash 方案),
现已重写为容器形态;旧脚本保留在 git 历史中。

## 许可

GPL-3.0,见 [LICENSE.md](LICENSE.md)。原项目版权归 7thCore 所有,本容器化重写沿用同一许可证。
