# onekvm-system-lifecycle

[English](README.md) | 简体中文

OneKVM 平台无关的系统生命周期支持。本仓库当前负责跨目标平台使用的持久化
配置、扩展状态、软件包状态、内核模块更新、存储准备，以及进程看门狗。
看门狗订阅 `org.onekvm.Core1.Watchdog.Heartbeat`（Core 最少 10 秒一次）。
进程心跳静默 60 秒后可采集 `/proc` 堆栈到
`/var/log/onekvm/watchdog-last.dump`，再让内核 panic。`panic=10`
大约 10 秒后重启。显示器关闭或采集 0 FPS 不视为卡死。panic 次数用
持久计数而不是墙钟，因为 NanoKVM 没有电池 RTC。同一进程打开
`/dev/watchdog0` 并每 5 秒 keepalive（默认硬件超时 60 秒，不超过
DesignWare 上限，避免内核代喂）。`systemctl stop` 会 magic-close。
进程崩溃或 SIGKILL 则保持硬件武装。不要设置 systemd
`RuntimeWatchdogSec`（设备只能被打开一次）。panic 期间硬件看门狗保持
武装。CPU 卡在一次未完成的 MMIO 时不会执行这次 panic，硬件定时器仍会
复位，且不会更新 dump 文件。

机器专用的分区创建、首次启动迁移和硬件健康检查保留在对应机器支持仓库中。

[启动成功](boot-success/README.md)在正常启动后清除启动尝试计数。
[A/B 槽健康检查](rauc-health/README.md)确认或拒绝当前启动的槽；A/B 机型上计数要等它
通过后才清除。

[启动画面](boot-splash/README.md)提供共用的图集、字体和 systemd 启动进度单元。

[存储布局](storage/README.md)描述所有 OneKVM 机型的启动分区、A/B 槽和 userdata
分区，供首次启动、运行中的系统、Recovery 和镜像构建使用。

[采集芯片初始化](capture-chip-init/README.md)在 Core 启动前运行机型的采集芯片
hook，例如桥片固件升级。

[临时 USB ADB](adb/README.md) 提供经过明确确认的本地调试，不依赖 Core 或网络。
服务不随开机启动；调试期间暂停原本运行中的看门狗，清理时恢复。

OpenEmbedded 配方仍保留在 `meta-onekvm` layer，程序及其 systemd 单元和 drop-in 都从本仓库安装。

## NanoKVM 系统应用部署

系统应用组合的生成、采用、更新和回滚见[部署命令](deployment/README.md)。

## 许可证

MIT，详见 [LICENSE](LICENSE)。
