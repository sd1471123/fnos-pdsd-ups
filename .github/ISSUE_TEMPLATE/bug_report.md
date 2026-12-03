---
name: 问题反馈
about: 报告安装、识别、数据显示等方面的问题
title: "[Bug] "
labels: bug
---

## 问题描述

<!-- 简要说明遇到的问题 -->

## 环境信息

| 项目 | 内容 |
|------|------|
| UPS 型号 | 例如：普迪斯盾 PDSD XXX |
| USB 转串口芯片 | 例如：CH340 / CP2102 / FTDI（`lsusb` 可查） |
| 串口设备 | 例如：`/dev/ttyUSB0` |
| fnOS 版本 | |
| 应用版本 | 例如：0.0.1 |

## 复现步骤

1.
2.
3.

## 已收集的排查信息

```bash
# 请粘贴以下命令的输出
lsusb
ls -l /dev/ttyUSB*
tail -50 /usr/local/apps/@appdata/upsmon-nut/main.log
tail -20 /usr/local/apps/@appdata/upsmon-nut/events.log
```

## 期望行为

<!-- 您认为正确的表现是什么 -->

## 补充说明

<!-- 截图、原厂软件界面截图等，有助于校准字段含义 -->
