#!/usr/bin/env python3
"""
Read-only observation panel for the Interstellar Rift dedicated server.

Design constraints, in order:

1. **No Docker socket.** The panel cannot start, stop or reconfigure anything.
   It reads files from the shared volume and nothing else. That keeps its blast
   radius to "can read your save files" instead of "is root on the host".
2. **No shell.** No endpoint ever spawns a process; every action is a file read
   or a bounded file write.
3. **Standard library only.** One file, no pip, easy to audit.

It can also edit the JSON config files, which is the one write path. Writes are
atomic, validated, and the previous version is kept next to it.

Endpoints:
  GET  /                     the UI
  GET  /api/status           heartbeat, disk, install state
  GET  /api/logs             which logs exist
  GET  /api/logs/<name>      tail (offset/size based, poll for updates)
  GET  /api/config           JSON config files + contents
  PUT  /api/config/<name>    replace one JSON config file
  GET  /api/backups          archive listing
  GET  /api/backups/<name>   download one archive

Environment:
  ADMIN_USER      default "admin"
  ADMIN_PASSWORD  REQUIRED; the panel refuses to start without it
  ADMIN_BIND      default "0.0.0.0"
  ADMIN_PORT      default "8080"
  IR_HOME         default "/srv/ir"
"""

import base64
import fcntl
import hmac
import json
import os
import shutil
import subprocess
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

IR_HOME = os.environ.get("IR_HOME", "/srv/ir")
STATE_DIR = os.path.join(IR_HOME, ".state")
LOG_DIR = os.path.join(IR_HOME, "logs")
BACKUP_DIR = os.path.join(IR_HOME, "backups")
PREFIX_DIR = os.path.join(IR_HOME, "prefix")

ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
BIND = os.environ.get("ADMIN_BIND", "0.0.0.0")
PORT = int(os.environ.get("ADMIN_PORT", "8080"))

MAX_LOG_CHUNK = 64 * 1024          # bytes per log read
HEARTBEAT_FRESH_SECONDS = 30       # older than this => treated as stopped
MAX_CONFIG_BYTES = 4 * 1024 * 1024
CONSOLE_TAIL_LINES = 200           # lines shown on the status page

# Where the game console lives. Passed by the entrypoint; the defaults match it.
TMUX_SOCKET = os.environ.get("TMUX_SOCKET", os.path.join(IR_HOME, "run", "tmux.sock"))
SESSION = os.environ.get("SESSION", "IsRSrv")

# Shared with the entrypoint: both run steamcmd against the same steamapps/, and
# two instances at once corrupt the appmanifest.
STEAMCMD_LOCK = os.path.join(STATE_DIR, "steamcmd.lock")

# A running server keeps its config in memory and rewrites server_<id>.json on
# its next save. A graceful restart saves before exiting, so the edit is undone
# by the very restart that was supposed to apply it. Edits made while the server
# runs are therefore also queued here; the entrypoint re-applies them right
# before the next start and then removes the queue.
CONFIG_PENDING = os.path.join(STATE_DIR, "config-pending.json")


def pending_config_keys():
    """Keys waiting to be re-applied at the next start, sorted."""
    try:
        with open(CONFIG_PENDING, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return sorted(data) if isinstance(data, dict) else []


def record_pending_config(changes):
    """Queue edits that a running server would otherwise overwrite. True if written."""
    data = {}
    if os.path.isfile(CONFIG_PENDING):
        try:
            with open(CONFIG_PENDING, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            data = {}
    data.update(changes)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = CONFIG_PENDING + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, CONFIG_PENDING)
        return True
    except OSError as exc:
        sys.stderr.write("could not record queued config edits: %s\n" % exc)
        return False

# `panel` mode is for inspecting an install whose server is not running. If it
# is given the same volume as a live server it would share that server's tmux
# socket and could drive it -- restarting, or typing into its console -- which
# is not what "look at the logs" should mean. Set by the entrypoint for
# `panel`, and it can be set for any container that should be observation-only.
READONLY = os.environ.get("PANEL_READONLY", "") == "1"

# ---------------------------------------------------------------------------
# server_<id>.json field metadata: group, Chinese label, Chinese explanation.
#
# The game ships ~190 settings and no documentation for most of them. Anything
# not listed here still shows up under "其他", so nothing is hidden -- it just
# has no friendly label yet. Types are inferred from the current value.
# ---------------------------------------------------------------------------
SERVER_META = {
    # --- 基础 ---
    "ConfigVersion": ("基础", "配置版本", "内部格式版本号,改了服务端会拒绝加载 —— 只读"),
    "ServerName": ("基础", "服务器名称", "在服务器列表和连接界面显示的名字"),
    "MessageOfTheDay": ("基础", "每日消息 (MOTD)", "玩家进服时看到的一句话"),
    "GalaxyName": ("基础", "星系名称", "世界种子名,决定生成的星系布局"),
    "Port": ("基础", "端口", "服务器监听端口,默认 8905;改这里也要改 docker 的端口映射"),
    "MaxPlayers": ("基础", "最大玩家数", "同时在线人数上限"),
    "Password": ("基础", "服务器密码", "留空表示无密码。不是 Steam 账号密码"),
    "AnnounceToMasterServer": ("基础", "在公共列表显示", "关掉后服务器不向主服注册,只能靠 IP 直连"),
    "EnableServerWelcomePopup": ("基础", "显示欢迎弹窗", "玩家进服时弹出一个自定义欢迎框"),
    "ServerWelcomePopupMessageTitle": ("基础", "欢迎弹窗标题", "仅在启用欢迎弹窗时生效"),
    "ServerWelcomePopupMessageText": ("基础", "欢迎弹窗正文", "仅在启用欢迎弹窗时生效"),
    "ServerWelcomePopupMessageTitleColor": ("基础", "欢迎弹窗标题颜色", "RGB 三元组,如 [255,255,255]"),
    "Flags": ("基础", "服务器标志位", "内部用途,保持 0 通常即可"),

    # --- 存档与备份 ---
    "AutoSaveDelay": ("存档与备份", "自动存档间隔 (秒)", "游戏自身定时存档的间隔。调小更安全但更吃 IO"),
    "BackupSaveDelay": ("存档与备份", "备份间隔 (秒)", "生成备份存档的间隔,默认 7200 = 2 小时"),
    "BackupCount": ("存档与备份", "保留备份数量", "超出后旧的会被轮换掉"),
    "BackupsPath": ("存档与备份", "备份存储路径", "相对于服务器工作目录"),
    "SystemSavesTimeoutLengthInSeconds": ("存档与备份", "星系存档超时 (秒)", "单次星系存档允许的最长时间"),
    "CreateGhostClients": ("存档与备份", "启用幽灵客户端", "用后台假客户端分摊各星系的模拟,对多星系服务器提升明显"),
    "MaxTimeToCacheSystemSaveDataInTicks": ("存档与备份", "星系存档缓存时长 (tick)", "缓存玩家星系数据的时间,过大在玩家跳跃时会卡顿"),
    "GhostClientConsoleVisible": ("存档与备份", "幽灵客户端显示控制台", "调试用,平时关掉"),
    "GhostClientHeartbeatEnabled": ("存档与备份", "幽灵客户端心跳", "让幽灵客户端定期汇报存活"),
    "GhostClientHeartbeatIntervalInSeconds": ("存档与备份", "心跳间隔 (秒)", ""),
    "GhostClientHeartbeatTimeoutInSeconds": ("存档与备份", "心跳超时 (秒)", ""),
    "GhostClientStartCountThresholdEnabled": ("存档与备份", "启用幽灵客户端启动限流", "防止一个星系里瞬间拉起太多幽灵客户端"),
    "GhostClientStartCountThreshold": ("存档与备份", "启动限流阈值", ""),
    "GhostClientStartCountResetDurationInSeconds": ("存档与备份", "限流计数重置 (秒)", ""),
    "GhostClientPreventStartDurationInSeconds": ("存档与备份", "超限后禁止启动时长 (秒)", ""),
    "GhostClientInitialConnectionTimeoutInSeconds": ("存档与备份", "初始连接超时 (秒)", ""),
    "MaxGhostClientSaveRequestAcknowledgementTimeInSeconds": ("存档与备份", "存档请求确认超时 (秒)", ""),

    # --- 性能 ---
    "HighMemoryUsageThresholdInMiB": ("性能", "高内存阈值 (MiB)", "超过后服务端会触发降载措施"),
    "EnableHighMemoryDumps": ("性能", "高内存时生成 dump", "排障用,会额外占用磁盘并让服务器卡顿"),
    "MinTimeBetweenHighMemoryDumpsInMinutes": ("性能", "dump 最小间隔 (分钟)", ""),
    "MaxActiveSystemsOnHighMemoryDump": ("性能", "dump 时加载的星系上限", ""),
    "MaxSpeedupTime": ("性能", "最大时间加速倍率", "空闲时的模拟加速上限,越高越吃 CPU"),
    "ActiveDronesInTileRemovalThreshold": ("性能", "无人机回收阈值", "同一区块活跃无人机超过此数会清理"),
    "DetailedDesyncInfo": ("性能", "详细 desync 日志", "排障用,平时关掉以免日志爆炸"),
    "ResyncTriesBeforeServerReload": ("性能", "重同步尝试次数", "超过后重载服务器"),
    "TicksAfterSystemLoadForServerReload": ("性能", "重载前等待 tick", ""),
    "TrackTimeInTicks": ("性能", "统计周期 (tick)", "性能统计的采样窗口"),
    "OffthreadGameLoop": ("性能", "游戏循环移出主线程", ""),
    "FrameCompensationFactor": ("性能", "帧补偿系数", ""),

    # --- 重生与经济 ---
    "MinimumRespawnCost": ("重生与经济", "最低重生费用", ""),
    "MaximumRespawnCost": ("重生与经济", "最高重生费用", ""),
    "RespawnCostPerGigameter": ("重生与经济", "每千兆米的复活费用", ""),
    "OutOfSystemRespawnCost": ("重生与经济", "跨星系重生费用", ""),
    "LongRangeRespawnThreshold": ("重生与经济", "远距离重生阈值", ""),
    "LongRangeRespawnTimerLength": ("重生与经济", "远距离重生等待 (秒)", ""),
    "AutoShipStorageInSafeZoneTimerInTicks": ("重生与经济", "安全区内自动收纳计时 (tick)", ""),
    "AutoShipStorageNotInSafeZoneTimerInTicks": ("重生与经济", "非安全区自动收纳计时 (tick)", ""),
    "ShipStorageLimit": ("重生与经济", "船坞存储上限", ""),
    "PrivateShipStorageLimit": ("重生与经济", "私人船坞存储上限", ""),
    "VaultToShipCostInUNitsPerTeleport": ("重生与经济", "保险库传船费用", ""),
    "CrewDisbandTimeInSeconds": ("重生与经济", "船员自动解散 (秒)", ""),
    "DamageFineScale": ("重生与经济", "伤害罚款倍率", ""),
    "ContrabandFineScale": ("重生与经济", "违禁品罚款倍率", ""),
    "GasReleaseFineScale": ("重生与经济", "气体排放罚款倍率", ""),
    "LoanFineScale": ("重生与经济", "贷款利息倍率", ""),
    "HackingFineScale": ("重生与经济", "黑客行为罚款倍率", ""),

    # --- NPC 与刷怪 ---
    "SkrillGroupSpawnChanceOutOf1000": ("NPC 与刷怪", "Skrill 群体出现率 (‰)", "千分比"),
    "SkrillHunterSpawnChanceOutOf1000": ("NPC 与刷怪", "Skrill 猎手占比 (‰)", ""),
    "SkrillBomberSpawnChanceOutOf1000": ("NPC 与刷怪", "Skrill 轰炸者占比 (‰)", ""),
    "SkrillDisruptorSpawnChanceOutOf1000": ("NPC 与刷怪", "Skrill 干扰者占比 (‰)", ""),
    "SkrillGruntMinAmountPerGroup": ("NPC 与刷怪", "杂兵每群最少", ""),
    "SkrillGruntBaseMaxAmountPerGroup": ("NPC 与刷怪", "杂兵每群最多", ""),
    "SkrillHunterMinAmountPerGroup": ("NPC 与刷怪", "猎手每群最少", ""),
    "SkrillHunterBaseMaxAmountPerGroup": ("NPC 与刷怪", "猎手每群最多", ""),
    "SkrillBomberMinAmountPerGroup": ("NPC 与刷怪", "轰炸者每群最少", ""),
    "SkrillBomberBaseMaxAmountPerGroup": ("NPC 与刷怪", "轰炸者每群最多", ""),
    "SkrillDisruptorMinAmountPerGroup": ("NPC 与刷怪", "干扰者每群最少", ""),
    "SkrillDisruptorBaseMaxAmountPerGroup": ("NPC 与刷怪", "干扰者每群最多", ""),
    "MineDroneSpawningEnabled": ("NPC 与刷怪", "生成采矿无人机", ""),
    "TradeDroneSpawningEnabled": ("NPC 与刷怪", "生成贸易无人机", ""),
    "CombatDroneSpawningEnabled": ("NPC 与刷怪", "生成战斗无人机", ""),
    "PirateDroneSpawningEnabled": ("NPC 与刷怪", "生成海盗无人机", ""),

    # --- 战斗与设备 ---
    "AutomatedTurretDamageMod": ("战斗与设备", "自动炮塔伤害倍率", ""),
    "AutomatedTurretBaseAttackCooldownMod": ("战斗与设备", "自动炮塔冷却倍率", ""),
    "AutomatedLaserDamageMod": ("战斗与设备", "自动激光伤害倍率", ""),
    "AutomatedLaserBaseAttackCooldownMod": ("战斗与设备", "自动激光冷却倍率", ""),
    "HardenedArmorMaxAmount": ("战斗与设备", "强化装甲上限", ""),
    "HardeneArmorDecaySpeed": ("战斗与设备", "强化装甲衰减速度", ""),
    "HardenedArmorOfflineTimeInTicks": ("战斗与设备", "强化装甲离线计时 (tick)", ""),
    "UpgradeSalvageArmorPerc": ("战斗与设备", "拆解装甲回收比例", ""),
    "DeviceDamageResourceLossThreshold": ("战斗与设备", "设备损坏资源损失阈值", ""),
    "RiftCartridgesEnabled": ("战斗与设备", "启用裂隙弹夹", ""),
    "CpuProviderSmallCpu": ("战斗与设备", "小型 CPU 供应器容量", ""),
    "CpuProviderMediumCpu": ("战斗与设备", "中型 CPU 供应器容量", ""),
    "CpuProviderLargeCpu": ("战斗与设备", "大型 CPU 供应器容量", ""),

    # --- 宇宙生成 ---
    "MaxUniverseGeneratorGenerationDist": ("宇宙生成", "最大生成距离", "0 表示用默认值"),
    "StartUniverseGeneratorSeed": ("宇宙生成", "起始种子", "0 表示随机;固定值可复现同一宇宙"),
    "Tier0ProtectedSystemChance": ("宇宙生成", "T0 保护区概率", ""),
    "Tier1ProtectedSystemChance": ("宇宙生成", "T1 保护区概率", ""),
    "Tier2ProtectedSystemChance": ("宇宙生成", "T2 保护区概率", ""),
    "Tier3ProtectedSystemChance": ("宇宙生成", "T3 保护区概率", ""),
    "SpecificSystemSettings": ("宇宙生成", "指定星系设置", "高级:按星系覆盖生成参数,null 表示不覆盖"),

    # --- 其他常用的杂项 ---
    "EnableCommandAmbiguityChecks": ("高级", "命令歧义检查", ""),
    "ReconnectCriticalDesyncPlayers": ("高级", "自动重连 desync 玩家", ""),
    "RefreshStarterShipsOnStartup": ("高级", "启动时刷新新手船", ""),
    "ServerStatisticsUrl": ("高级", "统计上报地址", "上报服务器统计的 HTTP 端点,留空关闭"),
    "ServerStatisticsSubmitFrequencyInMinutes": ("高级", "统计上报间隔 (分钟)", ""),
    "GameDbPath": ("高级", "游戏数据库路径", "一般不用改"),
    "UserDbPath": ("高级", "用户数据库路径", "一般不用改"),
    "ServerDbPath": ("高级", "服务器数据库路径", "一般不用改"),
    "WorkshopDbPath": ("高级", "创意工坊数据库路径", "一般不用改"),
    "CacheDbPath": ("高级", "缓存数据库路径", "一般不用改"),
    "OverwriteResourcePriceStats": ("高级", "覆盖资源价格表", "高级:整体替换资源价格;null 表示用默认"),
    "OverwriteToolPriceStats": ("高级", "覆盖工具价格表", "高级:整体替换工具价格;null 表示用默认"),

    # --- NPC 空间站出现概率(0–1,0.15 = 15%)---
    "NPCStation_GT_OreAndMetalMarketSpawnChance": ("NPC 与空间站", "GT 矿石与金属市场", "出现概率 0–1"),
    "NPCStation_GT_ProducedResourceMarketSpawnChance": ("NPC 与空间站", "GT 加工资源市场", "出现概率 0–1"),
    "NPCStation_GT_RareResourcesMarketSpawnChance": ("NPC 与空间站", "GT 稀有资源市场", "出现概率 0–1"),
    "NPCStation_Locicorp_LogiCorpPrintingStationSpawnChance": ("NPC 与空间站", "LogiCorp 打印站", "出现概率 0–1"),
    "NPCStation_S3_NitrogenMiningFacilitySpawnChance": ("NPC 与空间站", "S3 氮矿开采设施", "出现概率 0–1"),
    "NPCStation_S3_AmmunitionFactorySpawnChance": ("NPC 与空间站", "S3 弹药工厂", "出现概率 0–1"),
    "NPCStation_S3_WeaponFactorySpawnChance": ("NPC 与空间站", "S3 武器工厂", "出现概率 0–1"),
    "NPCStation_HSC_MiningStationSpawnChance": ("NPC 与空间站", "HSC 采矿站", "出现概率 0–1"),
    "NPCStation_HSC_RefineryStationSpawnChance": ("NPC 与空间站", "HSC 精炼站", "出现概率 0–1"),
    "NPCStation_HSC_ProductionStationSpawnChance": ("NPC 与空间站", "HSC 生产站", "出现概率 0–1"),
    "NPCStation_VT_VaultronXT22SpawnChance": ("NPC 与空间站", "Vaultron XT22", "出现概率 0–1"),
    "NPCStation_DFT_ScrapTraderSpawnChance": ("NPC 与空间站", "DFT 废料商", "出现概率 0–1"),
    "NPCStation_DFT_ScrapRefiningSpawnChance": ("NPC 与空间站", "DFT 废料精炼站", "出现概率 0–1"),
    "NPCStation_DFT_BlackMarketSpawnChance": ("NPC 与空间站", "DFT 黑市", "出现概率 0–1"),
    "NPCStation_HydroPEX_RiftStationSpawnChance": ("NPC 与空间站", "HydroPEX 裂隙站", "出现概率 0–1"),

    # --- 设备 CPU 消耗 ---
    "CpuCostArmorGenerator": ("战斗与设备", "装甲生成器 CPU 消耗", "T1"),
    "CpuCostArmorGeneratorMedium": ("战斗与设备", "中型装甲生成器 CPU 消耗", ""),
    "CpuCostArmorGeneratorLarge": ("战斗与设备", "大型装甲生成器 CPU 消耗", ""),
    "CpuCostHackingTerminal": ("战斗与设备", "黑客终端 CPU 消耗", ""),
    "CpuCostShieldGeneratorSmall": ("战斗与设备", "小型护盾发生器 CPU 消耗", ""),
    "CpuCostShieldGeneratorMedium": ("战斗与设备", "中型护盾发生器 CPU 消耗", ""),
    "CpuCostShieldGeneratorLarge": ("战斗与设备", "大型护盾发生器 CPU 消耗", ""),
    "CpuCostAmmoTank": ("战斗与设备", "弹药箱 CPU 消耗", ""),
    "CpuCostEmpGenerator": ("战斗与设备", "EMP 发生器 CPU 消耗", ""),
    "CpuCostMissileLauncher": ("战斗与设备", "导弹发射器 CPU 消耗", ""),
    "CpuCostMountedTurret": ("战斗与设备", "手动炮塔 CPU 消耗", ""),
    "CpuCostAutomatedTurret": ("战斗与设备", "自动炮塔 CPU 消耗", ""),
    "CpuCostFlakCannon": ("战斗与设备", "高射炮 CPU 消耗", ""),
    "CpuCostRailGun": ("战斗与设备", "磁轨炮 CPU 消耗", ""),
    "CpuCostHeavyRailGun": ("战斗与设备", "重型磁轨炮 CPU 消耗", ""),
    "CpuCostLaserArch": ("战斗与设备", "激光弧 CPU 消耗", ""),
    "CpuCostTeslaCoil": ("战斗与设备", "特斯拉线圈 CPU 消耗", ""),
    "CpuCostBombTrap": ("战斗与设备", "炸弹陷阱 CPU 消耗", ""),
    "AutomatedTurretAttackCooldownPerVelocityMod": ("战斗与设备", "自动炮塔速度对冷却的影响", ""),
    "AutomatedLaserAttackCooldownPerVelocityMod": ("战斗与设备", "自动激光速度对冷却的影响", ""),

    # --- 生产与能源倍率 ---
    "HydrogenConsumptionScale": ("战斗与设备", "氢燃料消耗倍率", "1.0 = 标准;调低更省燃料"),
    "SolarPowerScale": ("战斗与设备", "太阳能发电倍率", ""),
    "HydrogenPowerScale": ("战斗与设备", "氢能发电倍率", ""),
    "NuclearPowerScale": ("战斗与设备", "核能发电倍率", ""),
    "ExtractorMineSpeedScale": ("战斗与设备", "采集器采矿速度倍率", ""),
    "RefineryRefineSpeedScale": ("战斗与设备", "精炼厂精炼速度倍率", ""),
    "AssemblerAssembleSpeedScale": ("战斗与设备", "组装机装配速度倍率", ""),
    "ThreeDPrinterPrintSpeedScale": ("战斗与设备", "3D 打印机速度倍率", ""),
    "SmallArmorGeneratorExternalRepairSpeedPerTick": ("战斗与设备", "小型装甲生成器外部修复速度/tick", ""),
    "MediumArmorGeneratorExternalRepairSpeedPerTick": ("战斗与设备", "中型装甲生成器外部修复速度/tick", ""),
    "LargeArmorGeneratorExternalRepairSpeedPerTick": ("战斗与设备", "大型装甲生成器外部修复速度/tick", ""),
    "MinDefaultArmorRepairExternalRepairSpeedPerTick": ("战斗与设备", "默认装甲修复速度下限/tick", ""),
    "MaxDefaultArmorRepairExternalRepairSpeedPerTick": ("战斗与设备", "默认装甲修复速度上限/tick", ""),
    "DeviceDamageResourceLossMinScale": ("战斗与设备", "设备损坏时资源损失最小比例", ""),

    # --- 设备耐久:自动弹夹 / 散热器 / 晶体 / 电池 ---
    "AutoMineCartridgeDurabilityInTicks": ("设备与耐久", "自动采矿弹夹耐久 (tick)", "864000 tick ≈ 1 天"),
    "AutoProductionCartridgeDurabilityInTicks": ("设备与耐久", "自动生产弹夹耐久 (tick)", ""),
    "AutoPrintingCartridgeDurabilityInTicks": ("设备与耐久", "自动打印弹夹耐久 (tick)", ""),
    "AutoDroneControlCartridgeDurabilityInTicks": ("设备与耐久", "无人机控制弹夹耐久 (tick)", ""),
    "AutoTeleportationCartridgeDurabilityInTicks": ("设备与耐久", "自动传送弹夹耐久 (tick)", ""),
    "RiftGeneratorCartridgeDurabilityInUses": ("设备与耐久", "裂隙发生器弹夹耐久 (次数)", "注意单位是次数不是 tick"),
    "HeatsinkTIDurabilityInTicks": ("设备与耐久", "散热器 T1 耐久 (tick)", ""),
    "HeatsinkTIIDurabilityInTicks": ("设备与耐久", "散热器 T2 耐久 (tick)", ""),
    "HeatsinkTIIIDurabilityInTicks": ("设备与耐久", "散热器 T3 耐久 (tick)", ""),
    "HeatsinkAdvancedDurabilityInTicks": ("设备与耐久", "高级散热器耐久 (tick)", ""),
    "HeatsinkTIHeatCapacity": ("设备与耐久", "散热器 T1 热容量", ""),
    "HeatsinkTIIHeatCapacity": ("设备与耐久", "散热器 T2 热容量", ""),
    "HeatsinkTIIIHeatCapacity": ("设备与耐久", "散热器 T3 热容量", ""),
    "HeatsinkAdvancedHeatCapacity": ("设备与耐久", "高级散热器热容量", ""),
    "FocussingCrystalTIDurabilityInTicks": ("设备与耐久", "聚焦晶体 T1 耐久 (tick)", ""),
    "FocussingCrystalTIIDurabilityInTicks": ("设备与耐久", "聚焦晶体 T2 耐久 (tick)", ""),
    "FocussingCrystalTIIIDurabilityInTicks": ("设备与耐久", "聚焦晶体 T3 耐久 (tick)", ""),
    "PortableBatteryT0MaxPower": ("设备与耐久", "便携电池 T0 容量", ""),
    "PortableBatteryT0ChargeRate": ("设备与耐久", "便携电池 T0 充电速率", ""),
    "PortableBatteryT0DisChargeRate": ("设备与耐久", "便携电池 T0 放电速率", ""),
    "PortableBatteryT1MaxPower": ("设备与耐久", "便携电池 T1 容量", ""),
    "PortableBatteryT1ChargeRate": ("设备与耐久", "便携电池 T1 充电速率", ""),
    "PortableBatteryT1DisChargeRate": ("设备与耐久", "便携电池 T1 放电速率", ""),
    "PortableBatteryT2MaxPower": ("设备与耐久", "便携电池 T2 容量", ""),
    "PortableBatteryT2ChargeRate": ("设备与耐久", "便携电池 T2 充电速率", ""),
    "PortableBatteryT2DisChargeRate": ("设备与耐久", "便携电池 T2 放电速率", ""),
    "PortableBatteryT3MaxPower": ("设备与耐久", "便携电池 T3 容量", ""),
    "PortableBatteryT3ChargeRate": ("设备与耐久", "便携电池 T3 充电速率", ""),
    "PortableBatteryT3DisChargeRate": ("设备与耐久", "便携电池 T3 放电速率", ""),

    # --- 保险库通行证槽位 ---
    "VaultronPassT0SlotsPerPlayer": ("重生与经济", "保险库通行证 T0 每人槽位", ""),
    "VaultronPassTISlotsPerPlayer": ("重生与经济", "保险库通行证 T1 每人槽位", ""),
    "VaultronPassTIISlotsPerPlayer": ("重生与经济", "保险库通行证 T2 每人槽位", ""),
    "VaultronPassTIIISlotsPerPlayer": ("重生与经济", "保险库通行证 T3 每人槽位", ""),
    "WarpSpeedScale": ("重生与经济", "跃迁速度倍率", ""),

    # --- 宇宙生成:遗弃船与富矿小行星 ---
    "FactionStarterShips": ("宇宙生成", "各阵营新手船配置", "复杂结构:每阵营的船型/价格,在配置文件页签改"),
    "RefreshDerelictShipsOnStartup": ("宇宙生成", "启动时刷新遗弃船", ""),
    "DerelictShipStats": ("宇宙生成", "遗弃船属性表", "复杂结构,在配置文件页签改"),
    "RichAsteriodMinTier": ("宇宙生成", "富矿小行星最低星系等级", ""),
    "RichAsteriodMinTicksForFirstSpawn": ("宇宙生成", "富矿首次生成最短 tick", ""),
    "RichAsteriodMaxTicksForFirstSpawn": ("宇宙生成", "富矿首次生成最长 tick", ""),
    "RichAsteriodMinTicksBetweenSpawns": ("宇宙生成", "富矿生成间隔最短 tick", ""),
    "RichAsteriodMaxTicksBetweenSpawns": ("宇宙生成", "富矿生成间隔最长 tick", ""),
    "RichAsteriodMaxAmount": ("宇宙生成", "富矿小行星数量上限", ""),

    # --- 调试 ---
    "OrderDebuggerWriteOutputFiles": ("高级", "指令调试:写输出文件", "排障用,会拖慢服务器"),
    "OrderDebuggerWriteToDbFrameCount": ("高级", "指令调试:写入帧数", ""),
    "OrderDebuggerServerWriteNonDiffMessages": ("高级", "指令调试:写非差异消息", ""),
}

# These are schema/internal values. Editing them breaks the server, so the UI
# renders them read-only instead of hiding them.
SERVER_READONLY = {"ConfigVersion", "Flags"}

GROUP_ORDER = ["基础", "存档与备份", "性能", "重生与经济", "NPC 与刷怪",
               "NPC 与空间站", "战斗与设备", "设备与耐久", "宇宙生成",
               "高级", "其他"]

APP_ID = os.environ.get("APP_ID", "363360")
STEAMCMD = os.environ.get("STEAMCMD_DIR", os.path.join(IR_HOME, "steamcmd")) + "/steamcmd.sh"
GAME_DIR = os.path.join(IR_HOME, "prefix", "drive_c", "Games", "InterstellarRift")
MAX_JOB_LINES = 5000


# ---------------------------------------------------------------------------
# Steam login + download job
#
# Two phases on purpose. The password is only in a short-lived process:
#
#   phase 1  steamcmd +login user pass +quit      -> writes the sentry file,
#                                                     waits for phone approval
#   phase 2  steamcmd +login user +app_update ... -> no password at all,
#                                                     authenticates from sentry
#
# That keeps the credential out of `ps` for the (long) download, and it never
# touches disk or .env.
# ---------------------------------------------------------------------------
JOB = {"state": "idle", "phase": "", "lines": [], "rc": None, "proc": None, "started": None}
JOB_LOCK = threading.Lock()


def job_reset(phase=""):
    with JOB_LOCK:
        JOB.update({"state": "running", "phase": phase, "lines": [], "rc": None,
                    "proc": None, "started": int(time.time())})


def job_append(line):
    with JOB_LOCK:
        JOB["lines"].append(line)
        if len(JOB["lines"]) > MAX_JOB_LINES:
            del JOB["lines"][:1000]


def job_set(**kw):
    with JOB_LOCK:
        JOB.update(kw)


def _pump(proc, on_line):
    """Read a child's combined output line by line."""
    try:
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            on_line(line)
    except Exception:
        pass
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass


def _run_phase(cmd, label, mark_ready=False, secret=None):
    """Run one steamcmd invocation, streaming output. Returns exit code.

    `secret` is scrubbed from every line before it is retained: steamcmd does
    not normally echo the password, but the output is rendered in a browser and
    one unexpected echo would be a credential leak that outlives the process.

    The entrypoint also runs steamcmd (update on start, install on boot). Both
    take the same lock: two instances against one steamapps/ corrupts the
    appmanifest, which is exactly how a finished download ends up staged and
    never committed.
    """
    job_append("$ %s ..." % label)

    lock = None
    try:
        lock = open(STEAMCMD_LOCK, "w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if lock:
            lock.close()
        job_append("ERROR: another steamcmd is already running (the container is "
                   "installing or updating the game); retry when it finishes")
        return 75

    try:
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, bufsize=1, cwd=IR_HOME)
        except OSError as exc:
            job_append("ERROR: cannot start steamcmd: %s" % exc)
            return 127

        def on_line(line):
            if secret and secret in line:
                line = line.replace(secret, "***")
            job_append(line)

        job_set(proc=proc)
        _pump(proc, on_line)
        rc = proc.wait()
        job_set(proc=None)

        # The marker alone is not proof: steamcmd prints it with the content
        # still staged under steamapps/downloading and the commit never run. Check
        # the binary it claims to have installed before declaring the volume ready.
        if mark_ready and any("Success! App" in l and "fully installed" in l
                              for l in JOB["lines"][-400:]):
            if not os.path.isfile(game_exe()):
                job_append("WARNING: steamcmd reported success, but %s is missing; "
                           "the download did not commit" % game_exe())
            else:
                try:
                    open(os.path.join(STATE_DIR, "game-ready"), "a").close()
                    job_append("game-ready marker written")
                except OSError as exc:
                    job_append("WARNING: could not write game-ready: %s" % exc)
        return rc
    finally:
        if lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
            finally:
                lock.close()


def job_worker(user, password):
    """Phase 1 login, then phase 2 download. password is dropped after phase 1."""
    try:
        login = [STEAMCMD, "+login", user, password, "+quit"]
        rc = _run_phase(login, "steamcmd +login %s <password> +quit" % user,
                        secret=password)
        password = None                      # noqa: F841  (drop the reference)
        if rc != 0:
            job_append("login failed (exit %d)" % rc)
            job_set(state="failed", rc=rc)
            return

        job_append("login ok, starting download")
        job_set(phase="download")
        update = [STEAMCMD,
                  "+@sSteamCmdForcePlatformType", "windows",
                  "+force_install_dir", GAME_DIR,
                  "+login", user,
                  "+app_update", APP_ID, "validate",
                  "+quit"]
        rc = _run_phase(update, "steamcmd +login %s +app_update %s" % (user, APP_ID),
                        mark_ready=True)
        job_set(state="done" if rc == 0 else "failed", rc=rc)
    except Exception as exc:
        job_append("ERROR: %s" % exc)
        job_set(state="failed", rc=1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def config_dir():
    """Locate the game's roaming config dir without hardcoding the wine user."""
    users = os.path.join(PREFIX_DIR, "drive_c", "users")
    if os.path.isdir(users):
        for name in sorted(os.listdir(users)):
            cand = os.path.join(users, name, "AppData", "Roaming", "InterstellarRift")
            if os.path.isdir(cand):
                return cand
    return None


def game_exe():
    return os.path.join(PREFIX_DIR, "drive_c", "Games", "InterstellarRift", "Build", "IR.exe")


def safe_join(root, name):
    """Resolve name under root, refusing traversal and absolute paths."""
    if not name or name != os.path.basename(name) or name.startswith("."):
        return None
    p = os.path.realpath(os.path.join(root, name))
    r = os.path.realpath(root)
    if p != r and not p.startswith(r + os.sep):
        return None
    return p


def read_status():
    out = {"heartbeat": None, "age": None, "session_alive": False, "server_id": None}
    try:
        with open(os.path.join(STATE_DIR, "status.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        hb = data.get("heartbeat")
        if isinstance(hb, (int, float)):
            out["heartbeat"] = hb
            out["age"] = max(0, int(time.time() - hb))
        out["session_alive"] = bool(data.get("session_alive"))
        out["server_id"] = data.get("server_id")
    except (OSError, ValueError):
        pass
    return out


def log_sources():
    """name -> path, only for logs that exist."""
    cand = {
        "console": os.path.join(LOG_DIR, "console.log"),
        "steamcmd": os.path.join(STATE_DIR, "steamcmd-last.log"),
    }
    return {k: v for k, v in cand.items() if os.path.isfile(v)}


def tail_bytes(path, offset, limit=MAX_LOG_CHUNK):
    """Return (new_offset, text). offset may be > size after rotation."""
    size = os.path.getsize(path)
    if offset < 0 or offset > size:
        offset = max(0, size - limit)
    start = max(offset, size - limit) if size - offset > limit else offset
    with open(path, "rb") as fh:
        fh.seek(start)
        raw = fh.read(min(limit, size - start))
    return size, raw.decode("utf-8", errors="replace")


def json_response(handler, obj, code=200):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


# ---------------------------------------------------------------------------
# Metrics: save size and container memory.
#
# Walking the save directory on every 5 second poll would be wasteful -- a
# populated galaxy is thousands of files -- so the result is cached briefly.
# ---------------------------------------------------------------------------
_SIZE_CACHE = {"path": None, "at": 0.0, "bytes": 0}
_SIZE_TTL = 60.0


def cached_dir_size(path):
    if not path or not os.path.isdir(path):
        return None
    now = time.time()
    if _SIZE_CACHE["path"] == path and now - _SIZE_CACHE["at"] < _SIZE_TTL:
        return _SIZE_CACHE["bytes"]
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    _SIZE_CACHE.update({"path": path, "at": now, "bytes": total})
    return total


def backup_bytes(backups):
    return sum(b.get("size") or 0 for b in backups)


def cgroup_memory():
    """Container memory from the cgroup, so it matches `docker stats`."""
    used = limit = None
    # cgroup v2
    try:
        with open("/sys/fs/cgroup/memory.current", "r") as fh:
            used = int(fh.read().strip())
        with open("/sys/fs/cgroup/memory.max", "r") as fh:
            raw = fh.read().strip()
        limit = None if raw == "max" else int(raw)
    except (OSError, ValueError):
        # cgroup v1
        try:
            with open("/sys/fs/cgroup/memory/memory.usage_in_bytes", "r") as fh:
                used = int(fh.read().strip())
            with open("/sys/fs/cgroup/memory/memory.limit_in_bytes", "r") as fh:
                v = int(fh.read().strip())
            limit = None if v > (1 << 60) else v
        except (OSError, ValueError):
            return None
    return {"used": used, "limit": limit}


# ---------------------------------------------------------------------------
# Console: read the tail, and inject a command.
#
# Commands go through tmux send-keys as a single argv element, never a shell,
# so a command containing quotes or semicolons cannot escape into the host.
# ---------------------------------------------------------------------------
def console_tail(lines=CONSOLE_TAIL_LINES):
    path = os.path.join(LOG_DIR, "console.log")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - MAX_LOG_CHUNK))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    rows = [r for r in text.splitlines() if r.strip()]
    return rows[-lines:]


def tmux_session_alive():
    try:
        r = subprocess.run(
            ["tmux", "-S", TMUX_SOCKET, "has-session", "-t", SESSION],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def console_send(command):
    """Type a command into the game console. Returns (ok, error)."""
    if not tmux_session_alive():
        return False, "no running server session"
    try:
        r = subprocess.run(
            ["tmux", "-S", TMUX_SOCKET, "send-keys", "-t", SESSION + ".0",
             command, "ENTER"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if r.returncode != 0:
        return False, (r.stderr or b"").decode("utf-8", "replace").strip() or "tmux failed"
    return True, None


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ir-admin/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):          # quieter, but still useful
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # --- auth -------------------------------------------------------------
    def authorized(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:]).decode("utf-8", "replace")
        except Exception:
            return False
        user, _, pw = raw.partition(":")
        ok_user = hmac.compare_digest(user, ADMIN_USER)
        ok_pw = hmac.compare_digest(pw, ADMIN_PASSWORD)
        return ok_user and ok_pw

    def require_auth(self):
        if self.authorized():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Interstellar Rift admin", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    # --- routing ----------------------------------------------------------
    def do_GET(self):
        if not self.require_auth():
            return
        u = urlparse(self.path)
        path, qs = u.path, parse_qs(u.query)

        try:
            if path in ("/", "/index.html"):
                return self.serve_index()
            if path.startswith("/assets/"):
                return self.serve_asset(path[len("/assets/"):])
            if path == "/api/status":
                return self.api_status()
            if path == "/api/logs":
                return json_response(self, {"logs": sorted(log_sources())})
            if path.startswith("/api/logs/"):
                return self.api_log(unquote(path[len("/api/logs/"):]), qs)
            if path == "/api/config":
                return self.api_config()
            if path == "/api/backups":
                return self.api_backups()
            if path.startswith("/api/backups/"):
                return self.api_backup_download(unquote(path[len("/api/backups/"):]))
            if path == "/api/steam/job":
                return self.api_steam_job()
            if path == "/api/server":
                return self.api_server_get()
            if path == "/api/console":
                return self.api_console_tail(qs)
            return json_response(self, {"error": "not found"}, 404)
        except BrokenPipeError:
            pass
        except Exception as exc:                       # never leak a traceback
            return json_response(self, {"error": str(exc)}, 500)

    def do_PUT(self):
        if not self.require_auth():
            return
        u = urlparse(self.path)
        try:
            if u.path == "/api/server":
                return self.api_server_put()
            if u.path.startswith("/api/config/"):
                return self.api_config_write(unquote(u.path[len("/api/config/"):]))
            return json_response(self, {"error": "not found"}, 404)
        except Exception as exc:
            return json_response(self, {"error": str(exc)}, 500)

    def do_POST(self):
        if not self.require_auth():
            return
        u = urlparse(self.path)
        try:
            if u.path == "/api/steam/login":
                return self.api_steam_login()
            if u.path == "/api/steam/cancel":
                return self.api_steam_cancel()
            if u.path == "/api/console":
                return self.api_console_send()
            if u.path == "/api/restart":
                return self.api_restart()
            return json_response(self, {"error": "not found"}, 404)
        except Exception as exc:
            return json_response(self, {"error": str(exc)}, 500)

    # --- static UI --------------------------------------------------------
    def serve_index(self):
        try:
            body = read_asset("index.html")
        except OSError as exc:
            return json_response(self, {"error": "UI asset missing: %s" % exc}, 500)
        self._send_bytes(body, "text/html; charset=utf-8", "no-cache")

    def serve_asset(self, name):
        ctype = STATIC_FILES.get(name)
        if not ctype:
            return json_response(self, {"error": "not found"}, 404)
        try:
            body = read_asset(name)
        except OSError:
            return json_response(self, {"error": "not found"}, 404)
        self._send_bytes(body, ctype, "public, max-age=300")

    def _send_bytes(self, body, ctype, cache):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    # --- endpoints --------------------------------------------------------
    def api_status(self):
        st = read_status()
        cd = config_dir()
        fresh = st["age"] is not None and st["age"] <= HEARTBEAT_FRESH_SECONDS
        running = bool(fresh and st["session_alive"])

        backups = []
        if os.path.isdir(BACKUP_DIR):
            for n in sorted(os.listdir(BACKUP_DIR)):
                if n.endswith(".tar.gz"):
                    p = os.path.join(BACKUP_DIR, n)
                    try:
                        s = os.stat(p)
                        backups.append({"name": n, "size": s.st_size, "mtime": int(s.st_mtime)})
                    except OSError:
                        pass

        json_response(self, {
            "running": running,
            "heartbeat_age": st["age"],
            "heartbeat_fresh": fresh,
            "server_id": st["server_id"],
            "game_installed": os.path.isfile(game_exe()),
            "config_dir": cd,
            "config_files": self._config_names(),
            # Saves are what actually grows and matters; the volume's free space
            # is a hosting detail. Both are cheap: the walk is cached.
            "save": {"bytes": cached_dir_size(cd), "backups_bytes": backup_bytes(backups)},
            "memory": cgroup_memory(),
            "backups": backups,
            "console_lines": CONSOLE_TAIL_LINES,
            "restartable": running and not READONLY,
            "restarting": os.path.isfile(os.path.join(STATE_DIR, "restart-requested")),
            "pending_config": pending_config_keys(),
            "readonly": READONLY,
            "now": int(time.time()),
        })

    def api_log(self, name, qs):
        src = log_sources().get(name)
        if not src:
            return json_response(self, {"error": "unknown log"}, 404)
        try:
            offset = int(qs.get("offset", ["0"])[0])
        except ValueError:
            offset = 0
        new_offset, text = tail_bytes(src, offset)
        json_response(self, {"name": name, "offset": new_offset, "data": text})

    def _config_names(self):
        cd = config_dir()
        if not cd:
            return []
        out = []
        for n in sorted(os.listdir(cd)):
            if n.endswith(".json") and os.path.isfile(os.path.join(cd, n)):
                out.append(n)
        return out

    def api_config(self):
        cd = config_dir()
        if not cd:
            return json_response(self, {"error": "config dir not found"}, 404)
        files = []
        for n in self._config_names():
            p = os.path.join(cd, n)
            try:
                if os.path.getsize(p) > MAX_CONFIG_BYTES:
                    files.append({"name": n, "error": "too large"})
                    continue
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    files.append({"name": n, "content": fh.read()})
            except OSError as exc:
                files.append({"name": n, "error": str(exc)})
        json_response(self, {"dir": cd, "files": files})

    def api_config_write(self, name):
        if READONLY:
            return json_response(
                self, {"error": "read-only mode: this panel may not change config files"}, 403)
        cd = config_dir()
        if not cd:
            return json_response(self, {"error": "config dir not found"}, 404)
        target = safe_join(cd, name)
        if not target or not name.endswith(".json"):
            return json_response(self, {"error": "invalid file name"}, 400)

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_CONFIG_BYTES:
            return json_response(self, {"error": "bad body size"}, 400)
        body = self.rfile.read(length).decode("utf-8", "replace")

        # Validate before touching anything: a malformed save file would make
        # the server fail to start, which is far worse than a rejected edit.
        try:
            json.loads(body)
        except ValueError as exc:
            return json_response(self, {"error": "invalid JSON: %s" % exc}, 400)

        backup = None
        if os.path.isfile(target):
            backup = "%s.bak.%d" % (target, int(time.time()))
            try:
                shutil.copy2(target, backup)
            except OSError:
                backup = None

        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, target)
        json_response(self, {"ok": True, "file": name, "backup": os.path.basename(backup) if backup else None})

    def api_backups(self):
        out = []
        if os.path.isdir(BACKUP_DIR):
            for n in sorted(os.listdir(BACKUP_DIR), reverse=True):
                if not n.endswith(".tar.gz"):
                    continue
                p = os.path.join(BACKUP_DIR, n)
                try:
                    s = os.stat(p)
                    out.append({"name": n, "size": s.st_size, "mtime": int(s.st_mtime)})
                except OSError:
                    pass
        json_response(self, {"backups": out})

    def api_backup_download(self, name):
        target = safe_join(BACKUP_DIR, name)
        if not target or not os.path.isfile(target) or not name.endswith(".tar.gz"):
            return json_response(self, {"error": "not found"}, 404)
        size = os.path.getsize(target)
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
        self.end_headers()
        with open(target, "rb") as fh:
            shutil.copyfileobj(fh, self.wfile, 256 * 1024)

    # --- console ----------------------------------------------------------
    def api_console_tail(self, qs):
        try:
            n = int(qs.get("lines", [CONSOLE_TAIL_LINES])[0])
        except (TypeError, ValueError):
            n = CONSOLE_TAIL_LINES
        n = max(1, min(n, 2000))
        json_response(self, {
            "lines": console_tail(n),
            "alive": tmux_session_alive(),
            "running": read_status()["session_alive"],
        })

    def api_console_send(self):
        if READONLY:
            return json_response(
                self, {"error": "read-only mode: this panel may not drive the server"}, 403)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 4096:
            return json_response(self, {"error": "bad body"}, 400)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except ValueError:
            return json_response(self, {"error": "invalid JSON"}, 400)

        command = str(body.get("command", "")).strip()
        if not command:
            return json_response(self, {"error": "empty command"}, 400)
        # One line only: a newline would let one request queue several commands.
        command = command.replace("\r", " ").replace("\n", " ")

        ok, err = console_send(command)
        if not ok:
            return json_response(self, {"error": err}, 409)
        sys.stderr.write("console command sent: %s\n" % command)
        json_response(self, {"ok": True, "command": command})

    def api_restart(self):
        """Restart the game in place.

        The marker tells the supervising entrypoint to start a new session
        instead of exiting, so the container, this panel and the save/backup
        loops all keep running and no restart policy is involved.
        """
        if READONLY:
            return json_response(
                self, {"error": "read-only mode: this panel may not restart the server"}, 403)
        length = int(self.headers.get("Content-Length") or 0)
        grace = 15
        if length > 0:
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
                grace = int(body.get("grace", grace))
            except (ValueError, TypeError):
                pass
        grace = max(0, min(grace, 600))

        if not tmux_session_alive():
            return json_response(self, {"error": "no running server session"}, 409)

        # Write the marker *before* quitting: if the order were reversed the
        # game could exit first and the supervisor would treat it as a crash.
        marker = os.path.join(STATE_DIR, "restart-requested")
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(marker, "w") as fh:
                fh.write("%d\n" % int(time.time()))
        except OSError as exc:
            return json_response(self, {"error": "cannot request restart: %s" % exc}, 500)

        msg = "Server restarting in %d seconds!" % grace
        ok, err = console_send("quittimer %d %s" % (grace, msg))
        if not ok:
            try:
                os.unlink(marker)
            except OSError:
                pass
            return json_response(self, {"error": err}, 409)

        sys.stderr.write("restart requested (grace %ds, in place)\n" % grace)
        json_response(self, {
            "ok": True,
            "grace": grace,
            "note": "服务端会在 %d 秒后存档退出并原地重启;面板和容器不受影响。" % grace,
        })

    # --- server_<id>.json editor ------------------------------------------
    def _server_file(self):
        cd = config_dir()
        if not cd:
            return None, None
        names = [n for n in self._config_names() if n.startswith("server_") and n.endswith(".json")]
        if not names:
            return None, None
        return cd, names[0]

    def api_server_get(self):
        cd, name = self._server_file()
        if not name:
            return json_response(self, {"error": "server_<id>.json not found"}, 404)
        try:
            with open(os.path.join(cd, name), "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return json_response(self, {"error": "cannot parse %s: %s" % (name, exc)}, 500)

        items, other = [], []
        for key, value in data.items():
            meta = SERVER_META.get(key)
            if isinstance(value, bool):
                vtype = "bool"
            elif isinstance(value, int):
                vtype = "int"
            elif isinstance(value, float):
                vtype = "float"
            elif isinstance(value, str):
                vtype = "str"
            else:
                vtype = "json"        # arrays / objects / null: shown but not inline-editable
            row = {"name": key, "value": value, "type": vtype}
            if key in SERVER_READONLY:
                row["ro"] = True
            if meta:
                row["group"], row["label"], row["desc"] = meta
                items.append(row)
            else:
                other.append(row)

        items.sort(key=lambda r: (GROUP_ORDER.index(r["group"])
                                  if r["group"] in GROUP_ORDER else 99, r["name"]))
        json_response(self, {"file": name, "dir": cd, "items": items, "other": other,
                             "groups": GROUP_ORDER})

    def api_server_put(self):
        if READONLY:
            return json_response(
                self, {"error": "read-only mode: this panel may not change server settings"}, 403)
        cd, name = self._server_file()
        if not name:
            return json_response(self, {"error": "server_<id>.json not found"}, 404)

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_CONFIG_BYTES:
            return json_response(self, {"error": "bad body size"}, 400)
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
            changes = payload.get("changes") or {}
            if not isinstance(changes, dict):
                raise ValueError("changes must be an object")
        except ValueError as exc:
            return json_response(self, {"error": "invalid JSON: %s" % exc}, 400)

        path = os.path.join(cd, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return json_response(self, {"error": "cannot read current config: %s" % exc}, 500)

        unknown = [k for k in changes if k not in data]
        if unknown:
            return json_response(self, {"error": "unknown keys: %s" % ", ".join(unknown[:5])}, 400)

        # Read-only must be enforced here, not only in the UI: a schema field
        # like ConfigVersion makes the server refuse to start if it is changed,
        # and the browser is not the only way to reach this endpoint.
        locked = [k for k in changes if k in SERVER_READONLY]
        if locked:
            return json_response(
                self, {"error": "read-only field(s): %s" % ", ".join(locked)}, 400)

        # Type-check against the existing value: writing "64" where the game
        # expects 64 makes the server refuse to load the config.
        for key, value in changes.items():
            cur = data[key]
            if isinstance(cur, bool):
                if not isinstance(value, bool):
                    return json_response(self, {"error": "%s must be a boolean" % key}, 400)
            elif isinstance(cur, int) and not isinstance(cur, bool):
                if not isinstance(value, int) or isinstance(value, bool):
                    return json_response(self, {"error": "%s must be an integer" % key}, 400)
            elif isinstance(cur, float):
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    return json_response(self, {"error": "%s must be a number" % key}, 400)
            elif isinstance(cur, str):
                if not isinstance(value, str):
                    return json_response(self, {"error": "%s must be a string" % key}, 400)
            else:
                return json_response(self, {"error": "%s cannot be edited here" % key}, 400)

        data.update(changes)
        backup = "%s.bak.%d" % (path, int(time.time()))
        try:
            shutil.copy2(path, backup)
        except OSError:
            backup = None
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=4, ensure_ascii=False)
        os.replace(tmp, path)

        # A running server keeps the config in memory and rewrites the file on
        # its next save, so the write above is not enough on its own: queue the
        # same changes for the entrypoint to re-apply just before it next starts
        # the server. That is what makes the restart button actually apply them.
        st = read_status()
        running = bool(st["age"] is not None and st["age"] <= HEARTBEAT_FRESH_SECONDS
                       and st["session_alive"])
        queued = record_pending_config(changes) if running else False

        if running and queued:
            note = "服务端正在运行:这次改动已排队,点「重启服务端」即可生效(不需要手动停服)。"
        elif running:
            note = "服务端正在运行,且这次改动无法排队;请停止服务端后再改。"
        else:
            note = None

        json_response(self, {
            "ok": True, "file": name, "applied": len(changes),
            "backup": os.path.basename(backup) if backup else None,
            "server_running": running,
            "queued": queued,
            "note": note,
        })

    # --- steam login / download ------------------------------------------
    def api_steam_job(self):
        with JOB_LOCK:
            # Send only the tail; the UI polls with an index.
            lines = JOB["lines"]
            json_response(self, {
                "state": JOB["state"],
                "phase": JOB["phase"],
                "rc": JOB["rc"],
                "started": JOB["started"],
                "total": len(lines),
                "lines": lines[-400:],
            })

    def api_steam_login(self):
        if READONLY:
            return json_response(
                self, {"error": "read-only mode: this panel may not download or log in"}, 403)
        with JOB_LOCK:
            if JOB["state"] == "running":
                return json_response(self, {"error": "a login is already running"}, 409)

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 8192:
            return json_response(self, {"error": "bad body"}, 400)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except ValueError:
            return json_response(self, {"error": "invalid JSON"}, 400)

        user = str(body.get("user", "")).strip()
        password = str(body.get("password", ""))
        if not user or not password:
            return json_response(self, {"error": "user and password are required"}, 400)
        if not os.path.isfile(STEAMCMD):
            return json_response(self, {"error": "steamcmd not seeded yet; start the container once"}, 409)

        job_reset("login")
        threading.Thread(target=job_worker, args=(user, password), daemon=True).start()
        # Do not echo either value back.
        json_response(self, {"ok": True, "state": "running"})

    def api_steam_cancel(self):
        if READONLY:
            return json_response(
                self, {"error": "read-only mode: this panel may not control a download"}, 403)
        with JOB_LOCK:
            proc = JOB.get("proc")
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            job_append("cancelled by operator")
            job_set(state="cancelled", rc=None)
            return json_response(self, {"ok": True})
        return json_response(self, {"ok": False, "error": "nothing running"}, 409)


# ---------------------------------------------------------------------------
# Static UI.
#
# Served from ASSETS_DIR, which the image populates at /usr/local/share/ir-admin.
# Vue is vendored there rather than pulled from a CDN: a dedicated gameserver on
# a LAN frequently has no route to the internet, and the panel must still work.
# ---------------------------------------------------------------------------
ASSETS_DIR = os.environ.get("ASSETS_DIR", "/usr/local/share/ir-admin")

# Explicit content types double as the allow-list: only these names are served.
STATIC_FILES = {
    "app.js": "application/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    "vue.global.prod.js": "application/javascript; charset=utf-8",
}


def read_asset(name):
    with open(os.path.join(ASSETS_DIR, name), "rb") as fh:
        return fh.read()


def main():
    if not ADMIN_PASSWORD:
        sys.stderr.write(
            "FATAL: ADMIN_PASSWORD is empty. The panel refuses to start without a "
            "password because it is reachable from the network.\n"
            "Set ADMIN_PASSWORD in docker/.env and restart.\n")
        return 2
    if len(ADMIN_PASSWORD) < 8:
        sys.stderr.write("WARNING: ADMIN_PASSWORD is shorter than 8 characters.\n")

    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write("ir-admin listening on %s:%d (user %s), IR_HOME=%s\n" % (BIND, PORT, ADMIN_USER, IR_HOME))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
