# 容器化部署 · 详细文档

安装与快速上手见[根 README](../README.md)。这里写运维细节和踩过的坑。

## 为什么用 Wine

游戏只有 Windows 版服务端,官方不提供 Linux 支持。实测 Wine 对**纯计算**几乎无损
(3 亿次整数迭代:Wine 228 ms vs 原生 226 ms),代价集中在文件 IO(**1.9 倍**)。
取舍与数据见 [ADR-0001](../docs/adr-0001-stay-on-wine.md)。

## Steam 账号:EULA 是硬门槛

appid **363360** 是零售游戏本体(带 EULA),不是可匿名下载的专用服务端。所以:

- 登录账号必须**拥有** Interstellar Rift
- 匿名登录能成功,但会停在 `Missing configuration`(已实测确认)

### 两种认证方式

**A(推荐):网页登录。** 只填 `STEAM_USER`,密码留空。首次启动后打开面板 → **下载** 页签 →
输入密码 → 立刻在手机 Steam App 批准。密码只用于那一次 `steamcmd +login`,用完即弃,
不写盘、不进容器环境。成功后卷内留下 sentry 文件,之后更新都不再需要密码。

**B:写进 `.env` 的 `STEAM_PASS`。** 无人值守时方便,但它会出现在容器环境变量里 ——
任何能执行 `docker inspect` 的人都能看到。

### 什么时候还需要 Steam 凭据

| 场景 | 需要 |
|---|---|
| 首次下载游戏 | 是 |
| `docker compose run --rm ir update` 更新 | 通常不用(sentry 有效) |
| 换机器 / 删了 `home/.steam` | 是 |
| 日常启动、重启、存档 | **不需要** |

## 数据布局

`$IR_DATA`(默认 `/home/docker/ir-data`)→ `/srv/ir`。用绑定目录而非命名卷:
重建容器、换镜像、`compose down` 都不影响它,游戏不用重新下载,而且能直接备份。

```
/srv/ir/
├── prefix/drive_c/Games/InterstellarRift/   游戏本体 4.7 GB(Build/ 里是 IR.exe 等)
├── prefix/drive_c/users/ir/AppData/Roaming/
│   └── InterstellarRift/                    存档:server_01/、userdb_01/、workshop_01/
├── steamcmd/                                steamcmd 与登录状态(从镜像播种)
├── home/.steam/                             sentry 文件
├── logs/console.log                         游戏控制台 + wine stderr
├── backups/<时间戳>_<SERVER_ID>.tar.gz       归档
├── run/tmux.sock                            控制台 socket
└── .state/                                  标记、wineboot 日志、待生效的配置改动
```

⚠️ **必须放在 Linux 文件系统上。** `/mnt/c`、`/mnt/e` 是 9p 挂载,实测小文件操作慢
**4.7 倍**(2000 次创建+stat:ext4 1970 ms,`/mnt/e` 9169 ms),Wine 恰恰全是小文件操作。
`/home/docker` 既是 ext4,又能从 Windows 的 `\\wsl$\Debian\home\docker\ir-data` 看到。

### 备份保留规则

两个开关,同时生效:

| 变量 | 默认 | 作用 |
|---|---|---|
| `BACKUP_RETENTION_DAYS` | `7` | 超过 N 天的归档删除 |
| `BACKUP_KEEP_COUNT` | `0`(不限) | 最多保留 N 份,只留最新的 |

只按天数保留时,每小时备份 × 7 天 = **168 个文件**,在面板里翻起来很痛苦。
`BACKUP_KEEP_COUNT` 就是给这种情况用的,例如:

```ini
BACKUP_INTERVAL_SECONDS=3600
BACKUP_RETENTION_DAYS=7
BACKUP_KEEP_COUNT=24      # 每天一份的节奏下保留最近一天
```

只删 `*_<SERVER_ID>.tar.gz`,所以几个实例共用一个备份目录也不会互删;排序按
**mtime 而不是文件名**,手工改过名的归档仍按新旧退场。每次备份后执行,日志会写明删了哪个。

## 后台面板

面板**跑在服务端容器里**(同容器、同卷),不额外起容器。`http://<服务器IP>:8080`,
用户名默认 `admin`,密码是 `.env` 的 `ADMIN_PASSWORD`。**密码为空则面板不监听**(fail-closed)。

| 页签 | 能做什么 |
|---|---|
| 状态 | 服务端是否在跑(靠心跳)、存档占用、容器内存、备份数、实时游戏控制台、重启按钮 |
| 服务器配置 | `server_<id>.json` 的中文表单,200 项全部翻译,按 10 类分组 |
| 下载 | 网页登录 Steam 并下载游戏 |
| 日志 | 实时跟随 `console.log` / `steamcmd-last.log`,底部可直接输入控制台命令 |
| 配置文件 | 原始 JSON 浏览/编辑,保存前校验,原文件自动备份 |
| 备份 | 列表、大小、时间、下载 |

状态页的数字怎么来的:

- **存档占用**:游戏配置目录的实际大小,**60 秒缓存**(否则每 5 秒遍历上千个文件)。备份另计。
- **容器内存**:读 cgroup,和 `docker stats` 一致;没设上限时只显示已用量。

### 重启与控制台

「重启服务端」是**原地重启**:面板写一个 `.state/restart-requested` 标记,再向控制台发
`quittimer 15`;游戏存档退出后,监督循环看到标记就重新起一个会话。

**容器、面板、存档/备份循环全都不受影响**,也不依赖 Docker 的重启策略。标记 5 分钟后过期,
所以游戏真的崩了仍然当作崩溃处理(exit 1,交给重启策略)。

日志页底部可以像终端一样敲命令(等同在 tmux 里输入):`help`、`save`、`listPlayers` 等。
命令以**单个 argv 元素**传给 `tmux send-keys`,不经过 shell,引号和分号不会逃逸成宿主机命令。

⚠️ 用 `ir-entrypoint.sh panel` 起的面板是**只读模式**(`PANEL_READONLY=1`):控制台、重启、
改配置文件、改服务器设置、Steam 登录/下载一律返回 403,界面上对应按钮也禁用。因为这种面板
常和运行中的服务器共用卷和 tmux socket —— 能控制它并不是"看日志"该有的结果。

### 服务器配置页签

`server_01.json` 有 200 个字段,游戏本身没有任何说明。这一页把它们翻译成中文并按用途分组
(基础 13 / 存档与备份 17 / 性能 10 / 重生与经济 22 / NPC 与刷怪 16 / NPC 与空间站 15 /
战斗与设备 47 / 设备与耐久 29 / 宇宙生成 16 / 高级 15)。每项显示中文名、内部键名和一句说明。

`ConfigVersion` 和 `Flags` 只读,服务端也会拒绝改它们。

**运行中的服务端会把内存里的配置写回 `server_01.json`**(每次存档都写,包括重启时的那次存档)。
所以"改完直接点重启"曾经会把改动撤销掉 —— 让重启变优雅的那次存档,正好把文件写回了旧值。

现在不会了:服务端运行时保存的改动会先**排队**到 `.state/config-pending.json`,入口在下次启动
服务器之前重新应用到 `server_01.json`,然后清空队列。所以:

```bash
# 面板里改完保存 → 点「重启服务端」,就这样
```

不需要手动停服。面板的服务器配置页会显示当前排队了几项。

停服状态下改也可以(文件本身就是新值,队列再应用一次是幂等的)。

### 想在游戏服务器列表里出现

要打开 **「在公共列表显示」**(`AnnounceToMasterServer`)。它**默认是关的**,关着的时候
服务端一次注册请求都不发,日志里连 master 字样都搜不到。

打开还不够 —— 路由器上要把 **UDP 8905** 转发到这台机器,否则别人连不进来。
完整实测见 [主服注册与 SSL](../docs/ssl-investigation.md)。

另外 `ServerName` 默认是 `IsR Server`,列表里会撞名,建议改成自己的。

## Wine 兼容性:两个必须满足的条件

都是实测出来的。不满足时服务端会在启动 2 秒内退出,而且**不打印有用错误**,非常难查。

### ① 必须在 tmux 的 pty 里启动,且 stdout 经过管道

`IR.exe` 会调用 `ConsoleHelper.AttachConsole()` 再 `System.Console.set_InputEncoding()`,
没有可附着的控制台就抛 `System.IO.IOException: Invalid access.`。

所以启动命令是 **`wine ./IR.exe ... 2>&1 | cat`** —— 末尾的 `| cat` 是**功能性的**,不是装饰。
A/B 实测:直连 pty 会崩,加管道后正常并输出 `Status changed to Connected`。

### ② 不能禁用 `mscoree`

游戏是 .NET 应用(`AlunaGameEngine.dll` + `Framework64/v4.0.30319`)。
`WINEDLLOVERRIDES=mscoree,mshtml=` 会让 .NET 加载失败,**进程还在但一行输出都没有**。
镜像里该变量默认为空,不要"清理"回去。

### ③ 顺带:`XDG_RUNTIME_DIR`

入口会建好并导出 `$IR_HOME/run/xdg`。缺它时上面的 .NET 异常更容易触发。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SERVER_ID` | `01` | 即 `-serverAddition`,也决定 `server_<id>.json` |
| `GAME_PORT` | `8905` | 宿主端口(UDP) |
| `ADMIN_PASSWORD` | 空 | 面板密码,空则不启动面板 |
| `ADMIN_USER` / `ADMIN_PORT` / `ADMIN_BIND` | `admin` / `8080` / `0.0.0.0` | 面板监听 |
| `STEAM_USER` / `STEAM_PASS` | 空 | 见上文,推荐只填用户名 |
| `IR_NOSSL` | `1` | `1` 传 `-nossl`,注册走明文 HTTP:80。**这不是上榜的前提** —— 列表不显示通常是 `AnnounceToMasterServer` 关闭。装了 dotnet48 后 TLS 也能建连。见 [主服注册与 SSL](../docs/ssl-investigation.md) |
| `SAVE_INTERVAL_SECONDS` | `900` | 定时存档,`0` 关闭 |
| `BACKUP_INTERVAL_SECONDS` | `3600` | 定时备份,`0` 关闭 |
| `BACKUP_RETENTION_DAYS` | `7` | 备份保留天数 |
| `BACKUP_KEEP_COUNT` | `0` | **备份数量上限**,只保留最新 N 份。`0` 不限 |
| `QUIT_GRACE_SECONDS` | `30` | `quittimer` 给玩家的倒计时 |
| `STOP_TIMEOUT` / `SAVE_TIMEOUT` | `180` | 等进程退出 / 等存档回显的上限 |
| `WINETRICKS_PACKAGES` | `corefonts vcrun2012 dotnet48` | 设为**空**可跳过,首次启动快很多 |
| `WINE_SYNC` | `fsync` | **本底座上是空操作**:Debian wine 10.0 未编入 esync/fsync,变量不会被读取 |
| `WINEDEBUG` | `-all` | 不关的话 Wine 会格式化每个 API 调用的调试输出 |
| `UPDATE_ON_START` | `0` | 设 `1` 每次启动先查更新 |
| `IR_DATA` | `/home/docker/ir-data` | 宿主侧数据目录(compose 用) |

构建参数:`BASE_IMAGE`(默认 `debian:trixie-slim`)、`WINE_PACKAGES`、`PUID`/`PGID`。

启动参数与原 systemd unit 逐字一致:

```
-server -serverAddition <SERVER_ID> -inline -linux -nossl -noConsoleAutoComplete
```

## Wine 版本(最大的未知数)

原项目锁 wine ≤ 7.1,暗示 7.2 之后有过让服务端起不来的变动。本镜像用 Debian trixie 自带的
**wine 10.0**(可复现、易维护),**实测 IR.exe 可以正常起服**。

如果哪天起不来,按顺序降级,**都不用改代码**:

```bash
BASE_IMAGE=debian:bookworm-slim docker compose build          # 换一代更老的 Wine
WINE_PACKAGES="wine=10.0~repack-6 wine64=10.0~repack-6 wine32:i386=10.0~repack-6" \
  docker compose build --no-cache                             # 同底座内锁版本
```

判断依据看 `logs/console.log`:版本不兼容通常是引擎初始化前就退出,或报
`unimplemented function` / `wine: Call from ... to unimplemented`。

## 性能

| 手段 | 为什么有效 |
|---|---|
| 绑核、不设 CPU 配额 | `cpuset: "2,3"` 独占物理核,避开超线程兄弟核 |
| `WINEDEBUG=-all` | 否则每个 API 调用都走调试通道格式化 |
| 游戏内配置 | `server_<id>.json` 的模拟/tick/实体项往往比任何 Wine 开关更有效 |
| 足够的 `stop_grace_period` | 否则每次重启被 SIGKILL,下次启动要做恢复 |
| 存档目录放 tmpfs | 消除 IO 抖动,代价是断电丢数据 |

**先测再调**:`docker stats` 看是 CPU 打满还是 IO 等待,再决定动哪一项。
基线采集用 [`profile/bench.sh`](profile/bench.sh)。

**反编译 `IR.exe` 提速不做**:瓶颈在单线程模拟、GC 和 IO,配置层收益是几十个百分点,
指令层重写是个位数而工作量差数量级;且违反 Steam 订阅协议,不可分发、不可维护。
合法有效的是 profiling:见 `profile/`。

## 打包自包含镜像

```bash
./bake.sh /path/to/your/InterstellarRift ./out.tar
```

把游戏文件烘进镜像,部署时不用连 Steam。代价是镜像 4 GB 起、游戏更新要重新打包。

**分发边界**:游戏文件版权归 Split Polygon,只能自己用。**不要发布烘了游戏的镜像。**

## 常用操作

```bash
docker exec -it ir-server ir-entrypoint.sh console    # 进控制台,Ctrl-b d 脱离
docker exec ir-server ir-entrypoint.sh save           # 存档并等到 "Save completed."
docker exec ir-server ir-entrypoint.sh backup         # 先存档再打包
docker exec ir-server ir-entrypoint.sh health         # 0=在跑
docker compose run --rm ir update                     # 更新游戏
docker exec ir-server ir-entrypoint.sh panel          # 只跑面板(只读),排查坏掉的安装
```

`update` 以 steamcmd 的 `Success! App ... fully installed` 作为成功判据 —— steamcmd 即使
depot 失败也返回 0。

## 验证状态

**已实测**(真实游戏本体,不是替身):

| 项 | 结果 |
|---|---|
| Steam 下载 363360 | 成功,游戏 4.7 GB |
| `IR.exe` 在 wine 10.0 下起服 | 正常,`Status changed to Connected` |
| 存档 | `[Server]: Save completed.`,存档目录持续增长 |
| 定时备份 | tar.gz 归档按小时产出 |
| 面板全部页签 | 200 项配置、日志、下载、备份均可用 |
| 原地重启 | 容器 `StartedAt` 与 `RestartCount` 不变,面板全程 200,游戏 3 秒后重新加载完星系 |
| 绑定目录迁移 | 卷 → 宿主目录,9.67 GB 两侧字节数一致,容器重建后 `Wine prefix already present`,未重新下载 |
| `docker stop` | 优雅存档退出,exit 0 |
| CI | lint + UI 渲染(jsdom 挂载断言)+ 镜像构建 + 冒烟测试,全绿 |

**未验证**:winetricks 那三个包是否真的必需、游戏内实际性能、跨 Wine 版本行为。

## 许可

游戏文件在运行时由 Steam 下载进你的数据目录,镜像**不含**任何游戏内容。
本项目代码沿用 GPLv3(见仓库根 [LICENSE.md](../LICENSE.md))。
