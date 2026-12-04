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

- 实时监控：输入/输出电压、负载、频率、温度（字段 7，含义待确认）、电池单体电压（字段 6，见「串口协议」）、电池组电压、估算电量、电池规格
- 60 分钟趋势曲线、事件日志、CSV 历史导出
- 告警推送：飞书机器人 / 通用 Webhook / Telegram / 邮件（页面可配，可多选）
- 关机策略：断电持续 N 秒、温度超限（依赖字段 7，含义待确认，慎用）、负载超限，支持"仅演练"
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
3. 选择 `upsmon-nut-native-0.0.2.fpk`
4. 安装完成后打开应用，默认访问 `http://<NAS_IP>:3494`

安装时会检查并安装 `python3` 与 `pyserial`（优先 apt，失败再用 pip），`paho-mqtt` 为可选依赖，需要 NAS 能访问网络。
缺少依赖不会中断安装，但服务无法读取串口，具体原因见应用数据目录下的 `main.log`。

## 访问认证

Web 面板默认启用 HTTP Basic 认证：

- 首次启动会自动生成随机密码，打印在 `main.log` 中：
  `应用数据目录/main.log` → 搜索 `已生成访问密码`
- 默认用户名 `admin`，可在页面「设置 → 访问认证」中修改用户名与密码；密码框留空表示不修改。
- 若忘记密码，可用 SSH 编辑 `config.json` 的 `web.password`（留空并把 `web.auth_enabled` 设为 `false` 即可关闭认证）。
- 页面读取配置时，邮箱密码、Telegram Token、MQTT 密码等密钥一律以 `********` 返回；
  保存时若仍是 `********`（未修改），后端会沿用原值，不会被清空。
- 局域网内的 NUT 兼容服务（3493）只有只读查询接口，不需要认证；如不需要可在「设置 → 其他」中关闭。

## 配置

打开 Web 页面底部「设置」面板：

| 项目 | 说明 |
|------|------|
| 告警推送 | 勾选渠道并填写参数，保存即生效 |
| 关机策略 | 默认关闭；建议先勾选"仅演练"验证流程 |
| 电池参数 | 12V 电池块数 / 电池组标称电压 / 单体节数 任填一项，其余自动换算（默认 6 节，对应「12V 9Ah ×1」）；电池规格文本可选，留空自动生成；保存即生效 |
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
| 6 | 2.26 | **电池单体电压 V/节**（强推测，早期误标为充电电流；程序已按此改名） |
| 7 | 30.0 | **待确认**（恒定值，早期误标为温度；程序目前仍按温度展示） |
| 8 | 00000000 | 状态位（本机型恒为 0，不上报） |

> 状态判定改用输入电压：`< 50V` 判为市电中断。欢迎提供原厂 Windows 软件
> （WinUpsmateWx）的界面截图协助校准字段。

### 关于字段 6：它不是充电电流

早期把第 6 项标为"充电电流 A（推测）"，综合以下线索，它更可能是**电池单体电压（V/节）**：

- **量纲吻合**：2.26 V 正好是 12V 铅酸电池单体的浮充电压（2.23–2.28 V/节）；
  12 节串联即 24V 电池组 ≈ 27.1 V，与该机型的常见配置一致。
- **数值不合理**：UPS 的充电电流通常远小于 1 A，且不会长期恒定在 2.26 A；
  而单体电压在浮充阶段确实基本恒定。
- **原厂软件印证**：WinUpsmateWx 用单体电压估算电池电量，公式约为
  `(v - 1.67) / 0.53 × 100`（结果截断到 0–100），与该字段的量纲完全对得上。

因此可以由它估算电池容量百分比，并在市电中断时把"单体电压持续下降"作为低电判据，
比单纯"断电持续 N 秒"更可靠。

**如何最终确认**（任选其一）：

1. 拔掉市电让 UPS 转电池供电，观察该值是否随放电缓慢下降——会下降即为电压；
2. 与原厂 Windows 软件界面上的"电池电压 / 电量"数值对比。

**程序已按"电池单体电压"改名**，对外标识如下：

- CSV 表头 `cell_v`
- NUT 变量 `battery.voltage.cell`
- Prometheus 指标 `pdsd_battery_cell_voltage`
- 页面标签"电池单体电压"与 `/api/stats` 键 `cell_v`

> 旧的 `current` / `battery.current` / `pdsd_charge_current_amp` 已直接改名，**不保留兼容**；
> 已接入的 Home Assistant、Prometheus 抓取配置需要同步修改。
> 历史 CSV 文件的表头仍是旧名，列顺序未变，导出时会被替换为新表头。

后续可在确认字段含义后新增"估算电量"（`(v - 1.67) / 0.53 × 100`，截断 0–100）。

**电池数量与派生量（已实现）**

不同型号的电池组配置不同（12V=6 节、24V=12 节、36V=18 节、48V=24 节），因此页面「设置 → 电池参数」
提供**三个联动输入框，任填一项即可，其余自动换算**：

| 填写项 | 换算关系 | 示例 |
|--------|----------|------|
| 12V 电池块数 | 节数 = 块数 × 6 | 2 块 → 12 节 |
| 电池组标称电压 | 节数 = 标称电压 ÷ 2 | 24 V → 12 节 |
| 单体节数 | 直接使用 | 12 节 |

换算统一按 **2V/节**（12V 铅酸电池 = 6 节单体），取值范围 1–60 节。电池规格文本可选，留空时自动生成
（例如 `12 节单体（标称 24 V）`）。保存即生效，无需重启。

派生量：

- **电池组电压** = 单体电压 × 节数（本机 2.26 V × 6 ≈ 13.56 V，符合 12V 铅酸浮充电压）
- **估算电量** = `(单体电压 - 1.67) / 0.53 × 100`，截断到 0–100（浮充时恒为 100%，仅放电时有参考意义）

新增对外标识：

- NUT 变量：`battery.voltage`（组电压）、`battery.voltage.nominal`、`battery.charge`（估算电量 %）、`battery.type`、`ups.battery.cells`、`ups.battery.blocks`、`ups.battery.spec`
- Prometheus 指标：`pdsd_battery_voltage`、`pdsd_battery_charge_percent`（原有 `pdsd_battery_cell_voltage` 保留）

### 关于字段 7：含义未确认

第 7 项在实测中一直是 `30.0` 左右的恒定值，早期曾被当作温度，后来发现它并不随负载或环境变化，
因此**含义尚未确认**。

需要注意的是，**程序目前仍把它当作 UPS 温度（`ups.temperature`）展示**，并且温度超限会：

- 触发 `temp_high` 告警与推送；
- 在启用自动关机时，作为"温度超过 `on_temp_c`"这一关机条件。

如果它其实不是温度（例如某个固定量程的校准值或其他状态量），那么温度告警和温度关机策略就可能误触发。

**建议**：

1. 在实机确认该字段含义之前，不要依赖温度关机条件；如需保留自动关机，先只用"断电持续 N 秒"这一条。
2. 确认方法：给 UPS 适当增加负载或改善通风，观察该值是否变化；也可与原厂 Windows 软件
   （WinUpsmateWx）界面上显示的温度数值对比。
3. 确认后若含义与温度无关，应把该字段改名为实际含义，并停用基于它的温度告警/关机策略。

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
build_fpk_v3.py              FPK 打包脚本（自动写入 manifest checksum）
make_icons.py                图标生成脚本（由 icon-source.png 生成各尺寸）
icon-source.png              图标母版
```

## 已知限制

- 该机型不上报电池电量与剩余时间；页面显示的"估算电量"由单体电压推算，仅供参考
- 字段 6 已按"电池单体电压"展示，但含义仍需实机确认（确认方法见「串口协议」）
- 字段 7 的含义尚未确认，程序仍按温度展示并用于温度告警/关机，存在误触发风险（见「串口协议」）
- 若 UPS 电池老化，市电中断时输出会瞬间塌陷，自动关机可能来不及执行；
  此情况下应先更换电池

## 免责声明

本项目为个人开发，与普迪斯盾及飞牛官方无关。使用前请自行评估风险，
尤其是自动关机策略，建议先以"仅演练"模式验证。

## 许可证

[MIT](LICENSE)
