# RMLink Web 控制台、无黑框启动器与增量流水烧录（0.5.0）

## 日期与用户确认

- 确认日期：2026-12-23。
- 用户确认：实机安装体验 `0.5.0` Web 控制台与实板联调（含热点一键配网、批量设备管理、吞吐图表与信号读数核对）后，于 2026-12-23 明确确认彻底清理旧 TUI 交互界面，并将工作区中已有增量/流水烧录与 USB 传输改动一并打包为 `0.5.0` 正式版本提交并发布。
- 覆盖范围说明：已完成自动化单测（Python 主机 297 项、Node SDK 10 项、C 缓存/流水/增量烧录模型全部通过）、JS 语法检查、RMLink V1 `0.5.0` OTA 固件与 Windows 正式安装包构建、隔离打包态冒烟，以及探针 `b81f3fc30470`（`rmlink-二号机`，运行 `0.4.0` 固件）上的 Web 控制台端到端与用户手动验收；`0.5.0` 增量/流水烧录新固件的实板刷写与目标 STM32 烧录验收见文末“未实测边界”。

## 功能需求与设计依据

1. **以本地 Web 控制台替代复杂 TUI 交互**：旧终端菜单层级较多、对新手不友好。`0.5.0` 新增完全离线可用的本地 Web 控制台（融合 QDrive Noir 深色与 JetKVM Crisp 浅色双主题与原生同步过渡动效），覆盖设备切换/批量清理、USB 一键配对与无线十色灯序配对、2.4 GHz Windows 移动热点一键配网、多 Wi-Fi 优先级管理与 60 秒试连提示、Orbit `launch.json` 与 OpenOCD 代理、实时吞吐/订阅/板端健康监控、固件在线/离线 OTA、客户端更新与服务诊断日志，并彻底移除旧 `tui.py` / `console.py` / `console_input.py`，保留全部纯 CLI 子命令与 `--json` 接口。
2. **严格同源安全边界与热点密码不落地**：原有 `/v1/*` 接口维持 `Origin` 禁用 + Bearer Token 策略且不暴露给浏览器；Web 控制台改用一次性 60 秒 `POST /v1/web/ticket` 换取 `HttpOnly; SameSite=Strict` 会话 Cookie，`/web/api/*` 强制校验 `Host`（防 DNS 重绑定）、`Origin`/`Sec-Fetch-Site` 同源、会话 Cookie 与 `X-RMLink-CSRF`，不暴露 `/v1/sessions/*` 原始目标控制路由；Windows 2.4 GHz 移动热点一键配网由后端通过 WinRT 在内存中直接读取并下发探针，密码不进入网页、磁盘或日志。
3. **无黑框启动与桌面快捷方式体验**：新增 GUI 子系统启动器 `RMLinkConsole.exe`（`console=False`，与 `rmlink.exe`/`RMLinkConnector.exe` 共享 `_internal` 目录），桌面图标（安装向导改为默认勾选）、开始菜单及安装完成启动均指向它，彻底消除黑框闪屏并在异常时弹出原生 Windows 中文错误提示框；同时配备 7 档尺寸 `rmlink.ico` 图标，并在 `web.py` 打包态重启服务时正确处理 `SetDllDirectoryW`。
4. **设备列表批量清理与离线幽灵项修复**：原 `/v1/unpair` 未清理不在 `lan.seen` 中的离线设备内存项，导致删除离线旧机后条目残留至重启服务。本次同步修复 `/v1/unpair` 离线清理与 OTA/配对期锁定，并在 `/web/api/devices/batch-unpair` 与弹窗「管理模式」中提供「选离线」「全选」、占用锁定及二次确认。
5. **合并工作区增量/流水烧录与 USB 传输改动**：按用户确认一并纳入工作区中已有的物理扇区增量比对烧录（`EXPECT_SECTOR`/`START_COMPARE`/`PLAN`）、可选扇区流水烧录（`START_PIPELINE`/`SEAL_SECTOR`）与 `usb_transport.py` 关闭/选路加固改动，并同步将固件 `PROJECT_VER` 升至 `0.5.0` 以保持 GitHub Release 的客户端与 OTA 固件清单版本一致。

## 修改方案

### 1. Web 控制台后端、无黑框启动器与 CLI 精简
- **新增 `host/rmlink_connector/web.py` / `hotspot.py`**：实现本地 Web 会话与静态资源托管、全部 `/web/api/*` 路由（含 `POST /web/api/devices/batch-unpair`、`POST /web/api/devices/{id}/wifi/hotspot`、GitHub OTA 任务、诊断/日志/自启/安全重启与 Wi-Fi 断开码中文说明），以及基于 Windows PowerShell 5.1 WinRT 的内存直传热点读取。
- **新增 `host/rmlink_connector/web_assets/{index.html,styles.css,motion.js,app.js}`**：零外部依赖前端，支持双主题同步过渡、多设备切换与批量管理模式、动态 Y 轴测宽的 60 秒 RX/TX Canvas 吞吐图、带 TTL 刷新的 RSSI 展示、浏览器端本地 `.bin` 校验与分片上传，以及左下角「点个 Star」与「使用教程」外链卡片。
- **新增 `host/console_entry.py` 与 `host/distribution/rmlink.ico`**：实现无控制台窗口的 `RMLinkConsole.exe` 入口与 7 档尺寸应用图标。
- **更新 `service.py` / `management.py` / `controller.py` / `cli.py` / `formatters.py` / `__init__.py`**：
  - 接入 `WebConsole` 与 `/v1/web/ticket`；修复 `/v1/unpair` 对非活跃发现离线设备的内存/错误残留清理并补齐 OTA/配对期保护；
  - 彻底删除 `tui.py`、`console.py`、`console_input.py` 及 `rmlink tui` / `--preview`，将 `safe_text()` / `rate()` 收拢至 `formatters.py`，在 `cli.py` 中保留全部纯 CLI 子命令（无参数交互运行直接打开 Web 控制台）；
  - 版本号升至 `0.5.0`。

### 2. 打包配置、安装器与文档
- **更新 `scripts/Build-Connector.ps1` / `build_windows_installer.py` / `build_development_package.py`**：打包 `RMLinkConsole.exe`（`console=False`）、嵌入 `rmlink.ico`、打入 `rmlink_web_assets` 并强校验完整性、随包附带 `docs/user-guide.md`。
- **更新 `host/distribution/{RMLink.iss,Manage-Installation.ps1,Install.ps1,Hotspot.ps1,README.md}`**：桌面快捷方式默认勾选，桌面/开始菜单/安装完成自启改指 `RMLinkConsole.exe`，进程检测覆盖 `RMLinkConsole`，`Hotspot.ps1` 增加非涉密 `ssid` 输出。
- **新增 `docs/user-guide.md`，更新 `README.md` / `docs/windows-installer.md` / `.gitignore`**：补齐 0.5.0 Web 控制台新手上手教程，将 `/外壳/` 加入 `.gitignore`。

### 3. 随 0.5.0 同步合并的增量/流水烧录与 USB 传输改动
- **固件**：`firmware/CMakeLists.txt` 升至 `0.5.0`；`firmware/components/debug_probe/{include/rmlink_flash.h,rmlink_flash.c,swd.c}` 实现扇区摘要比对与流水烧录状态机扩展。
- **上位机与文档/测试**：`host/rmlink_connector/{flash.py,usb_transport.py}`、`docs/buffered-flash-protocol.md`、`tests/flash/{flash_test.c,target_pack_test.c}`、`tests/host/{test_buffered_flash.py,test_transport_selection.py,test_transport_shutdown.py}`。

## 涉及文件

- 上位机新增：`host/console_entry.py`、`host/rmlink_connector/hotspot.py`、`host/rmlink_connector/web.py`、`host/rmlink_connector/web_assets/{index.html,styles.css,motion.js,app.js}`、`host/distribution/rmlink.ico`。
- 上位机修改：`host/rmlink_connector/{__init__.py,cli.py,controller.py,flash.py,formatters.py,management.py,service.py,usb_transport.py}`、`host/distribution/{Hotspot.ps1,Install.ps1,Manage-Installation.ps1,README.md,RMLink.iss}`。
- 上位机删除：`host/rmlink_connector/{tui.py,console.py,console_input.py}`、`tests/host/test_console_mouse.py`。
- 固件修改：`firmware/CMakeLists.txt`、`firmware/components/debug_probe/{include/rmlink_flash.h,rmlink_flash.c,swd.c}`。
- 脚本与测试：`scripts/{Build-Connector.ps1,build_development_package.py,build_windows_installer.py}`、`tests/flash/{flash_test.c,target_pack_test.c}`、`tests/host/{test_web_console.py,test_management.py,test_buffered_flash.py,test_installer_update.py,test_ota_ui.py,test_responsiveness_and_recovery.py,test_terminal_client.py,test_transport_selection.py,test_transport_shutdown.py}`。
- 文档与配置：`.gitignore`、`README.md`、`docs/user-guide.md`、`docs/windows-installer.md`、`docs/buffered-flash-protocol.md`、`docs/fix-log/2026-12-23-web-console-and-release-050.md`、`docs/fix-log/README.md`。

## 固件与客户端构建摘要

| 项目 | 0.5.0 正式构建摘要 |
| --- | --- |
| 版本号 | `0.5.0`（Windows 客户端与 ESP32-S3 固件同步） |
| 实板 Web 控制台验收设备 | `b81f3fc30470`（`rmlink-二号机`，运行 `0.4.0` 固件，USB + Windows 2.4 GHz 热点 `192.168.137.103`） |
| 固件构建配置 | ESP-IDF v5.1.2；`-TargetProfile -BoardProfile rmlink-v1 -TcpPacketSize 512 -ImageCachePsram -StreamIpTos 160`（profile `7912ec692d3a985d`） |
| `rmlink-0.5.0-7912ec692d3a985d.bin` | 大小 `1,039,808 B`；BIN SHA256 `e8f534aaa5c475e598bc0fe30a5b55cd28de617971dd49fb3038d57916496197`；ELF SHA256 `7c3e08c6445b44e3513eb8147d971852092069c423f909c4dbddbd9612c7356b` |
| 正式发布归档 | `artifacts/packages/release-0.5.0/`（含未签名正式安装器 `RMLink-0.5.0-windows-x64-setup-unsigned.exe`、`.sha256`、`.json`、OTA 固件 `.bin`/`.sha256` 与 `rmlink-ota-manifest.json`）及 GitHub Release `v0.5.0` |

## 验证步骤与结果

### 1. 自动化测试（2026-12-23 清理后全绿）
- **前端 JS 语法检查**：`node --check host/rmlink_connector/web_assets/app.js` 与 `motion.js` 通过。
- **Python 主机单元测试**（`PYTHONPATH='host;scripts' python -m unittest discover -s tests/host -q`）：**297 / 297 通过**（含 `test_web_console.py` 11 项安全边界/热点直传/批量移除/无黑框启动器用例，以及 `test_management.py` 离线解绑与 OTA/配对锁用例）。
- **Node SDK 测试**（`node --test tests/sdk/flash.test.mjs`）：**10 / 10 通过**。
- **C 原生烧录测试**（`.\scripts\Test-BufferedFlash.ps1`）：流水烧录、扇区摘要比对、缓存烧录模型、共享目标算法包与 Flash 端口测试全部通过。

### 2. 构建与打包态验证
- **RMLink V1 `0.5.0` 固件编译与打包**：ESP-IDF v5.1.2 编译通过，生成回滚启用的 `rmlink-0.5.0-7912ec692d3a985d.bin` 与 `rmlink-ota-manifest.json`；算法头文件一致性 `git diff --exit-code -- host/algorithms/targets.json firmware/components/debug_probe/*.inc` 通过。
- **Windows 客户端与安装器构建**：验证 `RMLinkConsole.exe` 为 `WINDOWS_GUI` 子系统（无黑框）并嵌入 7 档图标，`rmlink.exe --version` 输出 `RMLink 0.5.0`、`--help` 无残留 `tui` 入口，`_internal/rmlink_web_assets/` 资源与源码一致；在隔离临时状态目录与随机端口上完成 `RMLinkConsole.exe` 冷/热启动、`rmlink.exe web` 一次性登录、Cookie 鉴权、防重放 401、`/web/api/status` 与静态资源 200 冒烟验证。

### 3. 实板与界面验收
- 在真实 USB 探针 `b81f3fc30470`（`rmlink-二号机`，fw `0.4.0`）与真实 Windows 2.4 GHz 热点上通过浏览器端到端验证了热点一键配网、深浅双主题切换、多设备弹窗、OpenOCD 代理启停与调试占用锁定、实时吞吐与板端健康快照、Flash 别名读写还原、USB ↔ Wi-Fi 通道切换、固件信息与离线 `.bin` 校验及服务诊断日志（全程无 JS 报错）。
- 在隔离模拟环境下通过浏览器实测验证了设备列表批量移除（「管理 → 选离线 → 确认弹窗 → 取消保留勾选 → 确认移除」）及左下角「点个 Star」「使用教程」双主题布局。

### 4. 用户手动验证与未实测边界
- **用户手动验证**：用户实机运行 Web 控制台并完成安装体验，反馈修复了监控曲线 Y 轴左侧裁剪，验收确认了批量移除、左下角外链、无黑框启动器与旧 TUI 清理方案，指示打包正式 `0.5.0` 安装包并提交发布。
- **未实测边界（如实保留）**：`0.5.0` 固件中新增的按扇区增量比对与流水烧录链路尚未在真实 STM32 目标板上单独做实机 OTA 刷写与烧录对比验收；干净无开发环境新电脑上的首次安装向导点击、以及商业代码签名流程尚未单独实测。

## 原始证据

- `artifacts/packages/release-0.5.0/`：正式 Windows 安装包、SHA256、文件清单、RMLink V1 `0.5.0` OTA 固件及 `rmlink-ota-manifest.json`。
- `artifacts/build/firmware-target-rmlink-v1-tcp512-core0-psram-video/`：ESP-IDF v5.1.2 `0.5.0` 固件编译产物。
- GitHub Release `v0.5.0`：正式发布页面与校验资产。
