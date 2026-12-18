# RMLink 终端客户端

0.4.0 的[网络列表、配对、按 IP 添加、接管与代理用法](lan-040.md)包括完整的 CLI 与本机接口。设备别名以探针 Flash 为准，电脑保存离线缓存。

`rmlink` 是随安装包一起分发的控制台入口，既可以当交互式菜单用，也能直接跑命令行脚本。退出界面后后台连接服务仍会留在用户态继续运行（它不注册 Windows 系统服务，配对和配置保存在 `%USERPROFILE%\.rmlink\connector.json`，日志在 `%USERPROFILE%\.rmlink\logs`）。

## 启动与界面操作

装好后在开始菜单点开 **RMLink**，或者在终端里直接运行 `rmlink` 进入主菜单。主菜单按使用流程组织为六个入口：**设备管理**、**连接与通道**、**Wi-Fi 网络管理**、**实时监控**、**固件/驱动升级**、**服务与诊断**。

- **以当前设备为中心**：进入**设备管理**可扫描并切换设备、配对/取消配对、查看设备信息、修改别名或设为默认设备；存在多台设备且尚未选定时，进入其他设备相关功能会自动弹出设备选择器。
- **键盘操作**：方向键移动焦点，`Enter` 进入或确认，菜单项前显示的数字/字母快捷键可一键直达；`q` 或 `Esc` 返回上一级（首页按 `q` 或 `Ctrl+C` 退出界面）。取消配对、重启后台服务和固件升级均有显式二次确认；表单输入留空回车或按 `Ctrl+C` 可直接取消。需要颜色关闭时可用 `--no-color` 或环境变量 `NO_COLOR`。
- **鼠标操作**：支持左键点击菜单和底部按钮、滚轮翻页或滚动日志、右键返回上一级。输入 Wi-Fi 名称、密码或路径等文字表单时会自动暂停鼠标捕获（密码全程隐藏显示）；需要复制文字时可按住 `Shift` 拖选。

首页和实时监控显示探针连接无线网络的信号强度。Wi-Fi 空闲时，控制台约每 2 秒查询一次。调试占用时，控制台从现有采集流读取约每秒更新的 RSSI，不额外查询探针。首次建立订阅后，暂停采样仍能更新信号。使用 USB、调试尚未建立数据流、任一端不支持该功能、读数无效或超过 3 秒没有新读数时，信号栏显示 `--`。

> 鼠标和交互界面已在 Windows Terminal / PowerShell 5.1 ConPTY 下测试；传统旧版 `conhost` 控制台和 Linux / macOS 终端暂未实测。

如果是从源码开发环境安装（非安装包），可以运行：

```powershell
.\scripts\Build-Connector.ps1
.\scripts\Install-Connector.ps1 -Install
rmlink
```

## 常用命令行

所有子命令都支持 `--json`（方便脚本解析）和 `--no-color`；涉及目标设备的子命令支持 `--device <完整 MAC>`（多设备共存时指定目标，`--device` 与位置参数不能同时指向不同设备）。`wifi`、`firmware`、`service`、`config` 需显式指定二级操作：

```powershell
rmlink devices                              # 列出已发现和已配对设备（支持 --ip 指定局域网地址）
rmlink pair <设备ID>                        # 配对设备（USB 直接授权，无线核对十色灯序并短按）
rmlink config show                          # 查看当前默认设备与固件仓库设置
rmlink config default <设备ID>              # 设为默认设备
rmlink config alias "工作台"                # 设置板端设备别名（--clear 清除）
rmlink config repo owner/repo               # 设置默认 GitHub 固件仓库
rmlink wifi status                          # 查询板端 Wi-Fi 状态（含开启状态）
rmlink wifi list                            # 查看已保存网络列表与优先级（另支持 add/edit/priority/switch/remove）
rmlink wifi hotspot                         # 读取本机当前开启的 2.4 GHz 热点信息
rmlink wifi configure --ssid "网络名称"     # 通过 USB 或已授权网络配置 Wi-Fi（交互隐藏输密码）
rmlink wifi on / off                        # 远程开启或关闭板端 Wi-Fi（保持 USB 常开）
rmlink peers list                           # 查看已授权电脑列表（另支持 revoke <编号> / clear --yes）
rmlink connect --transport auto             # 恢复后台连接（auto=USB 优先，也可选 usb / wifi；--takeover 接管空闲探针）
rmlink disconnect                           # 释放服务对设备的占用（保留配对）
rmlink openocd --device <设备ID>            # 启动本机独占 OpenOCD 代理（127.0.0.1:3241）
rmlink unpair                               # 取消配对
rmlink monitor                              # 查看实时收发速率与活动订阅
rmlink info                                 # 查看设备版本与连接信息
rmlink doctor --output .\rmlink-diag.json   # 导出环境、服务与设备诊断包
rmlink logs --lines 80                      # 查看最近后台日志
rmlink service status                       # 检查后台连接服务状态
rmlink service restart                      # 重启后台连接服务
rmlink service autostart on                 # 开启登录后自动启动后台服务（off 关闭）
rmlink firmware status                      # 查看设备当前固件与 OTA 分区状态
rmlink firmware inspect .\rmlink.bin        # 离线检查固件镜像与硬件指纹
rmlink firmware update --latest --yes       # 从 GitHub 升级最新正式固件（加 --prerelease 查测试版）
rmlink update check                         # 检查 GitHub 最新控制台与驱动安装包版本
rmlink update download                      # 下载并校验最新 Windows 安装包到本地
rmlink update install --yes                 # 下载校验并启动中文安装向导（加 --silent 静默覆盖）
```

### 几条使用边界

- **配网安全**：脚本自动化传密码可以用 `--password-stdin`（UTF-8 标准输入），开放热点需显式加 `--open-network`。工具不会提供明文密码参数，也不会把密码落盘到本机配置或诊断文件里。
- **操作互斥**：只要目标当前正被 Orbit 或其他 API 会话占用，切换传输、断开连接、取消配对、USB 配网和 OTA 升级都会被直接拒绝。
- **监控指标口径**：首页和 `monitor` 里显示的速率按连接服务实际收发的应用层字节求差（含 DAP 帧头和压缩采样流，不含底层 TCP/IP 或 USB 总线开销）。采样频率按探针自带时间戳计算；如果没有任务在跑会直接显示不可用，不会拿历史缓存伪造当前速率。

## 本机后台 HTTP 接口（API 1.4）

控制台和公开 SDK 读取后台服务实际监听的本机端口，默认使用 `3243`。用 `rmlink service status --json` 可查看当前 `api_port`。除了核心调试与订阅接口（见 [API v1 说明](api-v1.md)），终端管理功能对应以下路由：

| 路由 | 用途 |
| --- | --- |
| `GET /v1/usb-devices` | 查询已连接的原生 USB 探针并合并到设备列表 |
| `GET / POST /v1/preferences` | 读取或保存默认设备 |
| `POST /v1/alias` | 修改已配对设备别名 |
| `POST /v1/connect`、`/disconnect`、`/unpair` | 控制设备连接状态与配对 |
| `GET /v1/devices/{id}/metrics` | 读取被动收发计数与当前订阅缓存统计 |
| `GET / POST /v1/devices/{id}/wifi` | 查询网络状态、配置已保存的网络或通过 `{"enabled": bool}` 开关板端 Wi-Fi |
| `GET / POST /v1/devices/{id}/wifi/profiles` | 管理多组已保存网络、优先级排序、试连切换与删除（详见 [lan-040.md](lan-040.md)） |
| `GET / POST /v1/devices/{id}/peers` | 查看已授权电脑列表、撤销指定电脑或经 USB 清空授权 |
| `POST / GET / DELETE /v1/openocd` | 启动、查询或停止本机独占 OpenOCD 代理 |
| `GET / POST /v1/devices/{id}/firmware` | 查询 OTA 状态，或执行分片上传（`begin/write/finish/abort`）与提交重启 |
