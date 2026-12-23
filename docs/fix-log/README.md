# 修复与功能记录

这里按时间倒序记录每次修完 Bug 或加完新功能、并经你手动实测确认后的完整信息，方便日后回溯或对照。

## 记录约定

- **确认后才写正式条目**：必须等你明确确认“手动验证通过”之后，才写入本目录。每件事单独建一个 `YYYY-MM-DD-简短主题.md` 文件（日期用确认当天的日期），并在下方列表最顶部加一条入口。
- **写清楚来龙去脉**：包含确认日期与原话、遇到的问题或需求、根因或设计思路、改动方案与涉及文件。
- **固件改了就记摘要**：如果动了固件，写明设备 ID、芯片型号、版本号、构建配置和镜像/ELF SHA256，方便区分同版本号下的不同编译结果。
- **测试和实测分开写**：自动化单测、本机编译、实板检查和你的手动实测分开写清楚，测到哪一步就写到哪一步，没测过的项目不混写进去。
- **原始证据放 `artifacts/`**：日志、截图、数据包和备份只留在本地 `artifacts/` 目录，正文里标注路径，不进 Git。

## 修改记录

- 2026-12-23 · 功能 · [RMLink Web 控制台、无黑框启动器与增量流水烧录（0.5.0）](2026-12-23-web-console-and-release-050.md)

- 2026-12-18 · 功能 · [采样流带内 Wi-Fi RSSI 上报（RMW3/RMW4 与 RMR1，0.4.0）](2026-12-18-inband-wifi-rssi.md)

- 2026-12-18 · 功能 · [局域网安全连接、多 Wi-Fi 管理、板端别名、多机授权与 OpenOCD 代理（0.4.0）](2026-12-18-lan-security-and-multi-wifi.md)

- 2026-12-10 · 优化 · [优化客户端连接可靠性、并发解耦与交互响应速度（0.3.8）](2026-12-10-client-responsiveness-and-connection.md)

- 2026-11-22 · Bug · [支持 `write_memory` 按 8/16/32 位 MEM-AP 宽度写入以修复 Watch 亚字变量写入失败（上位机 0.3.6）](2026-11-22-subword-write-memory.md)

- 2026-11-22 · Bug · [修复高负载采样下 mDNS 饥饿耗尽 Wi-Fi 动态 RX 缓冲导致的无线卡顿与断联（固件 0.3.6）](2026-11-22-mdns-rx-buffer-starvation.md)

- 2026-11-21 · Bug · [修复控制台退出后 Windows 安装向导未打开](2026-11-21-windows-installer-handoff.md)

- 2026-11-21 · 功能 · [从 GitHub 更新 Windows 客户端](2026-11-21-windows-installer-update.md)

- 2026-11-21 · 重构 · [统一上位机与板端模式切换逻辑并升级至 0.3.5](2026-11-21-transport-mode-switching.md)

- 2026-11-14 · Bug · [Orbit 断流后重新勾选 Timeline 仍为 0 Hz](2026-11-14-timeline-zero-retry.md)

- 2026-11-14 · Bug · [采样数据流断开后允许同一控制会话重采](2026-11-14-capture-stream-retry.md)

- 2026-11-10 · 功能 · [详细烧录日志与阶段耗时（RMLink 已验收、DAP 待验收）](2026-11-10-detailed-flash-progress.md)

- 2026-11-10 · Bug · [RMLink 与 F407 一起上电后首次烧录超时，返回 error=10](2026-11-10-f407-first-flash-timeout.md)
