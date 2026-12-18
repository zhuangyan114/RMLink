# 采样流带内 Wi-Fi RSSI 上报（RMW3/RMW4 与 RMR1，0.4.0）

## 日期与用户确认

- 确认日期：2026-12-18。
- 用户确认：实机更新并验证 `0.4.0` 固件与客户端后，于 2026-12-18 明确指示“修改文档，打包，提交，发布现在的驱动与固件”。
- 覆盖范围说明：已完成全量自动化单元测试、C 编码器/流解包跨端测试、`0.4.0` 实板 OTA 升级、`RMW4` / `RMW3` / `RMS3` 实板空载 TLS 采集流协商验收及 TUI 回放核对；本次实板流测试未连接目标 STM32 执行真实高频采样并发对照。

## 需求背景与设计依据

`0.3.8` 为避免调试占用期间抢占控制通路，暂停了 `SignalReader` 在活动调试会话下的 `0x80/04` 周期轮询，结果用户在调试或监控界面下无法持续看到探针 Wi-Fi 信号强度。

为了在不新增控制面往返、不抢占 SWD 执行器的前提下持续展示无线信号质量，`0.4.0` 采用**采集流带内信号上报**方案：

- **能力位协商（与版本号解耦）**：采集能力 `0x81/0` 新增 `bit13`（`8192`），仅在启用 Wi-Fi 的固件上置位。客户端在双方支持时使用 `RMW3` / `RMW4` 绑定 TCP `3244` 采集流（替代原有 `RMS3` / `RMS4`），保留原有分组打包、XOR/零游程压缩与 `RMS4` 实时发送截止策略。
- **独立 5 字节带内记录 `RMR1`**：固件在完整采样组之间（约每秒一次，暂停采样或 RTT 静默时也可单独发送）插入 5 字节记录 `RMR1` + `int8`（有效范围 `-127..-1` dBm，`0` 表示当前无法读取）。未协商 `RMW3`/`RMW4` 的旧连接完全保持原线格式。
- **解耦公开数据流**：连接服务在 `CompactFrameDecoder` 解码时即剥离 `RMR1`：计入被动接收字节，但**不进入** `RML1` 公开帧、游标、RMLR 录制文件或 Timeline 活跃进展计时（不会误触发或掩盖 `Realtime capture stalled`）；只刷新被动缓存供 `GET /v1/devices/{id}/metrics` 返回 `rssi_dbm`（无效值、断流、切换会话或超过 3 秒无更新返回 `null`）。

## 修改方案

### 1. 固件端
- **`firmware/components/debug_probe/rmlink_capture.c`**：在 `CONFIG_RMLINK_WIFI_ENABLED` 下为 `0x81/0` 能力位补充 `| 8192`（`RMW3`/`RMW4`）。
- **`firmware/main/rmlink_stream_codec.h` / `rmlink_stream_codec.c`**：新增 `RMLINK_RSSI_SIZE`（5）与 `rmlink_stream_encode_rssi()`，将无效读数归零为 `0`。
- **`firmware/main/rmlink_stream.c`**：识别 `RMW3`/`RMW4` 绑定头；在流主循环中约每 1 秒通过 `esp_wifi_sta_get_ap_info()` 读取当前 RSSI 并按完整组边界附带或单独发送 `RMR1` 记录，不侵入 `rmlink_capture_take()` 采样缓冲。

### 2. 上位机端
- **`host/rmlink_connector/capture_protocol.py`**：`CompactFrameDecoder` 新增可选 `on_rssi` 回调，在任意字节分片边界识别 5 字节 `RMR1`（仅在协商 `RMW3`/`RMW4` 时允许，旧流收到则报错）。
- **`host/rmlink_connector/subscriptions.py` / `telemetry.py`**：支持依据 `bit13` 协商 `RMW3`/`RMW4`，在流内解码回调更新被动 RSSI 缓存（带 3 秒过期及会话/断流清空），并通过 `GET /v1/devices/{id}/metrics` 暴露 `rssi_dbm`。
- **`host/rmlink_connector/tui.py` / `controller.py`**：`SignalReader.sample(device, metrics)` 在 Wi-Fi 调试占用期间仅读取被动 `metrics['rssi_dbm']` 而不发 `0x80/04`；在 USB、无采集流、对端不支持、读数无效或超 3 秒未刷新时显示 `--`。

## 涉及文件

- 固件：`firmware/components/debug_probe/rmlink_capture.c`、`firmware/main/rmlink_stream.c`、`firmware/main/rmlink_stream_codec.h`、`firmware/main/rmlink_stream_codec.c`。
- 上位机：`host/rmlink_connector/capture_protocol.py`、`host/rmlink_connector/subscriptions.py`、`host/rmlink_connector/telemetry.py`、`host/rmlink_connector/tui.py`、`host/rmlink_connector/controller.py`。
- 测试与文档：`tests/capture/stream_codec_peer.c`、`tests/host/test_compact_stream.py`、`tests/host/test_capture_service.py`、`tests/host/test_terminal_client.py`、`docs/api-v1.md`、`docs/terminal-client.md`、`docs/lan-040.md`。

## 固件与客户端构建摘要

| 项目 | 本次结果 |
| --- | --- |
| 实板设备 | `10bda30e5a68`（RMLink V1，ESP32-S3，八线 PSRAM，profile `7912ec692d3a985d`） |
| 版本号 | `0.4.0` |
| 固件构建配置 | ESP-IDF v5.1.2；`-TargetProfile -BoardProfile rmlink-v1 -TcpPacketSize 512 -ImageCachePsram -StreamIpTos 160`（BuildTag `rssi040`） |
| 实板固件 BIN SHA256 | `87b8bedc41fa3904289559a3683e2aa65f9cd11e487e494a9a164ed896f9cdc4`（1,037,840 B） |
| 实板固件 ELF SHA256 | `a66c0c8f711b7874e3e77267f94cdbf078f721088611268f19d10a65584106ec` |
| 本机客户端（`connector-rssi040`） | `rmlink.exe` SHA256 `59C25C311B2DA1D6441622DC3EB177396BBF1D5513FB9B8AFD96CA0C2F58462D`；`RMLinkConnector.exe` SHA256 `FD45F5183BB3628151CF9DCFA7104AE6A3E958D830BA1360F26DA689922B5475` |

## 验证步骤与结果

### 1. 自动化测试（2026-12-18 复核全绿）
- **Python 主机单元测试**：**310/310 通过**，含新增 4 项回归用例：
  - `test_compact_stream.py`：任意分片边界分离 `RMR1` 与 `RMC2`/`RMC3` 帧，及 C 编码器实编 `RMR1` 与原始采样帧一致性核对；
  - `test_capture_service.py`：验证带内 RSSI 仅更新被动 `metrics`，不推进采集游标/帧数/录制或伪造 Timeline 进展；
  - `test_terminal_client.py`：验证 Wi-Fi 忙态下仅读取当前流缓存并失效旧空闲读数。
- **C 原生与 Node SDK 测试**：`Test-Capture.ps1`、`test_stream_deadline_native.py`、`test_network_native.py` 与 10 项 Node SDK 测试全部通过。

### 2. 实板验收（2026-12-15，探针 `10bda30e5a68`）
- OTA 升级至 `rssi040` 固件并重启确认：`slot=17`（`ota_1`）、`boot_state=2`（`VALID`）、`boot_confirmed`，运行 ELF SHA256 与镜像完全一致（`artifacts/logs/rssi040/ota.json`、`after.json`）。
- 实板 TLS 采集流协商验证（空载流，未连接目标 MCU，`capture_features=0x3fff`，详见 `artifacts/logs/rssi040/probe-stream.json`）：
  - `RMW4`：4.03 s 内按约 1 s 间隔收到 5 条带内 RSSI（`-17, -20, -17, -18, -19` dBm）；
  - `RMW3`：2.02 s 内收到 3 条带内 RSSI（`-20, -16, -16` dBm）；
  - `RMS3`：1.5 s 内收到 0 条 `RMR1`，确认旧协议完全兼容不受影响。
- TUI 首页与实时监控界面回放确认同步显示上述 dBm 读数并在断流/超时后回落 `--`（`artifacts/logs/rssi040/ui-replay.json`）。

### 3. 用户手动验证与未实测边界
- **用户确认**：2026-12-18 用户确认更新文档、打包、提交并发布 `0.4.0` 驱动与固件。
- **未实测边界**：尚未在连接真实 STM32 目标执行满载高频 Timeline + Watch + RTT 采样并发时做长时 RSSI 与采样吞吐对比。

## 原始证据

- `artifacts/logs/rssi040/`：固件与客户端构建日志、镜像检查（`image.json`）、OTA 升级确认（`ota.json` / `after.json`）、实板 `RMW4`/`RMW3`/`RMS3` 流测试（`probe-stream.json`）及界面回放记录（`ui-replay.json`）。
