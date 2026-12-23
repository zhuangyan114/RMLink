# RMLink

基于 ESP32-S3 的 USB / Wi-Fi CMSIS-DAP 调试器，配合 Windows 控制台和后台连接服务使用。除了标准有线、无线（OpenOCD TCP）烧录和调试，搭配 [Orbit](https://github.com/zhuangyan114/Orbit) 还能直接在探针端完成高频变量采样（Watch / Timeline / RTT）和整包缓存烧录。

## 功能特点

- **有线与无线双模**：原生 USB 口走标准 CMSIS-DAP 与独立 Bulk 连续采样；无线可接入 2.4 GHz 路由器或电脑热点，电脑可以用网线或 Wi-Fi 接入同一局域网，支持最多 8 组 Wi-Fi 优先级保存与切网试连回滚。
- **局域网安全连接与多机授权**：0.4.0 起无线控制（3241）与采集流（3244）均走 TLS 1.2 + 每板唯一 P-256 证书校验与电脑凭据授权，支持十色灯序按键配对、板端设备别名、最多 8 台电脑登记管理、空闲手动接管及 `rmlink openocd` 本机独占代理。
- **免额外内核驱动**：有线直接使用 Windows 自带 WinUSB，无线走 TCP 端口，不再依赖虚拟 USB 内核驱动，也不需要改动系统安全启动或测试模式。
- **板端订阅与缓存烧录**：支持板端定时读取变量和指针链、调试采样期间带内无线信号强度（RSSI）上报，以及先整包上传到 ESP32 再由探针自主擦写校验的快速烧录。
- **支持芯片**：内置算法包覆盖 `STM32F103C8`、`STM32F407VE`、`STM32F407IG`、`STM32H723VG`（其他标准调试可通过 OpenOCD TCP 使用）。
- **OTA 在线升级**：支持从 GitHub Release 或本地 `.bin` 文件直接通过 USB / Wi-Fi 升级探针固件，带双分区和启动失败回滚保护。

## 安装与使用（Windows）

### 1. 安装客户端

到 [GitHub Releases](https://github.com/zhuangyan114/RMLink/releases/latest) 下载最新的 Windows 安装包（版本需与探针功能匹配），双击安装即可。

- 默认安装到当前用户的 `%USERPROFILE%\.rmlink\app`，不需要管理员权限，也不需要预先安装 Python 或 ESP-IDF。
- 安装包目前未做商业代码签名（文件名带 `unsigned`），下载或首次打开时 Windows SmartScreen 可能会弹窗提示，确认放行即可。

### 2. 硬件接线

以 **RMLink V1** 硬件为例，板载 10 Pin 调试接口定义如下：

| P1 针脚 | 信号 | ESP32-S3 GPIO | 说明 |
| :---: | --- | :---: | --- |
| 1 | GND | GND | 务必与目标板共地 |
| 2 | SWCLK / TCK | GPIO18 | 串联 33 Ω |
| 3 | 3.3 V | 3V3 | 电源脚 |
| 4 | SWDIO / TMS | GPIO17 | 串联 33 Ω |
| 5 | TDO / SWO | GPIO7 | 串联 0 Ω |
| 6 | TDI | GPIO8 | 串联 33 Ω |
| 7 | UART RX | GPIO5 | 串联 0 Ω |
| 8 | NRST | GPIO6 | 串联 100 Ω（未接时用软件复位） |
| 9 | UART TX | GPIO4 | 串联 33 Ω |
| 10 | USB VBUS | 电源网络 | 5 V 输入网络 |

> [!CAUTION]
> 目标 SWD 为 **3.3 V** 电平，切勿将 5 V 接到 SWDIO / SWCLK / NRST 引脚。

板上其他接口：
- **原生 USB 口**（GPIO19 / GPIO20）：日常有线调试、初次 USB 配网与高速 USB 采集请插这个口。
- **串口下载口**（CH343）：用于查看底层串口日志或救砖烧录 bootloader。
- **按键与状态灯**：WS2812 状态灯接 GPIO1，用户按键接 GPIO2（平时长按两秒开关 Wi-Fi，等待配对时核对灯序并短按确认）。
- *注：早期 ESP32-S3 普通开发板测试配置使用 GPIO4（SWDIO）、GPIO5（SWCLK）、GPIO6（NRST）。*

### 3. 配对与 Wi-Fi 配网

安装完成后，双击桌面或开始菜单中的 **RMLink** 图标，或在终端直接输入 `rmlink`，即可在默认浏览器中打开 **RMLink Web 控制台**。完整流程与排查说明见 **[RMLink 使用教程](docs/user-guide.md)**。

首次使用建议先插上原生 USB 线：

1. 点击 **扫描设备** 并选中 USB 探针，点击 **USB 一键配对**（0.4.0+ 固件会将电脑授权与设备别名保存到探针 Flash）。
2. 在 **Wi-Fi 配置** 标签页中点击 **一键配置此热点**（自动安全读取当前开启的 2.4 GHz Windows 移动热点）或手动输入 2.4 GHz 网络信息。确认探针获取 IP 后即可拔线独立供电使用。
3. 另一台电脑接入同一局域网后，在设备下拉框点击 **扫描设备**（或 **按 IP 添加**）发起无线安全配对：核对网页与探针的十色灯序后短按确认，长按拒绝。

详见 [使用教程](docs/user-guide.md) 与 [局域网、多网络、设备别名与授权](docs/lan-040.md)。0.4.0 之前的设备仍支持旧版无线协议，升级到安全固件后须重新登记电脑。

### 4. 开始调试

#### 搭配 Orbit 使用

在项目的 `launch.json` 中把 `probe` 设为 `"rmlink"` 即可接入增强后端（含板端缓存烧录和 Watch / Timeline / RTT 订阅）：

```json
{
  "name": "Orbit RMLink",
  "type": "orbit",
  "request": "launch",
  "probe": "rmlink",
  "device": "STM32H723VG",
  "interface": "SWD",
  "speedKHz": 4000,
  "program": "${workspaceFolder}/build/Debug/app.elf",
  "flashBeforeDebug": true,
  "runToEntryPoint": "main"
}
```

- 只有一台在线且已配对的 RMLink 时可以省略 `rmlinkDeviceId`；多台设备共存时建议填上设备 MAC（可在 `rmlink devices` 里查看）。
- 详细配置与常见问题见 [Orbit 专用连接说明](docs/orbit-rmlink-connection.md)。

#### 搭配标准 OpenOCD（无线 TCP）使用

0.4.0 起，先结束正在使用目标的调试会话，再用本机代理连接已授权的设备。

```powershell
rmlink openocd --device <设备编号>
```

在 OpenOCD 配置中指定 TCP 后端和板端默认端口 **3241**（注意需使用包含 `cmsis-dap backend tcp` 的较新 OpenOCD 构建）：

```tcl
adapter driver cmsis-dap
cmsis-dap backend tcp
cmsis-dap tcp host 127.0.0.1
cmsis-dap tcp port 3241
```

OpenOCD 断开后，代理自动释放设备。

## 常用 CLI 命令

除了交互式界面，`rmlink` 也提供纯命令行子命令（均支持 `--json`）：

```powershell
rmlink devices                          # 查看已发现与已配对设备（可加 --ip 指定局域网地址）
rmlink pair <设备ID>                    # 配对设备（USB 直接授权；无线核对十色灯序短按确认）
rmlink wifi configure --ssid "网络名称" # 首次配网通过 USB，之后可无线管理
rmlink wifi list                        # 查看已保存网络和优先级
rmlink peers list                       # 查看当前设备已授权电脑列表
rmlink connect --takeover               # 手动接管空闲探针
rmlink connect --transport wifi         # 恢复连接并切到 Wi-Fi 优先
rmlink disconnect                       # 断开服务占用（保留配对）
rmlink openocd --device <设备ID>        # 启动本机独占 OpenOCD 代理（127.0.0.1:3241）
rmlink firmware status                  # 查看当前固件版本与 OTA 状态
rmlink firmware update --latest --yes   # 从 GitHub 拉取并升级最新正式固件
rmlink update install --yes             # 从 GitHub 在线更新 Windows 客户端
rmlink doctor                           # 诊断连接服务、网络与设备状态
```

> 0.3.0 之前的老固件还没有 OTA 分区表，首次升级需要按 [OTA 升级说明](docs/ota-upgrade.md) 通过串口迁移一次引导程序和分区表；0.3.0 及以上版本可直接在终端内在线升级。

---

## 仓库结构与源码构建

如果你需要修改固件或自行打包安装器，下面是仓库的主要目录：

| 目录 | 说明 |
| --- | --- |
| `firmware/` | 基于 ESP-IDF（`esp-usb-bridge`）的 ESP32-S3 固件源码 |
| `host/` | Windows 连接服务、`rmlink` 控制台、目标 Flash 算法包与公开 SDK |
| `scripts/` | 固件编译、串口迁移、Windows 安装器打包与测试验证脚本 |
| `tests/` | 主机单元测试、C 原生状态机模型与 STM32 测试程序 |
| `docs/` | 协议规范、API 文档、硬件记录与修复日志 |
| `reference/` | 上游参考仓库（本地对照用，不随代码提交） |

### 自行构建

构建固件需要本机 ESP-IDF v5.1.2 环境；构建 Windows 安装器需要 Python 构建环境、Arm GNU 工具链及 Inno Setup 6.7.3+。

```powershell
# 编译 RMLink V1 固件
.\scripts\Build-Firmware.ps1 -TargetProfile -BoardProfile rmlink-v1 -TcpPacketSize 512 -ImageCachePsram -StreamIpTos 160

# 打包 Windows 安装器（输出到 artifacts/packages/）
.\scripts\Build-Installer.ps1
```

### 更多开发文档

- **协议与接口**：[局域网与安全配对（0.4.0）](docs/lan-040.md) · [API v1 与公开 SDK](docs/api-v1.md) · [开发协议 v1](docs/protocol-v1.md) · [统一目标算法包](docs/shared-target-package.md) · [订阅采集设计](docs/subscription-design.md)
- **运维与打包**：[终端客户端详述](docs/terminal-client.md) · [Windows 安装器构建与签名](docs/windows-installer.md) · [OTA 升级机制](docs/ota-upgrade.md)
- **工程与记录**：[当前项目方向](docs/current-direction.md) · [RMLink V1 接线与验证](docs/rmlink-v1-bringup.md) · [修复与功能记录](docs/fix-log/README.md) · [仓库协作与参考说明](docs/git-management.md)
