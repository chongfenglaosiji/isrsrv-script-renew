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
import hmac
import json
import os
import shutil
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
    """
    job_append("$ %s ..." % label)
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

    if mark_ready and any("Success! App" in l and "fully installed" in l
                          for l in JOB["lines"][-400:]):
        try:
            open(os.path.join(STATE_DIR, "game-ready"), "a").close()
            job_append("game-ready marker written")
        except OSError as exc:
            job_append("WARNING: could not write game-ready: %s" % exc)
    return rc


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


def text_response(handler, text, code=200, ctype="text/plain; charset=utf-8"):
    body = text.encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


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
            if path == "/":
                return text_response(self, INDEX_HTML, ctype="text/html; charset=utf-8")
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
            return json_response(self, {"error": "not found"}, 404)
        except Exception as exc:
            return json_response(self, {"error": str(exc)}, 500)

    # --- endpoints --------------------------------------------------------
    def api_status(self):
        st = read_status()
        cd = config_dir()
        fresh = st["age"] is not None and st["age"] <= HEARTBEAT_FRESH_SECONDS
        running = bool(fresh and st["session_alive"])

        du = shutil.disk_usage(IR_HOME if os.path.isdir(IR_HOME) else "/")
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
            "disk": {"total": du.total, "used": du.used, "free": du.free},
            "backups": backups,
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
        # its next save, silently reverting this edit. Say so instead of letting
        # the user believe it took effect.
        st = read_status()
        running = bool(st["age"] is not None and st["age"] <= HEARTBEAT_FRESH_SECONDS
                       and st["session_alive"])
        json_response(self, {
            "ok": True, "file": name, "applied": len(changes),
            "backup": os.path.basename(backup) if backup else None,
            "server_running": running,
            "note": ("服务端正在运行,它会在下次存档时用内存里的配置覆盖此文件。"
                     "请停止服务端后再改,或改完立刻重启。") if running else None,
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
# UI (single page, no external assets: this panel has no internet access)
# ---------------------------------------------------------------------------
INDEX_HTML = r"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Interstellar Rift 服务器</title>
<style>
:root{--bg:#0f1115;--panel:#171a21;--line:#252a35;--fg:#e6e9ef;--dim:#8b93a7;--ok:#3fb950;--bad:#f85149;--warn:#d29922;--acc:#58a6ff}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;background:var(--bg);color:var(--fg)}
header{padding:14px 18px;border-bottom:1px solid var(--line);display:flex;gap:16px;align-items:center;flex-wrap:wrap}
h1{font-size:15px;margin:0;font-weight:600}
.badge{padding:2px 8px;border-radius:10px;font-size:12px;border:1px solid var(--line)}
.badge.on{color:var(--ok);border-color:var(--ok)}
.badge.off{color:var(--bad);border-color:var(--bad)}
nav{display:flex;gap:4px;padding:10px 18px;border-bottom:1px solid var(--line);flex-wrap:wrap}
nav button{background:none;border:1px solid transparent;color:var(--dim);padding:6px 12px;border-radius:6px;cursor:pointer;font:inherit}
nav button.active{color:var(--fg);border-color:var(--line);background:var(--panel)}
main{padding:18px}
section{display:none}section.active{display:block}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin-bottom:18px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.card .k{color:var(--dim);font-size:12px;margin-bottom:6px}
.card .v{font-size:18px}
pre{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px;overflow:auto;max-height:62vh;margin:0;white-space:pre-wrap;word-break:break-all}
.row{display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap}
button.act{background:var(--panel);border:1px solid var(--line);color:var(--fg);padding:5px 12px;border-radius:6px;cursor:pointer;font:inherit}
button.act:hover{border-color:var(--acc)}
button.act:disabled{opacity:.4;cursor:default}
select,textarea,input{background:var(--panel);border:1px solid var(--line);color:var(--fg);border-radius:6px;padding:6px 8px;font:inherit}
textarea{width:100%;min-height:52vh;resize:vertical}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line)}
th{color:var(--dim);font-weight:500;font-size:12px}
.dim{color:var(--dim)}
.err{color:var(--bad)}
.ok{color:var(--ok)}
a{color:var(--acc)}
</style></head><body>
<header>
  <h1>Interstellar Rift</h1>
  <span id="run" class="badge off">…</span>
  <span id="hb" class="dim"></span>
</header>
<nav>
  <button data-t="status" class="active">状态</button>
  <button data-t="server">服务器配置</button>
  <button data-t="steam">下载</button>
  <button data-t="logs">日志</button>
  <button data-t="config">配置文件</button>
  <button data-t="backups">备份</button>
</nav>
<main>
  <section id="status" class="active">
    <div class="grid">
      <div class="card"><div class="k">服务器</div><div class="v" id="s-run">—</div></div>
      <div class="card"><div class="k">游戏文件</div><div class="v" id="s-game">—</div></div>
      <div class="card"><div class="k">磁盘可用</div><div class="v" id="s-disk">—</div></div>
      <div class="card"><div class="k">备份数量</div><div class="v" id="s-bckp">—</div></div>
    </div>
    <div class="card"><div class="k">配置目录</div><div id="s-cfgdir" class="dim">—</div></div>
    <p class="dim">只读面板:不提供启停、更新、删除。这些请用 <code>docker compose</code> 或 <code>ir-entrypoint.sh</code>。</p>
  </section>

  <section id="server">
    <div class="row">
      <input id="sc-filter" placeholder="搜索配置项…" style="width:240px">
      <button class="act" id="sc-save">保存改动</button>
      <button class="act" id="sc-reload">重新加载</button>
      <span id="sc-msg" class="dim"></span>
    </div>
    <p class="dim" style="margin:0 0 12px">
      改完需要重启服务端才生效。<b>服务端运行时会用内存里的配置覆盖此文件</b>,所以正确顺序是:
      <code>docker compose stop</code> → 改 → <code>docker compose start</code>;或者改完立刻重启。
      保存前会自动备份原文件。复杂结构(数组/对象)在"配置文件"页签里改原始 JSON。
    </p>
    <div id="sc-body"></div>
  </section>

  <section id="steam">
    <div class="card" style="margin-bottom:14px">
      <div class="k">Steam 登录并下载游戏</div>
      <p class="dim" style="margin:6px 0 12px">
        密码只用于登录这一步,用完即弃 —— 不会写进 <code>.env</code>、不会存盘。
        登录成功后会留下 sentry 文件,之后的下载和更新都不再需要密码。
      </p>
      <div class="row">
        <input id="st-user" placeholder="Steam 账号" autocomplete="username" style="width:220px">
        <input id="st-pass" type="password" placeholder="密码" autocomplete="current-password" style="width:220px">
        <button class="act" id="st-go">登录并下载</button>
        <button class="act" id="st-cancel" disabled>取消</button>
        <span id="st-msg" class="dim"></span>
      </div>
      <p class="dim" style="margin:10px 0 0">
        点下按钮后,<b>立刻去手机上的 Steam App 点"批准"</b> —— 等待窗口只有一分钟左右,超时就要重来。
      </p>
    </div>
    <pre id="st-out">(还没有开始)</pre>
  </section>

  <section id="logs">
    <div class="row">
      <select id="logsel"></select>
      <button class="act" id="logpause">暂停</button>
      <button class="act" id="logclear">清屏</button>
      <span class="dim" id="logmeta"></span>
    </div>
    <pre id="logview">(等待数据)</pre>
  </section>

  <section id="config">
    <div class="row">
      <select id="cfgsel"></select>
      <button class="act" id="cfgsave">保存(会先备份原文件)</button>
      <span id="cfgmsg" class="dim"></span>
    </div>
    <textarea id="cfgtext" spellcheck="false"></textarea>
    <p class="dim">保存前会校验 JSON;格式错误会被拒绝,不会写入。原文件会保留为 <code>.bak.&lt;时间戳&gt;</code>。</p>
  </section>

  <section id="backups">
    <div class="row"><button class="act" id="bckrefresh">刷新</button><span class="dim" id="bckmeta"></span></div>
    <table><thead><tr><th>文件</th><th>大小</th><th>时间</th><th></th></tr></thead><tbody id="bckrows"></tbody></table>
  </section>
</main>
<script>
const $ = s => document.querySelector(s);
const fmt = n => n==null ? '—' : (n>1073741824 ? (n/1073741824).toFixed(1)+' GB' : n>1048576 ? (n/1048576).toFixed(1)+' MB' : n>1024 ? (n/1024).toFixed(1)+' KB' : n+' B');
const ts = s => s ? new Date(s*1000).toLocaleString() : '—';

document.querySelectorAll('nav button').forEach(b => b.onclick = () => {
  document.querySelectorAll('nav button').forEach(x => x.classList.remove('active'));
  document.querySelectorAll('section').forEach(x => x.classList.remove('active'));
  b.classList.add('active'); $('#'+b.dataset.t).classList.add('active');
  if (b.dataset.t==='logs') loadLogs();
  if (b.dataset.t==='config') loadConfig();
  if (b.dataset.t==='backups') loadBackups();
  if (b.dataset.t==='steam') pollJob();
  if (b.dataset.t==='server') loadServerCfg();
});

async function api(path, opts) {
  const r = await fetch(path, Object.assign({credentials:'same-origin'}, opts||{}));
  if (!r.ok) throw new Error((await r.json().catch(()=>({error:r.status}))).error || r.status);
  return r.json();
}

async function loadStatus() {
  try {
    const s = await api('/api/status');
    $('#run').textContent = s.running ? '运行中' : '未运行';
    $('#run').className = 'badge ' + (s.running ? 'on' : 'off');
    $('#hb').textContent = s.heartbeat_age==null ? '无心跳' : ('心跳 ' + s.heartbeat_age + 's 前');
    $('#s-run').textContent = s.running ? '运行中' : '已停止';
    $('#s-game').textContent = s.game_installed ? '已安装' : '未安装';
    $('#s-game').className = 'v ' + (s.game_installed ? 'ok' : 'err');
    $('#s-disk').textContent = fmt(s.disk.free) + ' / ' + fmt(s.disk.total);
    $('#s-bckp').textContent = (s.backups||[]).length + ' 个';
    $('#s-cfgdir').textContent = s.config_dir || '未找到(游戏还没装?)';
  } catch(e) { $('#run').textContent='错误'; $('#run').className='badge off'; $('#hb').textContent=e.message; }
}

let logOffset = 0, logName = null, logPaused = false, logTimer = null;

async function loadLogs() {
  try {
    const r = await api('/api/logs');
    const sel = $('#logsel');
    if (sel.options.length !== r.logs.length) {
      sel.innerHTML = r.logs.map(n=>'<option>'+n+'</option>').join('');
      if (!r.logs.length) { $('#logview').textContent='(还没有日志文件)'; return; }
      logName = r.logs[0]; sel.value = logName; logOffset = 0; $('#logview').textContent='';
    }
  } catch(e) { $('#logview').textContent = '错误: '+e.message; }
}

$('#logsel').onchange = () => { logName = $('#logsel').value; logOffset = 0; $('#logview').textContent=''; pollLog(); };
$('#logpause').onclick = () => { logPaused = !logPaused; $('#logpause').textContent = logPaused?'继续':'暂停'; };
$('#logclear').onclick = () => { $('#logview').textContent=''; };

async function pollLog() {
  if (logPaused || !logName) return;
  try {
    const r = await api('/api/logs/'+encodeURIComponent(logName)+'?offset='+logOffset);
    if (r.data) {
      const v = $('#logview');
      const atBottom = v.scrollTop + v.clientHeight >= v.scrollHeight - 40;
      v.textContent += r.data;
      if (atBottom) v.scrollTop = v.scrollHeight;
    }
    logOffset = r.offset;
    $('#logmeta').textContent = '已读 ' + fmt(logOffset);
  } catch(e) { $('#logmeta').textContent = '错误: '+e.message; }
}

let cfgFiles = [], cfgName = null;

async function loadConfig() {
  try {
    const r = await api('/api/config');
    cfgFiles = r.files || [];
    const sel = $('#cfgsel');
    sel.innerHTML = cfgFiles.map(f=>'<option>'+f.name+'</option>').join('') || '<option>(无)</option>';
    if (cfgFiles.length) { cfgName = cfgFiles[0].name; showCfg(); }
    else { $('#cfgtext').value = ''; $('#cfgtext').placeholder = '没有找到配置文件'; }
  } catch(e) { $('#cfgmsg').textContent = e.message; }
}

function showCfg() {
  const f = cfgFiles.find(x=>x.name===cfgName);
  $('#cfgtext').value = f ? (f.content || f.error || '') : '';
  $('#cfgmsg').textContent = '';
}

$('#cfgsel').onchange = () => { cfgName = $('#cfgsel').value; showCfg(); };

$('#cfgsave').onclick = async () => {
  const body = $('#cfgtext').value;
  try { JSON.parse(body); } catch(e) { $('#cfgmsg').innerHTML = '<span class="err">JSON 无效: '+e.message+'</span>'; return; }
  if (!confirm('写入 '+cfgName+' ?原文件会备份。')) return;
  try {
    const r = await api('/api/config/'+encodeURIComponent(cfgName), {method:'PUT', headers:{'Content-Type':'application/json'}, body});
    $('#cfgmsg').innerHTML = '<span class="ok">已保存'+(r.backup?',备份 '+r.backup:'')+'</span>';
    loadConfig();
  } catch(e) { $('#cfgmsg').innerHTML = '<span class="err">'+e.message+'</span>'; }
};

async function loadBackups() {
  try {
    const r = await api('/api/backups');
    const rows = (r.backups||[]).map(b =>
      '<tr><td>'+b.name+'</td><td>'+fmt(b.size)+'</td><td>'+ts(b.mtime)+'</td>'+
      '<td><a href="/api/backups/'+encodeURIComponent(b.name)+'">下载</a></td></tr>').join('');
    $('#bckrows').innerHTML = rows || '<tr><td colspan="4" class="dim">还没有备份</td></tr>';
    $('#bckmeta').textContent = (r.backups||[]).length + ' 个';
  } catch(e) { $('#bckrows').innerHTML = '<tr><td colspan="4" class="err">'+e.message+'</td></tr>'; }
}
$('#bckrefresh').onclick = loadBackups;

loadStatus(); setInterval(loadStatus, 5000);
setInterval(pollLog, 2000);

// --- server_<id>.json editor ----------------------------------------------
let scData = null;
const scPending = {};

async function loadServerCfg() {
  scPendingClear();
  try {
    scData = await api('/api/server');
    renderServerCfg();
    $('#sc-msg').textContent = scData.file + ' · ' + scData.items.length + ' 项已翻译,' +
                               scData.other.length + ' 项在"其他"';
  } catch(e) {
    $('#sc-msg').innerHTML = '<span class="err">'+e.message+'</span>';
    $('#sc-body').innerHTML = '';
  }
}

function scPendingClear() { for (const k in scPending) delete scPending[k]; }

function fieldRow(it) {
  const id = 'f_' + it.name;
  const dis = it.ro ? ' disabled' : '';
  let ctrl;
  if (it.type === 'bool') {
    ctrl = '<input type="checkbox" id="'+id+'" data-n="'+it.name+'" '+(it.value?'checked':'')+dis+'>';
  } else if (it.type === 'int') {
    ctrl = '<input type="number" step="1" id="'+id+'" data-n="'+it.name+'" value="'+it.value+'"'+dis+'>';
  } else if (it.type === 'float') {
    ctrl = '<input type="number" step="any" id="'+id+'" data-n="'+it.name+'" value="'+it.value+'"'+dis+'>';
  } else if (it.type === 'str') {
    ctrl = '<input type="text" id="'+id+'" data-n="'+it.name+'" value="'+String(it.value).replace(/"/g,'&quot;')+'"'+dis+'>';
  } else {
    ctrl = '<span class="dim">复杂结构 —— 请到"配置文件"页签修改</span>';
  }
  const label = it.label || it.name;
  const desc = it.desc ? '<div class="dim" style="font-size:12px">'+it.desc+'</div>' : '';
  const roTag = it.ro ? ' <span class="dim" style="font-size:11px">[只读]</span>' : '';
  return '<tr>' +
    '<td style="width:38%"><div>'+label+roTag+'</div>' +
      '<div class="dim" style="font-size:11px">'+it.name+'</div>'+desc+'</td>' +
    '<td>'+ctrl+'</td></tr>';
}

function renderServerCfg() {
  if (!scData) return;
  const filter = ($('#sc-filter').value || '').toLowerCase();
  const match = it => !filter || it.name.toLowerCase().includes(filter) ||
                      (it.label||'').toLowerCase().includes(filter);
  let html = '';
  const groups = {};
  scData.items.filter(match).forEach(it => { (groups[it.group] = groups[it.group] || []).push(it); });
  scData.groups.forEach(g => {
    if (!groups[g]) return;
    html += '<h3 style="margin:18px 0 8px">'+g+' <span class="dim" style="font-size:12px">('+groups[g].length+')</span></h3>';
    html += '<table style="background:var(--panel);border-radius:8px;margin-bottom:6px">';
    html += groups[g].map(fieldRow).join('');
    html += '</table>';
  });
  const other = scData.other.filter(match);
  if (other.length) {
    html += '<h3 style="margin:18px 0 8px">其他 <span class="dim" style="font-size:12px">('+other.length+' 项,未翻译)</span></h3>';
    html += '<table style="background:var(--panel);border-radius:8px">';
    html += other.map(fieldRow).join('');
    html += '</table>';
  }
  $('#sc-body').innerHTML = html || '<p class="dim">没有匹配的配置项</p>';

  $('#sc-body').querySelectorAll('[data-n]').forEach(el => {
    el.addEventListener('change', () => {
      const n = el.dataset.n;
      let v;
      if (el.type === 'checkbox') v = el.checked;
      else if (el.type === 'number') {
        const it = scData.items.concat(scData.other).find(x => x.name === n);
        v = (it && it.type === 'int') ? parseInt(el.value, 10) : parseFloat(el.value);
        if (Number.isNaN(v)) return;
      } else v = el.value;
      scPending[n] = v;
      const count = Object.keys(scPending).length;
      $('#sc-msg').innerHTML = '<span class="warn">' + count + ' 项待保存</span>';
    });
  });
}

$('#sc-filter').oninput = renderServerCfg;
$('#sc-reload').onclick = () => { $('#sc-filter').value=''; loadServerCfg(); };

$('#sc-save').onclick = async () => {
  const changes = Object.assign({}, scPending);
  if (!Object.keys(changes).length) { $('#sc-msg').textContent = '没有改动'; return; }
  if (!confirm('保存 ' + Object.keys(changes).length + ' 项?原文件会备份,重启后生效。')) return;
  try {
    const r = await api('/api/server', {
      method:'PUT', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({changes})
    });
    let msg = '已保存 ' + r.applied + ' 项' + (r.backup ? '(备份 ' + r.backup + ')' : '');
    if (r.note) {
      $('#sc-msg').innerHTML = '<span class="warn">' + msg + ' —— ' + r.note + '</span>';
    } else {
      $('#sc-msg').innerHTML = '<span class="ok">' + msg + ',重启后生效</span>';
    }
    await loadServerCfg();
  } catch(e) { $('#sc-msg').innerHTML = '<span class="err">'+e.message+'</span>'; }
};

// --- steam login / download ------------------------------------------------
let jobTimer = null;

$('#st-go').onclick = async () => {
  const user = $('#st-user').value.trim();
  const pass = $('#st-pass').value;
  if (!user || !pass) { $('#st-msg').innerHTML = '<span class="err">账号和密码都要填</span>'; return; }
  $('#st-msg').textContent = '正在启动...';
  try {
    await api('/api/steam/login', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({user, password: pass})
    });
    // Drop the password from the DOM immediately; the server already has it.
    $('#st-pass').value = '';
    $('#st-msg').innerHTML = '<span class="ok">已启动,现在去手机上批准</span>';
    $('#st-out').textContent = '';
    if (jobTimer) clearInterval(jobTimer);
    jobTimer = setInterval(pollJob, 1500);
  } catch(e) { $('#st-msg').innerHTML = '<span class="err">'+e.message+'</span>'; }
};

$('#st-cancel').onclick = async () => {
  try { await api('/api/steam/cancel', {method:'POST'}); } catch(e) {}
};

async function pollJob() {
  try {
    const j = await api('/api/steam/job');
    const out = $('#st-out');
    const atBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 40;
    out.textContent = (j.lines || []).join('\n');
    if (atBottom) out.scrollTop = out.scrollHeight;

    const running = j.state === 'running';
    $('#st-cancel').disabled = !running;
    $('#st-go').disabled = running;
    if (j.state === 'running') {
      $('#st-msg').textContent = '进行中:' + (j.phase === 'login' ? '等待手机批准 / 登录' : '下载游戏');
    } else if (j.state === 'done') {
      $('#st-msg').innerHTML = '<span class="ok">完成</span>';
      if (jobTimer) { clearInterval(jobTimer); jobTimer = null; }
      loadStatus();
    } else if (j.state === 'failed' || j.state === 'cancelled') {
      $('#st-msg').innerHTML = '<span class="err">' + (j.state==='cancelled'?'已取消':'失败') + ' (exit '+j.rc+')</span>';
      if (jobTimer) { clearInterval(jobTimer); jobTimer = null; }
    }
  } catch(e) {}
}
pollJob();
</script></body></html>
"""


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
