# fnos-pdsd-ups

普迪斯盾（PDSD）UPS 的飞牛 fnOS 原生监控应用（FPK）。

设备通过 USB 转串口（CH340 + RS232）连接 NAS，本应用直接读写串口解析 UPS 数据，
**不依赖 NUT 驱动、不依赖 Docker**，同时对外提供标准 NUT 协议（端口 3493），
供局域网其他设备用 `upsc` 读取。

> **English:** A native FPK app for fnOS (Feiniu NAS) that monitors PDSD UPS units.
> Many low-cost UPS models connect through a USB-to-serial adapter (CH340 + RS232) and speak
> a private UPSLINK dialect, so fnOS's built-in UPS support (USB HID + NUT drivers) cannot see them.
> This app talks to the serial port directly, needs neither NUT nor Docker, and still exposes a
> standard NUT server on port 3493 plus a web dashboard with alerts, shutdown policies,
> Prometheus metrics and MQTT publishing. UI and docs are in Chinese.


## 为什么需要这个项目

飞牛自带的 UPS 功能只识别 USB HID 设备，并且依赖 NUT 驱动：

| 环节 | 飞牛内置要求 | 这类 UPS 的实际情况 |
|------|-------------|-------------------|
| 接口 | USB HID（`hidraw`/`hiddev`） | CH340 转串口，表现为 `/dev/ttyUSB0` |
| 驱动 | `usbhid-ups` / NUT 驱动包 | fnOS 源中无 NUT 驱动包可装 |
| 协议 | 标准 HID 报告 | 私有 UPSLINK 变种，仅支持 `Q1` 查询 |
| 数据项 | `battery.charge` / `battery.runtime` | 设备不提供这两个值 |

因此本应用采用串口直连方案绕开上述限制。

## 功能

- 实时监控：输入/输出电压、负载、频率、温度、充电电流
- 60 分钟趋势曲线、事件日志、CSV 历史导出
- 告警推送：飞书机器人 / 通用 Webhook / Telegram / 邮件（页面可配，可多选）
- 关机策略：断电持续 N 秒、温度超限、负载超限，支持"仅演练"
- 电池健康评估：记录每次断电维持时长，判定电池是否失效
- 自检提醒：每隔 N 天提示做断电测试
- Prometheus 指标：`/metrics`
- MQTT 发布：可接入 Home Assistant 等平台（需 `paho-mqtt`）
- 多 UPS 支持
- 进程崩溃 3 秒内自动重启
- 标准 NUT 协议兼容：`upsc PDSD-UPS`

## 安装

1. 用 USB 数据线 / 串口线把 UPS 接到 NAS（确认 `/dev/ttyUSB0` 存在）
2. 打开 fnOS → 应用中心 → 手动安装
3. 选择 `upsmon-nut-native-0.0.1.fpk`
4. 安装完成后打开应用，默认访问 `http://<NAS_IP>:3494`

首次安装会自动执行 `pip3 install pyserial paho-mqtt`，需要 NAS 能访问网络。

## 配置

打开 Web 页面底部「设置」面板：

| 项目 | 说明 |
|------|------|
| 告警推送 | 勾选渠道并填写参数，保存即生效 |
| 关机策略 | 默认关闭；建议先勾选"仅演练"验证流程 |
| 自检提醒 | 默认 90 天 |
| MQTT | 填 Broker 地址与主题前缀 |

配置文件位置：`/usr/local/apps/@appdata/upsmon-nut/config.json`

## 数据文件

| 文件 | 说明 |
|------|------|
| `config.json` | 配置 |
| `history_<设备名>.csv` | 历史采样（默认 2 秒一次，超 5MB 自动滚动） |
| `events.log` | 事件日志 |
| `battery_health.json` | 电池健康记录 |
| `main.log` | 服务运行日志 |

## 串口协议

发送 `Q1\r`，设备返回形如：

```
(232.2 220.0 232.5 016 50.1 2.26 30.0 00000000
```

当前字段映射（部分字段尚未经原厂软件确认，见下）：

| 序号 | 示例 | 含义 |
|------|------|------|
| 1 | 232.2 | 输入电压 V |
| 2 | 220.0 | 输出电压 V |
| 3 | 232.5 | 第二个输入采样 V |
| 4 | 016 | 负载 % |
| 5 | 50.1 | 频率 Hz |
| 6 | 2.26 | 充电电流 A（推测） |
| 7 | 30.0 | 待确认（恒定值，早期误标为温度） |
| 8 | 00000000 | 状态位（本机型恒为 0，不上报） |

> 状态判定改用输入电压：`< 50V` 判为市电中断。欢迎提供原厂 Windows 软件
> （WinUpsmateWx）的界面截图协助校准字段。

## 目录结构

```
native-template/upsmon-native/
├── manifest                 FPK 元信息
├── ICON.PNG / ICON_256.PNG
├── config/                  权限与资源声明
├── cmd/                     生命周期脚本（main 含守护重启）
├── app/www/ups_web.py       主程序（串口采集 + Web + upsd 模拟）
├── app/server/              预留
└── ui/                      桌面入口与图标
build_fpk_v3.py              FPK 打包脚本
```

## 已知限制

- 该机型不上报电池电量与剩余时间，页面不显示这两项
- 字段 7 的含义尚未确认
- 若 UPS 电池老化，市电中断时输出会瞬间塌陷，自动关机可能来不及执行；
  此情况下应先更换电池

## 免责声明

本项目为个人开发，与普迪斯盾及飞牛官方无关。使用前请自行评估风险，
尤其是自动关机策略，建议先以"仅演练"模式验证。

## 许可证

[MIT](LICENSE)
