# Interstellar Rift Dedicated Server (Docker)

在 Linux 上用 **Docker + Wine** 跑 [Interstellar Rift](https://store.steampowered.com/app/363360/)
专用服务器。主机只要装 Docker,不用装 Wine、SteamCMD 或任何依赖。

> Runs the Interstellar Rift dedicated server on Linux with Docker + Wine.

## 这是什么

游戏只有 Windows 版服务端,官方不提供 Linux 支持。这个项目把它封进容器,并补上官方缺的部分:

- 镜像自带 Wine、SteamCMD、.NET 运行时
- 内置管理面板:状态、日志、**200 项配置的中文表单**、备份下载、重启、控制台命令
- **网页登录 Steam**,密码不落盘
- 定时存档 + 归档

---

## 部署

两种方式,任选一种。**都不需要克隆仓库。**

### 方式一:docker compose(推荐)

新建一个目录,在里面放两个文件。

**`compose.yml`**

```yaml
services:
  ir:
    image: 1768697959/interstellar-rift-server:latest
    container_name: ir-server
    restart: unless-stopped

    ports:
      - "8905:8905/udp"      # 游戏,必须是 UDP
      - "8080:8080/tcp"      # 面板

    volumes:
      - /home/docker/ir-data:/srv/ir

    environment:
      TZ: Asia/Hong_Kong
      SERVER_ID: "01"
      ADMIN_PASSWORD: "${ADMIN_PASSWORD}"
      SAVE_INTERVAL_SECONDS: "900"
      BACKUP_INTERVAL_SECONDS: "3600"

    ulimits:
      nofile:
        soft: 65535
        hard: 65535

    stop_grace_period: 200s
```

**`.env`**

```ini
ADMIN_PASSWORD=换成你自己的强密码
```

然后:

```bash
docker compose up -d
docker compose logs -f          # 看进度
```

### 方式二:docker run(单条命令)

```bash
mkdir -p /home/docker/ir-data

docker run -d --name ir-server --restart unless-stopped \
  -p 8905:8905/udp \
  -p 8080:8080/tcp \
  -v /home/docker/ir-data:/srv/ir \
  --ulimit nofile=65535:65535 \
  --stop-timeout 200 \
  -e TZ=Asia/Hong_Kong \
  -e SERVER_ID=01 \
  -e ADMIN_PASSWORD='换成你自己的强密码' \
  -e SAVE_INTERVAL_SECONDS=900 \
  -e BACKUP_INTERVAL_SECONDS=3600 \
  1768697959/interstellar-rift-server:latest

docker logs -f ir-server
```

### 几个参数为什么这么写

| 参数 | 原因 |
|---|---|
| `-p 8905:8905/udp` | 必须是 **UDP**,写成 TCP 客户端连不上 |
| `-p 8080:8080` | 面板默认对局域网开放。只想本机访问改成 `127.0.0.1:8080:8080` |
| `--ulimit nofile=65535` | Wine 的同步原语需要足够文件描述符,不够会**静默降级**变慢 |
| `--stop-timeout 200` / `stop_grace_period` | Docker 默认 10 秒就 SIGKILL,游戏来不及存档 |
| `ADMIN_PASSWORD` | 面板密码。**留空则面板不启动**,这是有意的 fail-closed |

---

## 首次启动会发生什么

依次三步,大约 10–25 分钟:

1. 建 Wine 前缀
2. 装 winetricks 组件(`corefonts vcrun2012 dotnet48`)
3. 尝试下载游戏 —— **这一步会失败**,因为需要你的 Steam 账号。这是预期行为

失败后容器不会退出,面板已经可用:

```
http://<主机IP>:8080
```

用 `ADMIN_PASSWORD` 登录 → **下载** 页签 → 填 Steam 账号密码 → **立刻在手机 Steam App 点批准**。
下载完成后自动继续启动服务端。

**所以 Steam 密码不需要写进任何文件或环境变量。**

## 数据在哪

默认 `/home/docker/ir-data`:

```
ir-data/
├── prefix/drive_c/Games/InterstellarRift/     游戏本体 4.7 GB
├── prefix/drive_c/users/ir/AppData/Roaming/
│   └── InterstellarRift/                      存档
├── backups/                                   归档
└── logs/console.log                           控制台日志
```

删容器、换镜像都不影响它 —— 游戏不用重新下载。**但删掉这个目录就丢存档。**

⚠️ **不要放 `/mnt/c` 或 `/mnt/e`。** 那是 9p 挂载,实测小文件操作比 ext4 慢 **4.7 倍**
(2000 次创建+stat:1970 ms vs 9169 ms),而 Wine 全是小文件操作。

## 常用操作

```bash
docker logs -f ir-server                              # 跟随日志
docker exec ir-server ir-entrypoint.sh save           # 手动存档
docker exec ir-server ir-entrypoint.sh backup         # 立刻备份
docker exec -it ir-server ir-entrypoint.sh console    # 进游戏控制台
docker stop ir-server                                 # 优雅停止(会存档)
```

以上这些(除进控制台外)面板上都能点,还额外支持**重启服务端** —— 只重启游戏进程,
面板和容器不中断。

## 版本

镜像按版本发布:**`latest` 指向最新发布的版本**(推送 `v*` tag 时更新,普通提交不发布)。
要固定版本就用版本号 tag:

```bash
docker pull 1768697959/interstellar-rift-server:1.1.1
```

可用的 tag 见 [Docker Hub](https://hub.docker.com/r/1768697959/interstellar-rift-server/tags)。

## 说明

游戏 2022 年后已停止更新,制作组不提供 Linux 支持、也没有模组计划。
本镜像**不含任何游戏文件**,游戏在运行时由 Steam 下载进你的数据目录。
使用前需在 Steam 拥有 Interstellar Rift。

GPL-3.0。
