# 容器化部署

把 Interstellar Rift 专用服务器跑在 Wine 里,**不依赖 systemd、不装任何包、主机只要 Docker**。

---

## 为什么不是"把原脚本塞进容器"

`isrsrv-script.bash` 的控制面就是 systemd:启动、停止、状态、备份、存档、同步、更新、两个定时器全部靠 `systemctl --user list-units` 枚举实例(全脚本 20 处管道、52 处 `show -p ActiveState`)。容器内没有 user manager,这些函数会全部退化成空转。

所以只有三条路:把 systemd 打进容器(要 privileged)、重写那份 2000 行脚本、或者**只保留 IR.exe 运行本身**。这里选第三条,因此没有 Discord/邮件通知、没有多实例编排、没有内置定时更新。**保留的是**:装游戏、启动、优雅关服、可选定时存档与备份。

## Steam 账号:EULA 是硬门槛

`363360` 是 **"Interstellar Rift" 本体的 Game 包**(带 EULA),不是可匿名下载的独立服务端。实测:

```
+login anonymous            -> 登录成功
+app_update 363360 validate -> ERROR! Failed to install app '363360' (Missing configuration)
```

必须提供**拥有该游戏的 Steam 账号**。凭据放在 `docker/.env`(已在 `.gitignore` 里),不要写进镜像。首次登录后 steamcmd 会在卷内 `home/.steam` 留下 sentry 文件,之后不用重复过 Steam Guard。

## 数据布局

一个有状态的宿主目录(`$IR_DATA`,默认 `/home/docker/ir-data`)→ `/srv/ir`。
用绑定目录而不是命名卷:重建容器、换镜像、`compose down` 都不影响它,不用重新下载 4.7 GB
的游戏本体,而且可以直接备份、从 Windows 的 `\\wsl$\Debian\home\docker\ir-data` 浏览。

**不要放在 `/mnt/c` 或 `/mnt/e`**:那是 9p 挂载,实测小文件操作比 ext4 慢 4.7 倍
(2000 次创建+stat:1970 ms vs 9169 ms),而 Wine 全是小文件操作。

```
/srv/ir/
├── prefix/                  Wine prefix(drive_c/Games/InterstellarRift/Build/IR.exe)
├── steamcmd/                steamcmd 及其登录状态(从镜像播种,之后自更新)
├── home/.steam/             sentry 文件与缓存
├── logs/console.log         游戏控制台 + wine stderr
├── backups/                 <时间戳>_<SERVER_ID>.tar.gz
├── run/tmux.sock            控制台 socket
└── .state/                  一次性标记 + 上次 steamcmd 输出
```

游戏装在 `drive_c` 内是刻意的:与原脚本验证过的路径一致,避开 Z: 盘符带来的路径问题。

## 快速开始

凭据**不要**发给任何人(包括 AI 助手、聊天工具)。它在你自己机器上写完就结束,容器读本地 `.env`,
不需要经过任何第三方。

```bash
cd docker
cp .env.example .env
```

编辑 `.env`,只填用户名,密码留空:

```ini
STEAM_USER=你的steam账号
STEAM_PASS=
```

然后做一次**交互式登录**(密码和 Steam Guard 验证码都在这个终端里输入,不落盘、不进环境变量):

```bash
docker compose run --rm ir login
# password: <输入密码>
# Steam Guard code: <输入手机/邮箱收到的验证码>
# 看到成功登录后,在 Steam> 提示符输入 quit
```

登录成功后,steamcmd 会在卷内 `home/.steam` 留下 sentry 文件。**之后所有重启和自动更新都不再需要密码或验证码。**

最后启动:

```bash
docker compose up -d --build
docker logs -f ir-server
```

首次启动(10–25 分钟,一次性):`wineboot` 建前缀 → `winetricks` 装 `corefonts vcrun2012 dotnet48`(原脚本在这游戏上验证过的组合)→ `steamcmd` 下载游戏。之后再启动是秒级。

### 为什么不推荐把密码写进 .env

`STEAM_PASS` 一旦设置,它会出现在**容器的环境变量**里,任何能执行 `docker inspect ir-server` 的人都能看到。
所以首选上面的交互式登录。只有在你需要**完全无人值守**(比如服务器重装后自动恢复)时,才把密码写进 `.env`,
并且确认那台机器上的 Docker 权限是可信的。

`.env` 已在 `docker/.gitignore` 里,不会被提交。

### 什么时候还需要 Steam

**只有下载和更新需要。日常启动完全不需要。**

| 场景 | 需要账号? | 需要密码/验证码? |
|---|---|---|
| 首次下载游戏(卷里没有 `IR.exe`) | 是 | 是,用 `login` 输入一次 |
| 日常启动 / 重启 / 崩溃后重启 | **否** | 否 |
| `ir-entrypoint.sh update`(更新游戏) | 是 | 通常否,sentry 文件仍有效时直接过 |
| `docker compose down -v`(删卷)之后 | 是 | 是,等于从零开始 |

也就是说:装好之后你可以把 `.env` 里的 `STEAM_USER` 也删掉,`docker compose up -d` 照样能起 ——
实测确认此时 steamcmd 连播种都不会做,容器里没有任何 Steam 进程。

需要注意的三件事:

1. **别随手 `docker compose down -v`**。`-v` 会删掉卷,游戏文件和 sentry 一起没,得重新下载并重新验证。
   日常停止用 `docker compose down`(不带 `-v`)或 `docker compose stop`。
2. **sentry 会失效**。账号在别处登录、改密码、Steam 侧清理会话,都可能让它作废。失效时表现是更新报
   `Invalid Password`,跑一次 `login` 即可恢复。
3. **没有密码也没有 sentry 时,`update` 会立刻报错**而不是先下载 90 秒再失败 —— 有人已经替你挡在前面了。

## 打包成自包含镜像

如果你已经有一份游戏(自己从 Steam 装好的),可以把**游戏 + 预先配置好的 Wine 前缀**一起烘进镜像。
这样首次启动是秒级,而且运行时完全不需要 Steam 账号。

```bash
cd docker
./bake.sh /path/to/InterstellarRift interstellar-rift-server:latest
docker compose up -d          # 注意:不要加 --build,否则会重建覆盖
```

`/path/to/InterstellarRift` 是包含 `Build/IR.exe` 的那个目录(Steam 安装后的游戏目录本身)。

原理:游戏文件通过 Docker 的**命名构建上下文**(`--build-context`)注入,不经过仓库、不进入 git 历史,
`.dockerignore` 也保证常规构建上下文里没有任何游戏文件。

### 代价与取舍

| | 普通镜像 | 自包含镜像 |
|---|---|---|
| 体积 | 3.51 GB | 3.51 GB + 前缀 1.4 GB + 游戏大小 |
| 首次启动 | 10–25 分钟(wineboot + winetricks + 下载) | 秒级 |
| 运行时需要 Steam | 否(首次之后) | 永远不会 |
| 游戏更新 | `update` | 得重新 `bake.sh` |

前缀那 1.4 GB 换来的主要是**省掉 winetricks 的 10–20 分钟**。如果你确认这个游戏不需要
`dotnet48`,可以用空列表把烘焙时间压掉一大截:

```bash
WINETRICKS_PACKAGES= ./bake.sh /path/to/InterstellarRift
```

### 分发边界(重要)

**烘进镜像和分发这个镜像是两件事。**

- 自己构建、自己运行:没有额外问题,游戏本来就是你买的。
- 把带游戏文件的镜像**公开发布**:那是在再分发 Split Polygon / Iceberg Interactive 的二进制,
  属于另一项权利。"游戏已停更"不会让著作权消失 —— 停更只降低了被追究的现实概率,不改变法律状态,
  而且这类镜像恰恰是最容易被 DMCA 下架的东西。

能够长期存在的开源形态是:**仓库里只放 `bake.sh` 和容器代码,使用者用自己的游戏副本跑同一个脚本。**
这样你开源的是自己的代码,不需要任何人的签字;想用的人只要买了游戏就能一条命令得到同样的自包含镜像。

## Wine 兼容性:两个必须满足的条件

这两个都是实测出来的,不满足时服务端会在启动 2 秒内退出,而且**不打印任何有用错误**
(日志里只有一句无害的 `XDG_RUNTIME_DIR is invalid`),非常难查。

### ① 必须在 tmux 的 pty 里启动,且 stdout 要经过管道

`IR.exe` 启动时会调用 `ConsoleHelper.AttachConsole()` 再
`System.Console.set_InputEncoding()`,没有可附着的控制台就抛:

```
System.IO.IOException: Invalid access.
   at System.Console.set_InputEncoding(Encoding value)
   at Game.Framework.ConsoleHelper.AttachConsole()
   at Game.Program.Main(String[] args)
```

所以启动命令是 **`wine ./IR.exe ... 2>&1 | cat`**,末尾那个 `| cat` 是功能性的不是装饰。
A/B 实测:同一环境下,`exec wine ...`(直连 pty)会崩,`wine ... | cat` 正常运行并输出
`Server: Status changed to Connected`。

### ② 不能禁用 `mscoree`

这个游戏是 .NET 应用(`AlunaGameEngine.dll` + `Framework64/v4.0.30319`)。
`WINEDLLOVERRIDES=mscoree,mshtml=` 会让 .NET 运行时加载失败,进程留下但**一行输出都没有**。
镜像里 `WINEDLLOVERRIDES` 默认为空,不要为了"清理"再把它加回去。

### 顺带:XDG_RUNTIME_DIR

入口会建好并导出 `$IR_HOME/run/xdg`。没有它时上面那个 `.NET` 异常更容易触发。

## 后台面板

面板**跑在服务端容器里**(同一个容器、同一个卷),不额外起容器。`docker compose up -d` 之后打开
**`http://<服务器IP>:8080`**,用 `.env` 里的 `ADMIN_PASSWORD` 登录(用户名默认 `admin`)。

| 页签 | 能做什么 |
|---|---|
| 状态 | 服务端是否在跑(靠心跳)、**存档占用**、**容器内存**、备份数量、**实时游戏控制台**、**重启按钮** |
| **服务器配置** | **`server_<id>.json` 的中文表单:200 项全部翻译,按 10 类分组** |
| **下载** | **在网页里登录 Steam 并下载游戏** —— 密码用完即弃,不写 `.env` |
| 日志 | 实时跟随 `console.log`(游戏控制台 + wine 输出)和 `steamcmd-last.log`,底部**可以直接输入控制台命令** |
| 配置文件 | 原始 JSON 浏览/编辑(复杂结构在里改),保存前校验,原文件自动备份 |
| 备份 | 列出归档、显示大小与时间、点链接下载 |

关于状态页的几个数字:

- **存档占用** 统计的是游戏配置/存档目录的实际大小(60 秒缓存,避免每 5 秒遍历上千个文件),
  备份归档另计。容器所在卷的剩余空间没有显示 —— 那属于宿主的事,不是这个世界的事。
- **容器内存** 读 cgroup,和 `docker stats` 一致;没设上限时只显示已用量。

### 重启与控制台命令

状态页的「重启服务端」会向游戏控制台发 `quittimer 15`,游戏存档退出后由容器的
`restart: unless-stopped` 拉起 —— **所以容器必须保留重启策略,否则服务端不会自己回来**。

日志页底部可以像终端一样敲命令(等同在 tmux 里输入),例如 `help`、`save`、`listPlayers`。
命令以单个参数传给 tmux,**不经过 shell**,所以引号和分号不会逃逸成宿主机命令。

⚠️ 这两个能力只在**服务端所在的那个容器**里有效。用 `ir-entrypoint.sh panel` 起的面板是
**只读模式**(`PANEL_READONLY=1`),会拒绝发送命令和重启(HTTP 403)—— 因为这种面板常常和
一个正在运行的服务器共用卷和 tmux socket,能控制它并不是"看日志"该有的结果。

### 服务器配置页签

`server_01.json` 有 200 个字段,游戏本身没有任何说明。这一页把它们全部翻译成中文并按用途分组:

| 分组 | 项数 |
|---|---|
| 基础 | 13 |
| 存档与备份 | 17 |
| 性能 | 10 |
| 重生与经济 | 22 |
| NPC 与刷怪 | 16 |
| NPC 与空间站 | 15 |
| 战斗与设备 | 47 |
| 设备与耐久 | 29 |
| 宇宙生成 | 16 |
| 高级 | 15 |

每项显示中文名、内部键名、一句说明,并按类型渲染控件(复选框 / 数字框 / 文本框)。
顶部有搜索框。`ConfigVersion` 和 `Flags` 标为只读,服务端也会拒绝改它们 —— 改了服务端会拒绝加载配置。

**注意:运行中的服务端会用内存里的配置覆盖 `server_01.json`。** 所以正确顺序是:

```bash
docker compose stop      # 或者改完立刻 restart
# 在面板里改,保存
docker compose start
```

面板在服务端运行时会明确提示这一点,不会让你误以为改动生效了。

## 后台面板

### 在网页里登录 Steam(推荐)

账号开了手机令牌时,任何非交互登录都会卡在"等待手机批准"然后超时。用**下载**页签:

1. 先在手机上打开 Steam App(提前打开,别等提示了才找)
2. 填账号和密码,点"登录并下载"
3. **立刻**去手机上点"批准" —— 等待窗口只有一分钟左右
4. 面板会实时显示 steamcmd 输出,批准后自动开始下载

密码只用于第一步登录,**不写盘、不进 `.env`、不进容器日志**;面板会把输出里的密码替换成 `***`。
登录成功后 steamcmd 留下 sentry 文件(在卷里),后续下载和更新都不再需要密码。

登录期间 `run` 会停在"等待游戏文件"状态(默认最多 30 分钟,`GAME_WAIT_TIMEOUT` 可调),
下载完成后自动继续启动服务端。

### 它刻意不能做什么

- **不能启停服务端、不能删除备份**。启停用 `docker compose`。
- **没有挂 Docker socket**。面板拿不到宿主机权限。
- **没有密码就不启动**。`ADMIN_PASSWORD` 为空时面板不监听,只在日志里说一句。

### 为什么合并进主容器

只有一个容器、一个卷,部署和排错都简单;面板在首次下载那 10–25 分钟里就能用,正好是它最有用的时候。
代价是**服务端容器停掉时面板也一起没了** —— 如果你更希望"服务端挂了面板还在",把它拆成独立 sidecar
是可以的(之前那版就是),但会多一个容器和一套构建。

### 端口与暴露

```ini
ADMIN_BIND=0.0.0.0     # 局域网可访问
ADMIN_PORT=8080
```

只给本机就改成 `127.0.0.1`。面板只有 HTTP Basic 认证,**没有 HTTPS**;跨不可信网络时请走
SSH 隧道或反向代理。`ADMIN_PASSWORD` 建议 16 位以上随机串。

## 常用操作

```bash
docker exec -it ir-server ir-entrypoint.sh console    # 进控制台,Ctrl-b d 脱离
docker exec ir-server ir-entrypoint.sh save           # 存档并等到 "Save completed."
docker exec ir-server ir-entrypoint.sh backup         # 先存档再打包
docker exec ir-server ir-entrypoint.sh health         # 0=在跑
docker compose stop && docker compose run --rm ir update && docker compose start   # 更新
```

`update` 期间会先把 steamcmd 的 `Success! App ... fully installed` 当作成功判据,因为 steamcmd 即使 depot 失败也返回 0。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SERVER_ID` | `01` | 即 `-serverAddition`,也决定 `server_<id>.json` |
| `GAME_PORT` | `8905` | 宿主端口;游戏默认 UDP 8905 |
| `STEAM_USER` / `STEAM_PASS` | 空 | 见"快速开始"。推荐只填用户名 + `login` 交互登录;填密码会出现在容器环境里 |
| `WINE_SYNC` | `fsync` | `fsync` / `esync` / `none`。**在本底座上是空操作**:Debian wine 10.0 未编入这两个特性,变量不会被读取。保留开关以便换用带补丁的构建 |
| `WINEDEBUG` | `-all` | 关掉 Wine 调试通道 |
| `QUIT_GRACE_SECONDS` | `30` | `quittimer` 给玩家的倒计时 |
| `STOP_TIMEOUT` | `180` | 等进程退出上限,超时强杀 |
| `SAVE_TIMEOUT` | `180` | 等 `save` 回显上限 |
| `SAVE_MARKER` | `Save completed.` | 存档完成判定串,构建改了措辞就改这里 |
| `SAVE_INTERVAL_SECONDS` | `900` | 定时存档,`0` 关闭 |
| `BACKUP_INTERVAL_SECONDS` | `3600` | 定时备份,`0` 关闭 |
| `BACKUP_RETENTION_DAYS` | `7` | 备份保留天数 |
| `UPDATE_ON_START` | `0` | 设 `1` 每次启动先查更新 |
| `WINETRICKS_PACKAGES` | `corefonts vcrun2012 dotnet48` | 设为空可跳过,首次启动快很多 |
| `WINETRICKS_STRICT` | `0` | 设 `1` 则 winetricks 失败即中止 |
| `SKIP_GAME_INSTALL` | `0` | 设 `1` 表示自备游戏文件(配合挂载) |
| `GAME_DIR` | `$WINEPREFIX/drive_c/Games/InterstellarRift` | 安装目录 |
| `GAME_CONFIG_DIR` | 自动探测 | 存档目录,迁移旧部署时可指定 |
| `IR_EXE` / `IR_EXTRA_ARGS` | `IR.exe` / 空 | 改二进制名或追加启动参数 |
| `IR_NOSSL` | `1` | `1` 传 `-nossl`。Wine 下主服 SSL 不通,社区结论是**加上 `-nossl` 服务器列表才会注册**;详见 [SSL 调查](../docs/ssl-investigation.md) |
| `ENABLE_XVFB` | `0` | 服务端不需要 X |

构建参数:`BASE_IMAGE`(默认 `debian:trixie-slim`)、`WINE_PACKAGES`、`WINETRICKS_REF`、`PUID`/`PGID`。

启动参数与原 unit 逐字一致,没有臆造:

```
-server -serverAddition <SERVER_ID> -inline -linux -nossl -noConsoleAutoComplete
```

## Wine 版本(最大的未知数)

原项目锁 **wine ≤ 7.1**(打包依赖 `wine<=7.1`,提交信息写 "dependant on known working version - 7.1"),暗示 7.2 之后有过让服务端起不来的变动。本镜像默认用 Debian trixie 自带的 **wine 10.0**,因为可复现、维护简单。

如果 `IR.exe` 起不来,按顺序降级,**都不用改代码**:

```bash
BASE_IMAGE=debian:bookworm-slim docker compose build                     # 换一代更老的 Wine
WINE_PACKAGES="wine=10.0~repack-6 wine64=10.0~repack-6 wine32:i386=10.0~repack-6" \
  docker compose build --no-cache                                        # 同底座内锁版本
```

真要 7.1 得用 Arch 归档快照(archive.archlinux.org)做底座,要连带锁一整代依赖,体积与维护成本都高,本次未验证。

判断依据是 `logs/console.log`:版本不兼容通常表现为引擎初始化前就退出,或报 `unimplemented function` / `wine: Call from ... to unimplemented`。

## 性能:真正有效的开关

| 手段 | 为什么有效 |
|---|---|
| 绑核、不设 CPU 配额 | `cpuset: "2,3"` 独占物理核,避开超线程兄弟核;服务端主循环抢核比多给核更有效 |
| `WINEDEBUG=-all` | 不关的话 Wine 会对每个 API 调用走调试通道格式化 |
| 存档目录放 tmpfs | 消除存档 IO 抖动(原脚本的 tmpfs 模式同思路);代价是断电丢数据,须把备份间隔调小 |
| 游戏内配置 | `server_<id>.json` 里的模拟/tick/实体项往往比任何 Wine 开关更有效,字段见 [Server Config](https://www.interstellarrift.com/wiki/index.php?title=Server_Config) |
| 足够的 `stop_grace_period` | 否则每次重启都被 SIGKILL,下次启动要做恢复 |

**注意 `WINE_SYNC` 在本底座上是空操作**:Debian 的 `wine 10.0` 没有编入 esync/fsync,
`WINEFSYNC`/`WINEESYNC` 环境变量不会被读取(传非法值也无任何报错)。实测见下文。

顺序建议:**先测再调**。`docker stats` 看是 CPU 打满还是 IO 等待,再决定动哪一项。

### 关于"反编译 IR.exe 提速"

不做,理由不是保守:

1. **方向不对**。服务端瓶颈在单线程模拟、GC 和 IO;配置层收益常是几十个百分点,指令层重写通常个位数而工作量差数量级。
2. **不合法**。IR 是 Aluna 引擎的商业构建,反编译重打包既不能分发,也违反 Steam 订阅协议(禁止逆向与修改);风险是封号/下架。
3. **不可维护**。游戏每次更新都要重做,且无上游支持。

合法且有效的是 **profiling**:`perf record -g` 看 wineserver 与 IR.exe 火焰图、看存档目录 `Logs_<id>/` 里的游戏日志、对比不同 tick 配置的 CPU 占用。`profile/bench.sh` 已经把采集部分做好了。

## 从现有裸机部署迁移

```yaml
volumes:
  - /srv/isrsrv:/srv/ir
```

老部署的 Wine 用户叫 `isrsrv`,新容器叫 `ir`,所以 `drive_c/users/` 下目录名不同。入口会自动探测 `drive_c/users/*/AppData/Roaming/InterstellarRift`,也可用 `GAME_CONFIG_DIR` 指定。迁移前先备份那个目录。

## 性能测量(先测再改)

改之前必须先有基线,否则无法证明"变快了"。`profile/` 下有两个工具:

```bash
# 服务端跑起来后,在宿主上执行
docker/profile/bench.sh -c ir-server -d 300 -s 5      # 采 300 秒 + 5 次存档探测
```

产出 `bench-<时间戳>/`:

| 文件 | 内容 |
|---|---|
| `samples.csv` | 每秒一行:`ts,total_cpu_pct,threads,rss_mb,top`(top 是 `进程名=占比` 的前三名) |
| `saves.csv` | 每次 `save` 的墙钟耗时(ms)与退出码 |
| `meta.txt` | 镜像 digest、wine 版本、`SERVER_ID`、宿主 CPU 数 —— 保证两次运行可比 |
| `summary.txt` | 可直接引用的均值/峰值 |

CPU 取自 `/proc/<pid>/stat` 的 `utime+stime` 差值,是**瞬时值**而不是 `ps` 的终身平均(后者对调优毫无意义)。

### 推荐的对比协议

1. **固定场景**:同一份存档、同样的玩家数/无人机数、同样时长。
2. 基线跑 3 次取中位数(虚拟化环境噪声不小)。
3. 每次**只改一个变量**,重跑,`diff -u 旧/summary.txt 新/summary.txt`。
4. 看四个数:`cpu mean`、`cpu max`(尖峰比均值更影响体感)、`save mean`、`rss mean`。
5. 只有 `cpu max` 下降而 `mean` 不变,通常说明是 GC 或 IO 抖动,不是算法问题。

### 火焰图

需要宿主内核的 perf 采样,容器要共享 PID 命名空间:

```bash
docker run --rm --pid=container:ir-server --cap-add SYS_ADMIN --privileged \
  -v /tmp/perf:/out alpine sh -c 'apk add --no-cache perf && perf record -F 99 -g -p 1 -- sleep 60'
```

在 WSL2 里这段经常因内核配置不可用;那就退回到 `bench.sh` 的进程级归因 —— 先确认 CPU 是集中在 `IR.exe` 还是 `wineserver`,再决定往哪深挖。

## Proton 会比主线 Wine 更快吗:实测

这是最常被问到的问题,所以直接测。方法是同一份 C 源码编成 win64 程序,在三种环境里跑**跨线
程真实阻塞**的 ping-pong(一次 set→wait 一趟,生产者/消费者交替 —— 与游戏服务端的任务队列同构):

| 环境 | 每次往返 | 相对原生 |
|---|---|---|
| 原生 Linux(futex + 条件变量) | 57–59 µs | 1.0× |
| Debian 主线 wine 10.0 | 95–98 µs | ≈1.7× |
| Debian 主线 + `WINEFSYNC=1` / `WINEESYNC=1` | 95–96 µs | 无变化(变量未被读取) |
| WineHQ **staging 12.0**(带 esync/fsync 补丁) | 96–102 µs | 无变化 |
| staging + `WINEFSYNC=1` | 96–99 µs | 无变化 |

结论:

1. **Proton 的招牌性能优势是 GPU 侧(DXVK / VKD3D-Proton)**,对**不渲染的专用服务器完全无关**。
2. **CPU 侧唯一相关的就是 esync/fsync**,而实测在真实阻塞路径上收益落在噪声内。
3. Wine 相对原生确有约 1.7 倍开销,但**fsync 补丁并不能消除它** —— 瓶颈不在同步原语。
4. staging 12.0 的基线还比主线 10.0 略慢一点(101.6 vs 97.6 µs)。

因此:为了性能换 Proton **不值得**。另外本项目把 Wine 锁在 ≤7.1("known working"),跳到
Proton 12.x 属于版本漂移,兼容性风险大于收益。

唯一值得考虑 Proton 的理由是**兼容性补丁**(Valve 对 `secur32`/`schannel` 等有自己的一套),
也就是 SSL 那条线 —— 但先确认主服还活着,见 [ssl-investigation.md](../docs/ssl-investigation.md)。

> 测量环境说明:本机是 WSL2(嵌套虚拟化),原生的 57 µs/次本身就远慢于裸金属(通常个位数),
> 这会**压缩**各方案之间的差异。裸金属上 Wine 的绝对开销可能更低,但"fsync 不是这里的瓶颈"
> 这一结论不受影响 —— 因为原生与 Wine 的差距在启用补丁后并没有缩小。

## 关于"去掉 Wine":实测对比

> 完整决策记录见 [ADR-0001](../docs/adr-0001-stay-on-wine.md)(含备选方案对比与授权边界)。

同一份 C 源码编译两次(`gcc` 出 Linux 原生、`x86_64-w64-mingw32-gcc` 出 Windows 版),在同一容器、同一文件系统里跑,结果:

| 负载 | 原生 | Wine 10.0 | 差异 |
|---|---|---|---|
| 纯计算,3 亿次整数迭代 | 228.30 ms(1314 Mops/s) | 226.27 ms(1326 Mops/s) | **±1%,在噪声内** |
| 打开/写入/关闭 × 20000 | 4110 ms(205 µs/次) | 7913 ms(396 µs/次) | **1.93×** |

复测一次:原生 226.34 ms / Wine 228.28 ms,仍无差异;两侧计算结果的校验值完全一致(说明没有优化差异)。

结论:

- **Wine 不翻译指令**。x86_64 上跑 win64 程序,CPU 直接执行原生机器码 —— 它不是模拟器,只是把 Win32 API 重新实现了一遍。所以计算密集负载没有损失。
- **开销全在 API/系统调用 shim**,文件类调用约 2 倍。
- 游戏服务端的 tick 循环是计算密集的 → **原生化对主循环的收益接近 0**;唯一能拿到的收益在存档/加载,而那个把存档目录放 tmpfs 就够了。

所以"为了提速去掉 Wine"这条不成立。**Wine 剩下的真实问题是功能性的**:到主服务器的 SSL 不通 —— 而 `-nossl` 正是绕过它、让服务器列表能注册的开关,所以默认配置已经是对的。这一点需要实测确认,见 [ssl-investigation.md](../docs/ssl-investigation.md)。

## 反编译与开源的边界

这两件事需要分开看,不然后面会返工:

**授权反编译用于测试/优化** —— 这是你现在说的、也是我们在做的:测量、定位热点、评估改动。但要注意引擎:**Interstellar Rift 用的是 Split Polygon 自研的 Aluna 引擎(C++)**,不是 Unity,所以没有托管程序集/IL 可读 —— 反编译得到的是 C++ 机器码反推出来的伪 C,不是能直接重新编译的工程。

**"放出开源版本"是另一项权利** —— 反编译许可 ≠ 以开源协议分发衍生作品的许可。要把 Split Polygon 的代码以开源形式发布,需要他们**明确以某个 OSI 许可证授权**;仅"允许你反编译优化"不覆盖再分发,而且衍生物的著作权仍归原权利人,你无权单方面改成 MIT/GPL。

因此建议按这个顺序推进:

1. **优先上游化**。把优化以补丁/PR 形式交给 Split Polygon。好处是:不用每次游戏更新重做、不会分裂玩家社区、也不涉及许可问题。
2. **只开源你自己的部分**。若做独立分发,仓库里放 patch、构建脚本、配置与工具,让使用者**自己从 Steam 获取原版游戏**,仓库不托管修改后的 `IR.exe`。这样"开源"覆盖的是你的代码,合法且干净。
3. **若确定要分发修改后的二进制**,先拿到一句书面明确的话:允许以 `<许可证>` 分发该游戏的衍生二进制。这句话拿到之前,分发就是侵权风险。

第三条拿到书面许可后,我可以帮你把 patch 组织成可维护的 patchset(按版本打补丁、自动校验基线哈希、回归对比),而不是维护一堆改过的二进制副本。

## 验证状态

**已在本机实测通过**(用替身 `wine` 驱动,验证的是包装层而非游戏):

| 项 | 结果 |
|---|---|
| 镜像构建、`wine --version`、`steamcmd` 就绪 | `wine-10.0 (Debian 10.0~repack-6)`,镜像 3.51 GB |
| `provision` | 生成 `system.reg`(3.1 MB)/`user.reg`;卷内文件属主降为 uid 1000 |
| `health` | 会话在 → 0;不在 → 1 |
| `save` | 控制台回显 + 命中标记 → exit 0;无会话 → exit 1 |
| `backup` | 产出 tar.gz,内含 `server_01.json` + `Config.json` |
| `pipe-pane` | `console.log` 与 `docker logs` 都能看到控制台 |
| `docker stop` | **2 秒**退出,exit 0 并触发 `quittimer` |
| 杀掉游戏进程 | exit 1,让重启策略生效 |
| `compose config` / 镜像卫生 | 通过;镜像内无 `.git`、无 `built-packages` |
| 匿名装 363360 | 登录成功但 `Missing configuration`,已确认**必须账号** |
| 测量工具 | 准确测到替身的 106% CPU / 8 线程 / 21.7 MB,`save` 探测 285 ms,`meta.txt` 记录 wine 版本与镜像 digest |
| 启动输出完整性 | 改为"先挂 `pipe-pane` 再放行命令",启动头几行(最关键的报错窗口)不再丢失 |

**未能验证**(需要真实游戏本体):`IR.exe` 在 wine 10.0 下能否起得来、`winetricks` 那三个包是否必需、以及游戏内实际性能。首次 `up` 时若失败,`logs/console.log` 与 `.state/steamcmd-last.log` 会留下现场。

## 许可

游戏文件在运行时由 Steam 下载进你的卷,镜像**不含**任何游戏内容。本项目代码沿用 GPLv3(见仓库根 `LICENSE.md`)。
