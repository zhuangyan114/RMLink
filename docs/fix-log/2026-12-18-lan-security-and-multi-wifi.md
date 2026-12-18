# 局域网安全连接、多 Wi-Fi 管理、板端别名、多机授权与 OpenOCD 代理（0.4.0）

## 日期与用户确认

- 确认日期：2026-12-18。
- 用户确认：实机安装并体验 `0.4.0` 局域网客户端与探针固件后，于 2026-12-18 明确指示“修改文档，打包，提交，发布现在的驱动与固件”。
- 覆盖范围说明：已完成全量自动化测试、本机与实板局域网核心链路验收（TLS 1.2 双通道、mDNS/手动 IP 发现、USB/十色灯序按键配对、板端别名、多网络试连/回滚/超时、空闲接管、OpenOCD 本机代理协商、USB OTA 4 包窗口与以太网+2.4 GHz 路由器实网连接）；未测项见文末“未实测边界”。

## 功能需求与设计依据

此前 RMLink 无线模式仅面向单台电脑 2.4 GHz 移动热点，明文传输控制与采集流，只保存单个 Wi-Fi 配置且别名仅存在单机配置中，不适合接入实验室/团队共享局域网路由器及多台电脑协同使用。

`0.4.0` 将无线接入升级为完整的局域网方案（详细规范见 [lan-040.md](../lan-040.md)）：

1. **TLS 1.2 + 设备证书固定 + 电脑凭据授权**：每块探针首次启动在 NVS `dev_identity` 生成独立 P-256 密钥与自签名证书；TCP `3241`（控制）与 `3244`（采集）强制 TLS 1.2（`ECDHE-ECDSA-AES128-GCM-SHA256`，禁用重协商与会话票据），客户端严格校验证书 DER SHA-256 指纹并用 Windows DPAPI 封装 MAC、指纹与 32 字节随机凭据，板端仅存凭据 SHA-256 摘要（最多 8 台电脑）。
2. **USB 直授与十色灯序物理按键配对**：USB 口允许直接查询指纹与登记授权；局域网无线配对采用 `tls-unique` 通道绑定 + 承诺-揭示（Commit-Reveal）派生 10 色 WS2812 灯序，需至少完整播放一轮后由用户短按板载按键确认（长按 2 秒拒绝、60 秒超时自动取消），防止局域网内未经授权主机静默接入。
3. **多 Wi-Fi 网络管理与安全切网试连**：板端 NVS `wifi_v2` 保存最多 8 组网络与优先级（首次升级从旧 `wifi` 迁移并保留旧记录以兼容回滚）；每网最长等待 12 秒（认证失败提前换网），全失败后 `5s / 10s / 20s / 30s` 退避；无线切网、快速配置或改密先进入 60 秒试连窗口，电脑需在新网络重新认证确认，超时自动回退旧网络防止“改错失联”。
4. **板端持久化别名、多机接管与 OpenOCD 本机独占代理**：板端 NVS `alias` 保存最多 32 Unicode 字符（128 UTF-8 字节）的权威别名并随 mDNS / `RML2` 握手广播，主机仅做离线缓存；一台电脑空闲占用时其他已授权电脑可手动 `--takeover` 接管（调试/采样/烧录/OTA/切网期间禁止接管）；标准 OpenOCD 改为通过 `rmlink openocd` 在 `127.0.0.1:3241` 启动本机独占代理，免去 OpenOCD 侧直接处理 TLS 凭据。
5. **实板稳定性加固**：PSRAM 板型将 Mbed TLS 内存分配迁至外部 PSRAM（双 TLS 通道下片内仍保留 ~25 KiB 空闲）；USB OTA 发送窗口由 8 包收敛至 4 包，避免 Flash 扇区擦除阻塞导致 `WinError 121`；无 PSRAM 开发板 Windows 构建排除未使用的 `esp_lcd` 组件以绕过 IDF 5.1.2 Windows 编译器崩溃。

## 修改方案

将固件与上位机版本号统一由 `0.3.8` 升至 **`0.4.0`**，主要改动如下：

### 1. 固件端（ESP32-S3）
- **新增 `firmware/main/rmlink_lan.h` / `rmlink_lan.c`**：实现独立版本 NVS 持久化（`wifi_v2`、`alias`、`peers`）、多网络状态机与选网退避、60 秒无线切网试连与回滚、以及厂商命令 `0x80` 子码 `0x14`–`0x1B` 的分片暂存与事务提交。
- **新增 `firmware/main/rmlink_tls.h` / `rmlink_tls.c`**：实现 P-256 设备身份生成与加载、TLS 1.2 单套件服务端封装、并发握手互斥、`tls-unique` 通道绑定提取与非阻塞/精确收发接口。
- **更新 `firmware/main/rmlink_network.c` / `rmlink_stream.c` / `rmlink_ui.c`**：
  - `3241` 接入 TLS 与 `RML2` 握手协议（`I`/`P`/`A`/`T` 操作、`TAKE`/`LOST` 通知、管理租约 `0x1B`），mDNS TXT 补充 `alias, fw, proto=2, auth=1, state`；TCP 单次读写超时调整至 5 秒；
  - `3244` 采集流接入 TLS 校验同一设备证书并复用 16 字节会话票据；
  - `rmlink_ui.c` 新增十色灯序循环播放、整轮播完后短按确认、长按/忙态拒绝与确认/拒绝闪灯反馈；
  - `firmware/CMakeLists.txt`、`firmware/main/CMakeLists.txt`、`sdkconfig.rmlink.defaults`（主任务栈 12 KiB、开启 `CONFIG_MBEDTLS_SSL_RENEGOTIATION` 以保留 `peer_verify_data` 供 `tls-unique` 绑定，运行时显式禁用重协商）与 `sdkconfig.rmlink-psram.defaults`（`CONFIG_MBEDTLS_EXTERNAL_MEM_ALLOC=y`）。

### 2. 上位机连接服务、CLI、TUI 与打包脚本
- **新增 `host/rmlink_connector/secure.py` / `lan.py`**：实现 Windows DPAPI 凭据保护、TLS 1.2 证书固定与 `RML2` 握手、按键十色灯序配对、按 IP 发现、板端别名读写与首次迁移、多 Wi-Fi 配置与试连确认、已授权电脑查询/撤销/清空、空闲接管与 `127.0.0.1:3241` OpenOCD 本机独占代理。
- **更新 `service.py` / `management.py` / `broker.py` / `discovery.py` / `transport.py` / `ota.py`**：
  - 路由接入 `/v1/discover`、`/v1/pair`、`/v1/pair/{request_id}`、`/v1/devices/{id}/wifi/profiles`、`/v1/devices/{id}/peers`、`/v1/alias`、`/v1/openocd` 及 `POST /v1/connect` `takeover`；
  - 原始 `/dap` 接口拦截敏感 `0x80` 管理子码，强制走专用管理接口；
  - `ota.py` 将原生 USB 上传窗口设为 4 包（Wi-Fi 维持 8 包）。
- **更新 `cli.py` / `tui.py` / `controller.py` / `console.py` / `diagnostics.py` / `formatters.py`**：
  - CLI 新增 `devices --ip`、`openocd`、`peers list/revoke/clear`、`wifi list/add/edit/priority/switch/remove`、`connect --takeover`、`config alias --clear`；
  - TUI 升级为“Wi-Fi 网络管理”，新增多网络管理、按键配对十色提示与授权管理流程。
- **更新 `scripts/Build-Firmware.ps1` / `Build-Connector.ps1` / `build_windows_installer.py`**：支持 `-BuildTag` / `--connector-tag`，无 PSRAM 本地构建自动排除 `esp_lcd`，安装包随附 `docs/lan-040.md`。

## 涉及文件

- 固件：`firmware/CMakeLists.txt`、`firmware/main/CMakeLists.txt`、`firmware/main/rmlink_lan.h`、`firmware/main/rmlink_lan.c`、`firmware/main/rmlink_tls.h`、`firmware/main/rmlink_tls.c`、`firmware/main/rmlink_network.c`、`firmware/main/rmlink_stream.c`、`firmware/main/rmlink_ui.c`、`firmware/sdkconfig.rmlink.defaults`、`firmware/sdkconfig.rmlink-psram.defaults`。
- 上位机：`host/rmlink_connector/__init__.py`、`host/rmlink_connector/secure.py`、`host/rmlink_connector/lan.py`、`host/rmlink_connector/service.py`、`host/rmlink_connector/management.py`、`host/rmlink_connector/broker.py`、`host/rmlink_connector/discovery.py`、`host/rmlink_connector/transport.py`、`host/rmlink_connector/ota.py`、`host/rmlink_connector/diagnostics.py`、`host/rmlink_connector/cli.py`、`host/rmlink_connector/controller.py`、`host/rmlink_connector/tui.py`、`host/rmlink_connector/console.py`、`host/rmlink_connector/formatters.py`、`host/rmlink_native_usb.py`。
- 脚本与测试：`scripts/Build-Firmware.ps1`、`scripts/Build-Connector.ps1`、`scripts/build_windows_installer.py`、`scripts/rmlink_tool.py`、`scripts/verify_lan_pair.py`、`scripts/test_device_transport.py`、`scripts/test_network_native.py`、`scripts/verify_capture_transport.py`、`scripts/verify_stream_backpressure.py`、`tests/network/lan_test.c`、`tests/host/test_lan.py`、`tests/host/test_transport_selection.py`。
- 文档：`README.md`、`docs/lan-040.md`、`docs/api-v1.md`、`docs/protocol-v1.md`、`docs/terminal-client.md`、`docs/ota-upgrade.md`、`docs/current-direction.md`、`docs/orbit-rmlink-connection.md`、`docs/quickstart.md`。

## 固件与客户端构建摘要

| 项目 | 本次实测基线 |
| --- | --- |
| 实板设备 | `10bda30e5a68`（RMLink V1，ESP32-S3，八线 PSRAM，profile `7912ec692d3a985d`） |
| 版本号 | `0.4.0`（固件与上位机同步） |
| 固件构建配置 | ESP-IDF v5.1.2；`-TargetProfile -BoardProfile rmlink-v1 -TcpPacketSize 512 -ImageCachePsram -StreamIpTos 160`（SWD 执行器 core 0） |
| 局域网初验固件（`lan040b`） | BIN SHA256 `6d42bc790e5a185b4bb7a00a3df947e4e72b2e7625977a0b2b3004e0031f0c1e`；ELF SHA256 `277529d67ce93c043b576c24d7e3ccf0bea7b1ecee746fec8a7b42e4ffdd5280` |
| 合并 RSSI 后实板运行固件（`rssi040`） | BIN SHA256 `87b8bedc41fa3904289559a3683e2aa65f9cd11e487e494a9a164ed896f9cdc4`（1,037,840 B）；ELF SHA256 `a66c0c8f711b7874e3e77267f94cdbf078f721088611268f19d10a65584106ec` |
| 本机已安装客户端（`connector-rssi040`） | `rmlink.exe` SHA256 `59C25C311B2DA1D6441622DC3EB177396BBF1D5513FB9B8AFD96CA0C2F58462D`；`RMLinkConnector.exe` SHA256 `FD45F5183BB3628151CF9DCFA7104AE6A3E958D830BA1360F26DA689922B5475` |
| 正式发布资产 | 本地打包归档至 `artifacts/packages/release-0.4.0/`，正式 OTA 固件与 Windows 安装包随 GitHub Release `v0.4.0` 发布 |

## 验证步骤与结果

### 1. 自动化测试（2026-12-18 复核全绿）
- **Python 主机单元测试**（`PYTHONPATH='host;scripts' python -m unittest discover -s tests/host -q`）：**310/310 通过**（含 `tests/host/test_lan.py` 10 项局域网安全/配对/多网络/别名/接管/代理回归测试）。
- **Node SDK 测试**（`node --test tests/sdk/flash.test.mjs`）：**10/10 通过**。
- **C 原生主机测试**：
  - `scripts/test_network_native.py`：Wi-Fi 恢复与 `lan_test.c`（别名、分片、掉电、选网、回滚、授权列表）全部通过；
  - `scripts/test_ui_native.py`、`scripts/test_ota_native.py`、`scripts/test_stream_deadline_native.py`（12 场景）、`Test-Capture.ps1`、`Test-Core.ps1`（20,000 解析用例）、`Test-BufferedFlash.ps1`、`Test-SwdBits.ps1`（24,576 + 262,144 追踪）全部通过。

### 2. 构建检查
- RMLink V1 PSRAM 固件（`lan040b`、`rssi040`）与非 PSRAM 开发板配置（`firmware-core0-lan040dev`）均在 ESP-IDF v5.1.2 编译通过。
- 上位机 `--onedir` 打包与 Windows 安装器构建通过（含 `docs/lan-040.md` 随包分发）。

### 3. 实板验收（探针 `10bda30e5a68`，未操作目标 STM32）
- **2026-12-15 局域网核心验收**（电脑以太网 + 探针 2.4 GHz 路由器，详见 `artifacts/hardware/lan040-10bda30e5a68/README.md`）：
  - `0.3.7 → 0.4.0` USB OTA 升级与重启核对 ELF 摘要通过，原 Wi-Fi 保留，USB 登记授权与板端别名“烧饼上板-RMLink”持久化有效；
  - 全新配置 1.516 s mDNS 发现、手动 IP 查询、USB→Wi-Fi 切换（465 ms，512 B）、会话内刷新与 OpenOCD 本机代理协商关闭通过；
  - `3241`/`3244` 双路 TLS 1.2 同时建立并拒绝未签发票据；连续 100 次认证协商全部成功（均值 344.9 ms、最大 497.5 ms），断连静置后片内空闲 45,380 B、PSRAM 空闲 8,347,892 B；
  - 租约占用拒绝接管、空闲手动接管并暂停原服务自动连接、以及恢复连接通过；
  - 无线切网试连确认（5.55 s）、不可达备网回滚（14.41 s）与未确认 60 s 超时回滚（60.26 s 取消 / 61.80 s 原网恢复）通过；
  - 无线按键配对取消、超时清理与用户短按确认（第 6.0 s 通过，mDNS 切至 `pairing`）通过。
- **2026-12-17 路由器 DHCP 与无 USB 实网验证**（详见 `artifacts/logs/lan-20261217-5a68/network.md`）：
  - 解决本机以太网与探针地址冲突后改为 DHCP，拔掉 USB 仅走路由器局域网通过 mDNS 发现并完成认证通信。

### 4. 用户手动验证与未实测边界
- **用户确认**：用户安装使用 `0.4.0` 客户端与探针固件后，于 2026-12-18 明确指示更新文档、打包、提交并发布。
- **未实测边界（如实保留）**：长按 2 秒拒绝配对、另一台独立电脑首次授权与撤销、多台探针同时在线、电脑经 2.4/5 GHz 无线互通、路由器重启换址、连续物理断电、无线错误密码/异网试连、无线 OTA、实际 OpenOCD/Orbit 连接目标 STM32 烧录与长时采样对比，以及安装后自启与重启电脑验收尚未单独执行。

## 原始证据

- `artifacts/hardware/lan040-10bda30e5a68/`：2026-12-15 实板局域网验收全套快照与日志。
- `artifacts/logs/lan-20261217-5a68/`：2026-12-17 路由器局域网 DHCP 与无 USB 连接验证记录。
- `artifacts/lan040b-tests311.log`、`artifacts/lan040b-tests313.log`、`artifacts/lan040b-native.log`、`artifacts/lan040-dev-final.log`：自动化测试与多配置构建日志。
- `artifacts/packages/release-0.4.0/` 与 GitHub Release `v0.4.0`：正式安装包与 OTA 固件资产。
