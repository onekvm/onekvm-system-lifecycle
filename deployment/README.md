# NanoKVM 系统应用部署

`onekvm-deploy` 管理 NanoKVM 已启动 A/B 槽的 Core、CLI、Web UI、已装语言、机型资源和视频后端。应用变更期间控制台会短暂断开。

## 生成和采用

从已验证的发布 SquashFS 解包到 `BASE`，收集该组合使用的确切 IPK。直接使用镜像内版本的成员由清单从 `BASE` 读取。标准发行和调试包使用同样的命令。在发行来源核对清单和包，再将它们交给设备上的 root。

```sh
./onekvm-system-lifecycle/deployment/onekvm-deploy manifest \
  --base "$BASE" --output "$BUNDLE/manifest.json" "$BUNDLE"/*.ipk
```

如果设备只安装了部分镜像语言，重复传入 `--language onekvm-l10n-<语言>` 绑定实际语言集合。更新 UI 时，包集合须覆盖所有已装语言且版本一致。Core 和 CLI 使用相同包版本。镜像内保留依赖的摘要覆盖状态记录、包信息及其受管理文件。含独立 IPK 的成员另记录归档 SHA-256 和逐文件摘要。

为设备当前已经验证的组合制作第一份清单。采用时同时核对执行中的 Core、存量 opkg 记录及文件内容。如果当前有直接安装的调试包，初次采用要用对应的原始包。

```sh
current=$(onekvm-deploy prepare /path/current/manifest.json)
onekvm-deploy adopt "$current"
next=$(onekvm-deploy prepare /path/candidate/manifest.json)
onekvm-deploy activate "$next"
onekvm-deploy status
onekvm-deploy rollback --to "$current"
```

设备端清单默认从同一目录读取包。可用 `prepare ... --packages /path/packages` 指定包目录。准备成功会输出组合 ID，重复准备或激活同一 ID 可按当前状态安全完成。带 `--to` 的回滚可重试，等于当前 ID 时只核对当前组合。

## 运维

| 命令 | 结果 |
| --- | --- |
| `status` | 查看当前、前一、可用组合和未完成事务 |
| `audit` | 核对声明的应用路径、Web 和语言资源目录以及运行中的 Core 可执行文件 |
| `audit /usr/bin/onekvm-server` | 核对指定路径的 SHA-256、权限和组合记录，也检查运行进程 |
| `repair` | 将已知受管理路径恢复到当前组合，并在部署目录保留被替换的本地文件 |
| `discard <id>` | 删除不用的准备材料，正在使用和可回滚的组合会保留 |
| `recover` | 重试未完成的事务恢复；启动时会自动恢复已记录的未提交事务 |
| `detach` | 恢复本槽镜像内的应用与 opkg 记录，允许 RAUC 更新和常规槽位切换 |

`audit` 的 `image`、`ipk` 和 `debug-package` 表示内容与已核对的来源一致。持久 overlay 中同内容的副本会匹配同一摘要。未知覆盖会显示实际与期望摘要。仅核对的陌生路径仍留在原处，`repair` 只会恢复清单认识的路径。

准备和切换会核对机型、槽、boot 和镜像 build ID、内核标识、可用空间、精确依赖和已声明文件。更换内核、依赖、网络系统单元或其他启动资源时，使用签名系统更新。应用组合激活后先运行现有网络配置准备，再检查 Core 的进程、D-Bus 和本机 Web 认证入口。HTTP 503 或已配置状态异常会撤销组合变更。退出 SSH 后可用 `journalctl -u onekvm-app-deployment` 和 `status` 查看结果。

更换 CLI 可执行文件需要设备提供可执行的 `/usr/libexec/onekvm/check-deployment-config`。检查程序依次收到当前、候选两个实际 CLI 的绝对路径。它须在切换前判断两代程序能否安全读取当前持久配置并保留最近的授权，返回非零时事务停止。修复配置后再执行部署。回滚会用当前配置重新生成网络和授权投影，持久配置及第三方扩展从头到尾保留。

RAUC 预安装处理和 NanoKVM bootchooser 会检测共享 overlay 的部署状态。完成 `detach` 后可从网页安装系统更新或选择另一个槽。首次启用时需要使用已包含两个 RAUC 保护入口的系统镜像，或者同时安装配套的 `onekvm-persistence` 和 `rauc-conf`。通过包安装方式启用后先运行 `systemctl daemon-reload`，并从 `/etc/rauc/system.conf` 核对 `pre-install`。如果更新使用自定义 RAUC 配置，先确认其处理程序一致。
