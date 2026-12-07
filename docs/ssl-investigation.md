# SSL 调查:先确认这个问题真的存在

## 为什么先做验证

社区(7thCore, 2021)的原话是:

> use the `-nossl` argument. The server list is empty because it uses ssl to access the master server
> and it doesn't work with wine. With `-nossl` ... your server list should be populated

也就是说 **`-nossl` 是让列表能注册的开关**,而不是"为了启动而牺牲列表"。如果这句话成立,
那"修 SSL"的用户可见收益几乎为零(只多一层加密注册),优先级应该很低。

这个结论只有一个来源,值得花 10 分钟证伪。下面的步骤就是干这个的。

## 前置条件

`IR.exe` 不在镜像里 —— 镜像只有 wine / steamcmd / 工具链。游戏只有在**你提供拥有该游戏的
Steam 账号**后才会被下载进卷。所以以下步骤需要你来跑。

```bash
cd docker
cp .env.example .env      # 填 STEAM_USER / STEAM_PASS
docker compose up -d --build
docker logs -f ir-server  # 首次会 wineboot + winetricks + 下载游戏,10-25 分钟
```

## 步骤 1:基线(`-nossl`,现状)

```bash
# 确认起来了
docker exec ir-server ir-entrypoint.sh health

# 记录启动行,确认 -nossl 在其中
docker exec ir-server cat /srv/ir/.state/ir-launch.sh

# 看有没有到主服的出站连接(每 2 秒一次,持续 30 秒)
for i in $(seq 1 15); do docker exec ir-server ss -tunp 2>/dev/null | grep -vE 'State|^$'; sleep 2; done
```

记录三件事:①服务端是否正常工作 ②是否出现到外部地址的连接 ③**游戏内服务器列表里能不能看到自己**
(这条需要一个客户端,找朋友或另一台机器看)。

## 步骤 2:关掉 `-nossl`

```bash
IR_NOSSL=0 docker compose up -d
docker logs -f ir-server
```

同样记录三件事。然后对比:

| 结果 | 结论 | 下一步 |
|---|---|---|
| `0` 下崩溃 / 无列表,`1` 下正常 | 社区结论成立,`-nossl` 是必需变通 | 保持默认;想加密再进步骤 3 |
| `0` 下也正常 | `-nossl` 已无必要 | 把默认改成 `0`,收工 |
| 两者都看不到列表 | **主服可能已下线**,与 Wine 无关 | 任何 SSL 工作都无意义,停止 |

第三种情况对这个已停止维护的项目来说概率不低,先排除它,别在错误的问题上花时间。

## 步骤 3:真要修 SSL,按成本从低到高

### 3.1 先装 CA 证书(最可能的根因,一行环境变量)

Wine 前缀的证书存储经常是空的,TLS 校验因此失败 —— 这是"Wine 下 SSL 不通"最常见的原因:

```bash
WINETRICKS_PACKAGES="corefonts vcrun2012 dotnet48 certs" docker compose up -d --build
IR_NOSSL=0 docker compose up -d      # 再试
```

`winetricks certs` 会把 Mozilla 的 CA 包导进前缀。这一步能通,后面的都不用做。

### 3.2 取握手的真实错误

```bash
WINEDEBUG=+secur32,+schannel docker compose up -d
docker logs ir-server 2>&1 | grep -iE 'secur32|schannel|tls|certificate|handshake' | head -40
```

这一步会告诉你到底卡在哪:证书链验证、协议版本、还是 `unimplemented function`。

### 3.3 换 Wine 构建

```bash
BASE_IMAGE=debian:bookworm-slim docker compose build      # 换一代 Wine
```

新版本 Wine 的 schannel 实现改动频繁,可能直接可用。

### 3.4 原生 DLL 覆盖(成本最高,先别做)

```bash
IR_EXTRA_ARGS=... WINEDLLOVERRIDES="secur32=n;schannel=n;crypt32=n;bcrypt=n"
```

需要把真实 Windows 的这几个 DLL 放进前缀(winetricks 不提供)。除非 3.1–3.3 都失败,否则不值得。

## 反馈给开发的是什么

跑完步骤 1、2 后,把这几样贴回来即可定位:

1. `IR_NOSSL=1` 与 `IR_NOSSL=0` 两次的 `docker logs` 关键片段(启动、报错、退出)
2. 两次的 `ss -tunp` 输出(有没有出站连接、连到哪)
3. 两次游戏内服务器列表的截图或描述
4. 如果做了 3.2,`secur32`/`schannel` 的 trace 片段
