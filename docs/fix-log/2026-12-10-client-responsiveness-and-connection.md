# 优化客户端连接可靠性、并发解耦与交互响应速度（0.3.8）

## 日期与用户确认

- 确认日期：2026-12-10。
- 用户确认：安装 `0.3.8` 本地客户端并体验后，明确指示“写入，提交，上传，发布”。
- 覆盖范围说明：本次已由自动化测试、本地 `--onedir` 打包安装与冷/热启动实测及用户本地使用确认；板端固件（[rmlink_network.c](../../firmware/main/rmlink_network.c) mDNS 实例名去重）通过了 C 原生网络主机测试与 CI 构建验证，但未在实板探针上单独刷入 `0.3.8` 做多板 mDNS 实机对照。

## 问题描述

用户集中反馈 RMLink 客户端存在明显卡顿、假死与连接困难问题：

1. **客户端操作频繁假死**：配对过数台设备且部分设备离线时，进入设备管理、刷新设备列表、断开连接、切换 USB/Wi-Fi 通道，甚至 OTA 升级期间都会卡顿数秒至十余秒；实测本机已配对 7 台设备（其中 6 台开启自动重连且离线）在 `0.3.5` 下前台操作经常阻塞十余秒。
2. **首页交互粘滞与启动缓慢**：在 TUI 首页按方向键移动焦点响应滞后，速率显示偶发跳变；静态菜单/详情页每秒全屏重绘闪烁；点击扫描、切通道、查电脑热点或查询 GitHub 固件时无任何加载提示，等待期间误按的键会堆积到下一界面触发；`--onefile` 打包导致每次启动重复解压 `_MEI*` 并触发 Defender 扫描，冷启动长达数秒。
3. **连接与发现不稳定**：DNS/主机名解析异常时会直接中断后台刷新导致已配对 USB 设备也无法重连；Windows 热点或公用网络防火墙下仅单发一次 mDNS QU 组播容易丢包或回包被拦；插上未配对 USB 探针时首页不自动感知；主机侧 TCP 未开启 keepalive 导致断联感知慢；多台探针共用固定 mDNS 实例名 `"RMLink development"`。
4. **高负载采样与本地通信开销**：高频采集下 `Subscriptions.read()` 每次唤醒线性全扫 4096 帧队列；本地 HTTP 服务强制 `Connection: close` 且未开 `TCP_NODELAY`，客户端每次请求均重读 `connector.json` 与 `service-endpoint.json` 并新建 TCP 连接，且高频读盘可能与 Windows 上 `State.save()` 的 `os.replace()` 冲突触发 `PermissionError`。

## 根因分析

1. **全局锁 `refresh_lock` 串行阻塞**：`upkeep()` 每 5 秒持全局 `refresh_lock` 执行 2 秒固定等待的 mDNS `discover()` 以及串行遍历所有已配对设备的 TCP/USB 重连（每台离线设备 3 秒 TCP 超时），6 台离线设备即可占锁十余秒，阻塞所有管理接口与每个 4 KiB OTA 分片。
2. **TUI 与同步 HTTP 轮询耦合**：`shell()` 每次按键回到循环顶部都会同步请求 `/v1/status` 与 `/v1/devices/{id}/metrics`，每次请求在 `LocalService` 中重建 `ApiClient` 并从磁盘解析配置；`SignalReader` 在调试占用期间仍每秒发一次 Wi-Fi 状态请求抢占控制通路。
3. **单次发现与单发 mDNS 脆弱**：`_refresh()` 未隔离 `discover()` 异常；`discovery.py` 仅依赖 `getaddrinfo(socket.gethostname())` 且单发一次 QU 包，未启用多轮重试与 `224.0.0.251:5353` 组播监听；`upkeep()` 从不感知未配对 USB 热插拔。
4. **流读取与打包瓶颈**：`Subscriptions.read()` 用列表推导全扫 `deque(maxlen=4096)`；`Build-Connector.ps1` 将两个共享运行时的 EXE 分别以 `--onefile` 打包。

## 修改方案

将上位机客户端、连接服务与固件版本号统一由 `0.3.7` 升至 **`0.3.8`**，分四层实施修复：

### 1. 后台服务并发解耦、流式优化与持久化容错
- **`host/rmlink_connector/service.py` / `management.py` / `ota.py`**：
  - 将全局 `refresh_lock` 拆分为按设备独立锁 `device_lock(key)`、独立发现锁 `_discover_lock` 与独立 USB 扫描锁 `_usb_scan_lock`；OTA `route()` 与单设备连接/断开/切模式/Wi-Fi 控制仅锁目标设备。
  - `_refresh()` 隔离 `discover()` 异常（写入 `scan_error` 而不中断已配对设备重连），对已配对设备改为 `asyncio.gather()` 并行刷新；后台 `upkeep()` 对离线设备启用 `5s → 10s → 20s → 30s` 指数退避，设备上线、USB 热插拔或显式连接时立即重置。
  - `/v1/connect` 与 `/v1/transport` 仅刷新目标单设备（仅在 Wi-Fi 未连上时按需回退 mDNS）；活动调试会话期间跳过后台 `connection-health` 轮询；USB 在线且 IP 缺失时顺带读取 `0x80/04` 同步新 IP；`upkeep()` 通过无句柄 SetupAPI 路径对比轻量感知未配对 USB 探针热插拔。
  - `handle_http()` 开启 `TCP_NODELAY`，并在客户端显式声明 `Connection: keep-alive` 时复用持久连接，同时在空闲等待阶段监听 `self.stopping` 保证 `/v1/shutdown` 立即退出。
- **`host/rmlink_connector/subscriptions.py`**：`read()` 改为 `O(1)` 尾部判定 + `itertools.islice` 按单调序号切片，避免高频采样时全扫 4096 帧队列。
- **`host/rmlink_connector/state.py`**：`State.save()` 改用独立临时文件名，并在 Windows 上对 `os.replace()` 瞬态 `PermissionError` 短暂重试。
- **`host/sdk/rmlink-client.mjs`**：`decodeCaptureFrame()` 改为 256 项预计算 CRC32 查表。

### 2. 发现机制与连接诊断加固
- **`host/rmlink_connector/discovery.py`**：Windows 上补充 `iphlpapi.GetIpAddrTable` 枚举活动 IPv4 网卡并与异步 `getaddrinfo` 合并；容忍主机名解析失败；默认发现窗口改为 `1.5s` 内最多 3 轮发包（`0s / 0.35s / 0.8s`），并叠加共享 `224.0.0.251:5353` 组播监听与 QM 查询。
- **`host/rmlink_connector/tcp_options.py`**：在探针 TCP socket 上启用 `SO_KEEPALIVE` + Windows `WSAIoctl(SIO_KEEPALIVE_VALS)`（3s 空闲 / 1s 间隔，兼容 `asyncio.trsock.TransportSocket`）。
- **`host/rmlink_native_usb.py`**：新增无句柄 `UsbClient.interface_paths()`；细化 WinUSB 打开失败提示，区分未发现 WinUSB 接口、接口被其他进程占用与序列号不匹配。
- **`firmware/main/rmlink_network.c`**：将板端 mDNS 实例名由固定 `"RMLink development"` 改为每板唯一的 `hostname`（`rmlink-<mac>`）。

### 3. 本地客户端复用、TUI 流畅度与 `--onedir` 打包提速
- **`host/rmlink_connector/client.py` / `local_service.py`**：`ApiClient` 改为带 `TCP_NODELAY` 与发送前 `select` 断链预检的持久 `http.client.HTTPConnection`（Keep-Alive）；`LocalService` 按文件 `mtime/size` 缓存 `ApiClient`、缩短启动探测超时至 `0.3s`，并在服务启动前自动轮转超过 2 MiB 的 `service.log` / `service-error.log`。
- **`host/rmlink_connector/tui.py` / `console.py` / `console_input.py` / `controller.py`**：
  - 首页 `shell()` 解耦方向键移动与状态/指标轮询，移动光标零 HTTP 阻塞且不破坏速率采样；
  - 扫描、连接/切通道、查热点、GitHub 固件查询下载、故障诊断、重启服务前显示加载提示，完成后调用 `flush_input()` 清空积压输入；移除 `ui_wifi` 与设备详情返回时的冗余扫描；
  - 静态菜单与详情页不再每秒空刷重绘，VT 输出包裹 `\x1b[?2026h...\x1b[?2026l` 同步帧消除闪烁；`SignalReader` 在活动调试占用期间暂停轮询、空闲降频至 2s。
- **`scripts/Build-Connector.ps1` / `Install-Connector.ps1` / `build_windows_installer.py`**：改为单 `.spec` 多入口 `--onedir` 打包，让 `rmlink.exe` 与 `RMLinkConnector.exe` 共享同一份 `bin/_internal/`，消除 `--onefile` 每次启动解压 `_MEI*` 的开销。

## 涉及文件

- 上位机连接服务与客户端：`host/rmlink_connector/__init__.py`、`host/rmlink_connector/service.py`、`host/rmlink_connector/management.py`、`host/rmlink_connector/ota.py`、`host/rmlink_connector/discovery.py`、`host/rmlink_connector/subscriptions.py`、`host/rmlink_connector/state.py`、`host/rmlink_connector/tcp_options.py`、`host/rmlink_connector/client.py`、`host/rmlink_connector/local_service.py`、`host/rmlink_connector/controller.py`、`host/rmlink_connector/tui.py`、`host/rmlink_connector/console.py`、`host/rmlink_connector/console_input.py`、`host/rmlink_native_usb.py`。
- SDK 与打包脚本：`host/sdk/rmlink-client.mjs`、`scripts/Build-Connector.ps1`、`scripts/Install-Connector.ps1`、`scripts/build_windows_installer.py`。
- 固件：`firmware/CMakeLists.txt`、`firmware/main/rmlink_network.c`。
- 测试：`tests/host/test_responsiveness_and_recovery.py`。

## 构建与安装摘要

| 项目 | 本次结果 |
| --- | --- |
| 版本号 | `0.3.8`（上位机客户端/连接器与固件版本同步） |
| 打包方式 | PyInstaller 6.16.0 `--onedir`（`rmlink.exe` 与 `RMLinkConnector.exe` 共享 `bin/_internal/`） |
| 本地安装目录 | `%USERPROFILE%\.rmlink\app\bin\` |
| `rmlink.exe` SHA256 | `52D8BE11DA217B9E9F2603BE3FE9A06F3B35B31E711805D2C5F662C42B1D8252` |
| `RMLinkConnector.exe` SHA256 | `8D1881FDF27EB75F81252E6DBAF1A54E79755BCFAD55C1BC7AC406CA89D8C3B3` |
| 固件说明 | 本次修改 `firmware/main/rmlink_network.c` 的 mDNS 实例名为 `hostname`，正式 OTA 固件与 Windows 安装包随 `v0.3.8` Release 流水线构建发布 |

## 验证步骤与结果

### 1. 自动化测试
- **Python 主机全量单元测试**（`PYTHONPATH='host;scripts' python -m unittest discover -s tests/host -q`）：**296/296 通过**（含新增 `tests/host/test_responsiveness_and_recovery.py` 11 项回归测试，覆盖 `discover` 异常隔离、单设备锁隔离与并行刷新、离线指数退避、本地 HTTP Keep-Alive 与快速关停、队列 `O(1)` 切片、`State.save()` Windows 重试、`SignalReader` 忙态静默、TUI 光标零请求移动、静态菜单防空刷与日志轮转）。
- **Node SDK 测试与 CRC32 校验**（`node --test tests/sdk/flash.test.mjs` 及查表一致性脚本）：**10/10 通过**，`CRC32_TABLE_OK`。
- **C 原生网络主机测试**（`python scripts/test_network_native.py`）：**通过**。

### 2. 本地打包、安装与启动延迟实测
- `scripts/Build-Connector.ps1` 构建共享 `_internal` 产物成功，并验证 Windows 安装包构建流程通过。
- 通过 `scripts/Install-Connector.ps1 -Install` 替换旧版 `0.3.5` 客户端并启动 `0.3.8` 后台服务（保留本机 7 台已配对设备，其中 6 台离线自动重连）：
  - `rmlink --version`：`RMLink 0.3.8`（`293 ms`）；
  - `rmlink service start --json`：`{"running": true, "version": "0.3.8", "api_port": 3243}`（`1407 ms`）；
  - `rmlink status --json`：**`138 ms`**；
  - `rmlink devices --json`：**`130 ms`**（此前在同样 6 台离线设备下常阻塞 10 秒以上）。

### 3. 用户手动验证
- 用户安装体验 `0.3.8` 后，于 2026-12-10 明确回复“写入，提交，上传，发布”，确认放行记录、提交与发布。

## 原始证据

- `artifacts/build/connector/dist/`：`0.3.8` 连接器与控制台 `--onedir` 构建产物。
- `artifacts/build/installer/` / GitHub Release `v0.3.8`：Windows 安装包与 OTA 固件发布资产。

构建产物与临时文件均保留在 `artifacts/`，不纳入 Git 提交。
