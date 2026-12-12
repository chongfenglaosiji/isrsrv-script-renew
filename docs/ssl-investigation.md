# 主服注册与 SSL:实测结论

> 这份文档原来写的是"怎么调查",现在换成了调查结果。
> 验证时间 2026-12-11,镜像 `v1.0.1`,真实游戏本体,真实 Steam 账号。

## 一句话结论

**服务器不在列表里,最常见的原因和 SSL 无关** —— 是配置里 `AnnounceToMasterServer` 为 `false`。
这个值默认就是关的,面板里对应的字段叫「在公共列表显示」。

## 端点

从 `IR.exe` 里提取的字符串(UTF-16),并用 tcpdump 抓包确认:

| 用途 | 端点 |
|---|---|
| 注册 | `POST https://masterserver.interstellarrift.com/masterserver/server_add.php` |
| 列表 | `GET http://masterserver.interstellarrift.com/masterserver/server_list.php` |

注册请求是 form-encoded,抓到的原始 body:

```
port=8905&description=IsR+Server&numplayers=0&maxplayers=64
&haspassword=0&version=1.1.0.3&versionsuffix=0&serverflags=0
```

成功响应:

```
HTTP/1.1 200 OK
{"code":0,"msg":"OK"}
```

注意:**body 里没有 IP 字段**,主服记录的是请求的来源 IP。所以最终写进列表的是你的公网出口地址。

`server_list.php` 直接返回一个 JSON 数组,可以直接查自己在不在:

```bash
curl -s http://masterserver.interstellarrift.com/masterserver/server_list.php | jq .
```

## 上榜需要三件事

1. **`AnnounceToMasterServer: true`** —— 在 `server_01.json` 里,面板「基础」分组
2. **能访问主服** —— 主服还在,域名走 Cloudflare
3. **主服能回连到你的 UDP 8905** —— 推测,见下

第 1 条是最容易漏的:关着的时候服务端**一次 announce 都不会发**,日志里连 master 字样都搜不到。

## 改配置的顺序不能错

**先停服,再改,再启动。**

运行中的服务端会在下次存档时用内存里的配置覆盖 `server_01.json`,所以"边跑边改"会被写回去 —— 这个坑实际踩过。

```bash
docker compose stop
# 编辑 server_01.json 或面板里改(停服状态下面板仍可用)
docker compose start
```

## `-nossl` 还必要吗

两种都实测过:

| 配置 | 观察到的结果 |
|---|---|
| `IR_NOSSL=1`(默认) | 走明文 HTTP:80,抓包看到完整的 announce POST 和 `200 OK` |
| `IR_NOSSL=0` | 到主服的 **TCP 443 能建立连接**(说明 TLS 至少能握手) |

所以**"Wine 下 SSL 完全不通"这个旧结论已经不准确**。装了 `winetricks dotnet48` 之后,
TLS 能建连。

但要注意:`IR_NOSSL=0` 那次**没有抓到 announce 请求本身**,只见到了连接建立。
两种配置下服务器都没有出现在列表里(原因见下一节),所以无法用"是否上榜"来比较。

**当前默认仍保留 `-nossl`**,理由只有一个:这一条是抓包确认过能完成注册的。

## 未证实的部分

老实说清楚,免得后人当成定论:

- **主服是否真的回连校验 UDP 8905。** 观察到的事实是:announce 返回 `{"code":0,"msg":"OK"}`,
  但列表里始终没有我们的 IP;我们位于 NAT 后面,没有做端口转发。
  最合理的解释是主服会回连验证,但**没有证实** —— 要证实需要在有端口转发的环境里复现。
- **`IR_NOSSL=0` 时 announce 是否在 TLS 上成功。** 只确认了 TCP 连接建立。

## 怎么复现

```bash
# 0. 确认配置
grep AnnounceToMasterServer /home/docker/ir-data/prefix/drive_c/users/ir/AppData/Roaming/InterstellarRift/server_01.json

# 1. 抓包看有没有真的发出去(容器网络命名空间)
docker run --rm --net=container:ir-server nicolaka/netshoot \
  timeout 60 tcpdump -i any -A -nn 'tcp port 80 or tcp port 443'

# 2. 查列表里有没有自己的公网 IP
curl -s http://masterserver.interstellarrift.com/masterserver/server_list.php
```

## 两个容易误判的点

**默认服务器名会撞车。** `IsR Server` 是这个游戏的默认 `ServerName`,列表里同时能看到
`IsR Server` 和 `deadWorlds IsR Server` —— 都是别人的。查自己是否上榜要**按 IP 比对**,
不要按名字。

**端口 9999 的连接是干扰项。** 运行中会看到一条到主服 `:9999` 的 SYN_SENT,始终连不上。
它和注册无关(注册走 80/443 的 HTTP),不用管。

## 历史

原文档记录的是 7thCore 在 2021 年的社区结论:"`-nossl` 是让列表能注册的开关"。
那句话在当时是对的 —— 现在补上了它没说的部分:**注册还要求配置里打开公布**。
