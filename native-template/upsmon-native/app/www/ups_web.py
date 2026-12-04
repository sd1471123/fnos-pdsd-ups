#!/usr/bin/env python3
"""
普迪斯盾 PDSD UPS 串口直连监控 v0.0.2

协议：UPSLINK 变种，仅支持 Q1 查询
响应： (输入V 输出V 输入V2 负载% 频率Hz 电池单体电压V 温度℃ 状态位

功能：
  - 多 UPS 支持（串口/USB 转串口）
  - Web 仪表盘：实时卡片 / 趋势曲线 / 事件日志 / CSV 导出
  - 告警推送：飞书 / 通用 Webhook / Telegram / 邮件（页面可配，可多选）
  - 关机策略：断电持续 N 秒 / 温度超限 / 负载超限（支持仅演练不执行）
  - 电池健康评估：记录每次断电持续时间，判定电池是否失效
  - 自检提醒：每 N 天提示做断电测试
  - Prometheus /metrics 输出
  - MQTT 发布（需 paho-mqtt，缺失时自动关闭）
  - TCP 3493 模拟 NUT upsd，供局域网其他设备远程读取
"""

import os
import re
import json
import time
import ssl
import threading
import socket
import subprocess
import smtplib
import urllib.request
import http.server
import collections
import base64
import hmac
import secrets
import email.utils
from email.mime.text import MIMEText

import serial

try:
    import paho.mqtt.client as mqtt_client
    HAS_MQTT = True
except Exception:
    HAS_MQTT = False

# ==================== 路径与常量 ====================
VAR_DIR = os.environ.get("TRIM_PKGVAR", "/tmp/upsmon-nut")
try:
    os.makedirs(VAR_DIR, exist_ok=True)
except Exception:
    pass

CONFIG_FILE = os.path.join(VAR_DIR, "config.json")
EVENT_FILE = os.path.join(VAR_DIR, "events.log")
BATTERY_FILE = os.path.join(VAR_DIR, "battery_health.json")

UPSD_PORT = 3493
WEB_PORT = 3494
POLL_INTERVAL = 2.0
RETRIES = 3
HISTORY_MAX = 2160
EVENT_MAX = 300

DEFAULT_CONFIG = {
    "devices": [{"name": "PDSD-UPS", "port": "/dev/ttyUSB0", "baud": 2400, "enabled": True}],
    "notify": {
        "enabled": True,
        "events": ["mains_lost", "mains_restored", "comm_lost", "comm_restored",
                   "temp_high", "load_high", "battery_weak", "shutdown"],
        "feishu": {"enabled": False, "webhook": ""},
        "webhook": {"enabled": False, "url": ""},
        "telegram": {"enabled": False, "token": "", "chat_id": ""},
        "email": {"enabled": False, "smtp": "", "port": 465, "ssl": True,
                  "user": "", "password": "", "to": ""},
    },
    "shutdown": {
        "enabled": False,
        "dry_run": True,
        "on_battery_seconds": 300,
        "on_temp_c": 55,
        "on_load_percent": 95,
    },
    "self_test_reminder_days": 90,
    "mqtt": {"enabled": False, "host": "", "port": 1883, "topic": "ups",
             "user": "", "password": ""},
    "prometheus": {"enabled": True},
    "web": {"host": "0.0.0.0", "auth_enabled": True, "username": "admin", "password": ""},
    "upsd": {"enabled": True},
    "battery": {"cells": 6, "spec": "12V 9Ah ×1"},
}

# ==================== 配置 ====================
config_lock = threading.Lock()


def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ==================== 密钥脱敏 ====================
MASK = "********"
SECRET_PATHS = [
    ("notify", "telegram", "token"),
    ("notify", "email", "password"),
    ("mqtt", "password"),
    ("web", "password"),
]


def _get_path(cfg, path):
    cur = cfg
    for k in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _set_path(cfg, path, value):
    cur = cfg
    for k in path[:-1]:
        cur = cur.setdefault(k, {})
    cur[path[-1]] = value


def mask_config(cfg):
    """返回脱敏副本：已配置的密钥统一替换为 MASK，避免 GET /api/config 泄露凭据。"""
    out = json.loads(json.dumps(cfg))
    for p in SECRET_PATHS:
        if _get_path(out, p):
            _set_path(out, p, MASK)
    return out


def restore_secrets(new_cfg, old_cfg):
    """提交值仍是 MASK（访问密码留空）时沿用旧值，避免脱敏导致密钥被清空。"""
    for p in SECRET_PATHS:
        nv = _get_path(new_cfg, p)
        ov = _get_path(old_cfg, p)
        if nv == MASK or (p == ("web", "password") and not nv):
            if ov:
                _set_path(new_cfg, p, ov)
    return new_cfg


def ensure_web_password():
    """首次启动生成随机访问密码并写入配置，避免 Web 面板裸奔。"""
    global CFG
    w = CFG.setdefault("web", {})
    if not w.get("auth_enabled", True) or w.get("password"):
        return
    pwd = secrets.token_urlsafe(12)
    w["password"] = pwd
    w.setdefault("username", "admin")
    try:
        CFG = save_config(CFG)
    except Exception as e:
        print("[web] 保存访问密码失败：%s" % e)
    print("[web] 已生成访问密码：用户名 %s / 密码 %s（可在页面「设置 → 访问认证」修改）"
          % (w.get("username", "admin"), pwd))
    log_event("web_auth", "已生成 Web 访问密码（详见 main.log）")


def _num(v):
    try:
        return float(v)
    except Exception:
        return None


def normalize_battery(bat):
    """电池参数归一化：单体节数 / 12V 电池块数 / 电池组标称电压 任填一项即可。

    统一换算为单体节数（2V/节）：块数 × 6，标称电压 ÷ 2。
    """
    bat = dict(bat or {})
    cells = bat.get("cells")
    if cells in (None, ""):
        blocks = _num(bat.get("blocks"))
        nominal = _num(bat.get("nominal_v"))
        if blocks is not None:
            cells = blocks * 6
        elif nominal is not None:
            cells = nominal / 2.0
        else:
            cells = 6
    c = _num(cells)
    cells = int(round(c)) if c is not None else 6
    cells = max(1, min(60, cells))
    return {"cells": cells, "spec": str(bat.get("spec", "") or "").strip()}


def load_config():
    cfg = deep_merge(DEFAULT_CONFIG, {})
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            raw_cfg = json.load(f)
        if isinstance(raw_cfg, dict):
            # 先把文件里的 blocks / nominal_v 换算成 cells，避免被默认值覆盖
            if isinstance(raw_cfg.get("battery"), dict):
                raw_cfg["battery"] = normalize_battery(raw_cfg["battery"])
            cfg = deep_merge(DEFAULT_CONFIG, raw_cfg)
    except Exception:
        pass
    cfg["battery"] = normalize_battery(cfg.get("battery"))
    return cfg


def save_config(cfg):
    with config_lock:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


CFG = load_config()

# ==================== 全局状态 ====================
state_lock = threading.Lock()
devices = {}      # name -> {"cfg":..., "data":{...}, "history":deque, "mains":bool|None, "fails":int, "lost_at":float|None}
events = collections.deque(maxlen=EVENT_MAX)
notify_history = collections.deque(maxlen=50)
shutdown_done = set()   # 已触发关机的设备名
running = True


def log_event(kind, msg, dev=""):
    item = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "msg": msg, "dev": dev}
    with state_lock:
        events.appendleft(item)
    try:
        with open(EVENT_FILE, "a", encoding="utf-8") as f:
            f.write("%s\t%s\t%s\t%s\n" % (item["time"], kind, dev, msg))
    except Exception:
        pass
    print("[event] %s %s %s" % (kind, dev, msg))
    return item


# ==================== 通知 ====================
def http_post_json(url, payload, timeout=8):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.status, r.read(300)


def send_feishu(conf, title, text):
    url = (conf.get("webhook") or "").strip()
    if not url:
        return "未配置 webhook"
    payload = {"msg_type": "text", "content": {"text": "%s\n%s" % (title, text)}}
    code, _ = http_post_json(url, payload)
    return "HTTP %s" % code


def send_webhook(conf, title, text):
    url = (conf.get("url") or "").strip()
    if not url:
        return "未配置 URL"
    payload = {"title": title, "text": text, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    code, _ = http_post_json(url, payload)
    return "HTTP %s" % code


def send_telegram(conf, title, text):
    token = (conf.get("token") or "").strip()
    chat = str(conf.get("chat_id") or "").strip()
    if not token or not chat:
        return "未配置 token/chat_id"
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    payload = {"chat_id": chat, "text": "%s\n%s" % (title, text)}
    code, _ = http_post_json(url, payload)
    return "HTTP %s" % code


def send_email(conf, title, text):
    host = (conf.get("smtp") or "").strip()
    to = (conf.get("to") or "").strip()
    user = (conf.get("user") or "").strip()
    pwd = (conf.get("password") or "").strip()
    if not host or not to or not user:
        return "未配置 SMTP/收件人/账号"
    port = int(conf.get("port") or 465)
    msg = MIMEText(text, "plain", "utf-8")
    msg["Subject"] = title
    msg["From"] = user
    msg["To"] = to
    msg["Date"] = email.utils.formatdate(localtime=True)
    if bool(conf.get("ssl", True)):
        with smtplib.SMTP_SSL(host, port, timeout=10) as s:
            if pwd:
                s.login(user, pwd)
            s.sendmail(user, [x.strip() for x in to.split(",")], msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=10) as s:
            s.ehlo()
            try:
                s.starttls(context=ssl._create_unverified_context())
            except Exception:
                pass
            if pwd:
                s.login(user, pwd)
            s.sendmail(user, [x.strip() for x in to.split(",")], msg.as_string())
    return "已发送"


def notify(kind, title, text):
    cfg = CFG
    n = cfg.get("notify", {})
    if not n.get("enabled", True) or kind not in (n.get("events") or []):
        return
    tasks = [("飞书", send_feishu, n.get("feishu", {})),
             ("Webhook", send_webhook, n.get("webhook", {})),
             ("Telegram", send_telegram, n.get("telegram", {})),
             ("邮件", send_email, n.get("email", {}))]

    def worker(name, fn, conf):
        if not conf.get("enabled"):
            return
        try:
            res = fn(conf, title, text)
        except Exception as e:
            res = "失败: %s" % e
        with state_lock:
            notify_history.appendleft({"time": time.strftime("%H:%M:%S"),
                                       "channel": name, "result": str(res)[:120]})
        print("[notify] %s -> %s" % (name, res))

    for name, fn, conf in tasks:
        if conf.get("enabled"):
            threading.Thread(target=worker, args=(name, fn, conf), daemon=True).start()


# ==================== 电池健康 ====================
def load_battery():
    try:
        with open(BATTERY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"records": [], "last_test": ""}


def save_battery(bh):
    try:
        with open(BATTERY_FILE, "w", encoding="utf-8") as f:
            json.dump(bh, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def record_outage_end(dev, seconds, ended_by_comm):
    bh = load_battery()
    rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "device": dev,
           "seconds": round(seconds, 1), "comm_lost": bool(ended_by_comm)}
    bh.setdefault("records", []).append(rec)
    bh["records"] = bh["records"][-50:]
    save_battery(bh)
    if ended_by_comm or seconds < 5:
        log_event("battery_weak",
                  "断电后仅维持 %.1f 秒即失去通讯，电池可能已失效" % seconds, dev)
        notify("battery_weak", "【UPS】电池可能失效",
               "设备 %s 在市电中断后仅维持 %.1f 秒就失去通讯，请检查或更换电池。"
               % (dev, seconds))


# ==================== 关闭动作 ====================
def do_shutdown(reason, dev, policy="default"):
    # 按“设备 + 策略类型”去重：reason 里带实时数值，若用 reason 做键会每轮重复触发
    key = "%s|%s" % (dev, policy)
    if key in shutdown_done:
        return
    shutdown_done.add(key)
    sc = CFG.get("shutdown", {})
    log_event("shutdown", "触发关机策略：%s" % reason, dev)
    if sc.get("dry_run", True):
        notify("shutdown", "【UPS】关机演练",
               "设备 %s 满足关机条件（%s），当前为演练模式，未真正关机。" % (dev, reason))
        return
    notify("shutdown", "【UPS】正在关机",
           "设备 %s 满足关机条件（%s），NAS 将在数秒内关机。" % (dev, reason))
    time.sleep(2)
    try:
        subprocess.Popen(["shutdown", "-h", "now"])
    except Exception as e:
        log_event("shutdown", "执行关机失败：%s" % e, dev)


# ==================== 串口与解析 ====================
class SerialWorker:
    def __init__(self, port, baud):
        self.port = port
        self.baud = baud
        self.conn = None
        self.lock = threading.Lock()

    def _open(self):
        if self.conn and self.conn.is_open:
            return True
        try:
            self.conn = serial.Serial(port=self.port, baudrate=self.baud,
                                      bytesize=serial.EIGHTBITS,
                                      parity=serial.PARITY_NONE,
                                      stopbits=serial.STOPBITS_ONE, timeout=1.0)
            return True
        except Exception as e:
            print("[serial] %s 打开失败: %s" % (self.port, e))
            self.conn = None
            return False

    def close(self):
        try:
            if self.conn and self.conn.is_open:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    def q1(self):
        with self.lock:
            if not self._open():
                return None
            try:
                self.conn.reset_input_buffer()
                self.conn.write(b"Q1\r")
                self.conn.flush()
                time.sleep(0.3)
                raw = self.conn.readline().decode(errors="replace").strip()
                if not raw:
                    raw = self.conn.readline().decode(errors="replace").strip()
                return raw
            except Exception as e:
                print("[serial] %s 通信错误: %s" % (self.port, e))
                self.close()
                return None


def parse_q1(raw, dev_cfg):
    d = {}
    if not raw:
        return {"ups.status": "UNKNOWN"}, None
    body = raw.strip().lstrip("(").rstrip(")").strip()
    p = body.split()
    if len(p) < 5:
        return {"ups.status": "COMM-ERROR", "ups.raw": raw}, None
    try:
        vin = float(p[0]); vout = float(p[1])
        vin2 = float(p[2]) if len(p) > 2 else 0.0
        load = int(float(p[3])) if len(p) > 3 else 0
        freq = float(p[4]) if len(p) > 4 else 0.0
        cell_v = float(p[5]) if len(p) > 5 else 0.0
        temp = float(p[6]) if len(p) > 6 else 0.0
        bits = p[7] if len(p) > 7 else "00000000"
    except Exception as e:
        return {"ups.status": "PARSE-ERROR", "ups.raw": raw, "ups.error": str(e)}, None

    if vin < 50:
        status, mains = "OB", False
    elif vin < 180:
        status, mains = "OL LOW-VOLT", True
    else:
        status, mains = "OL", True

    d["ups.status"] = status
    d["input.voltage"] = "%.1f" % vin
    d["output.voltage"] = "%.1f" % vout
    d["input.voltage.secondary"] = "%.1f" % vin2
    d["ups.load"] = str(load)
    d["input.frequency"] = "%.1f" % freq
    bat = normalize_battery(CFG.get("battery"))
    cells = bat["cells"]
    pack_v = cell_v * cells
    soc = max(0, min(100, int(round((cell_v - 1.67) / 0.53 * 100))))
    spec = bat["spec"] or "%d 节单体（标称 %d V）" % (cells, cells * 2)

    d["battery.voltage.cell"] = "%.2f" % cell_v
    d["battery.voltage"] = "%.2f" % pack_v
    d["battery.voltage.nominal"] = "%.1f" % (2.0 * cells)
    d["battery.charge"] = str(soc)
    d["battery.type"] = "PbAc"
    d["ups.battery.cells"] = str(cells)
    d["ups.battery.blocks"] = ("%.2f" % (cells / 6.0)).rstrip("0").rstrip(".")
    d["ups.battery.spec"] = spec
    d["ups.temperature"] = "%.1f" % temp
    d["ups.status_bits"] = bits
    d["ups.mfr"] = "PDSD (普迪斯盾)"
    d["ups.model"] = "UPSLINK UPS"
    d["driver.parameter.port"] = dev_cfg.get("port", "")
    d["driver.parameter.baud"] = str(dev_cfg.get("baud", 2400))
    d["ups.last_update"] = time.strftime("%Y-%m-%d %H:%M:%S")

    point = {"t": int(time.time()), "vin": round(vin, 1), "vout": round(vout, 1),
             "load": load, "freq": round(freq, 1), "cell_v": round(cell_v, 2),
             "temp": round(temp, 1), "mains": 1 if mains else 0}
    return d, point


def history_file(name):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return os.path.join(VAR_DIR, "history_%s.csv" % safe)


def append_history(name, point):
    path = history_file(name)
    try:
        new = not os.path.exists(path)
        with open(path, "a", encoding="utf-8") as f:
            if new:
                f.write("time,vin,vout,load,freq,cell_v,temp,mains\n")
            f.write("%s,%.1f,%.1f,%d,%.1f,%.2f,%.1f,%d\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(point["t"])),
                point["vin"], point["vout"], point["load"],
                point["freq"], point["cell_v"], point["temp"], point["mains"]))
        if os.path.getsize(path) > 5 * 1024 * 1024:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            with open(path, "w", encoding="utf-8") as f:
                f.writelines([lines[0]] + lines[1:][-50000:])
    except Exception as e:
        print("[csv] %s 写入失败: %s" % (name, e))


# ==================== MQTT ====================
mqtt_client_obj = None


def mqtt_setup():
    global mqtt_client_obj
    m = CFG.get("mqtt", {})
    if not (HAS_MQTT and m.get("enabled") and m.get("host")):
        return
    try:
        cli = mqtt_client.Client(client_id="pdsd_ups_%d" % int(time.time()))
        if m.get("user"):
            cli.username_pw_set(m["user"], m.get("password", ""))
        cli.connect_async(m["host"], int(m.get("port", 1883)), keepalive=30)
        cli.loop_start()
        mqtt_client_obj = cli
        log_event("mqtt", "MQTT 已连接 %s:%s" % (m["host"], m.get("port", 1883)))
    except Exception as e:
        log_event("mqtt", "MQTT 连接失败：%s" % e)


def mqtt_publish(name, data, point):
    if not mqtt_client_obj or not point:
        return
    topic = "%s/%s" % ((CFG.get("mqtt", {}).get("topic") or "ups").rstrip("/"), name)
    try:
        mqtt_client_obj.publish(topic, json.dumps({"data": data, "point": point},
                                                  ensure_ascii=False), qos=0)
    except Exception:
        pass


# ==================== 轮询 ====================
def device_loop(dev_cfg):
    name = dev_cfg["name"]
    worker = SerialWorker(dev_cfg.get("port"), int(dev_cfg.get("baud", 2400)))
    st = devices[name]

    if st["mains"] is None:
        with state_lock:
            pass

    while running:
        if not dev_cfg.get("enabled", True):
            time.sleep(POLL_INTERVAL)
            continue

        raw = None
        for _ in range(RETRIES):
            raw = worker.q1()
            if raw:
                break
            worker.close()
            time.sleep(0.4)

        if not raw:
            st["fails"] += 1
            if st["fails"] == 3:
                log_event("comm_lost", "与 UPS 通讯中断", name)
                notify("comm_lost", "【UPS】通讯中断", "设备 %s 串口无响应，请检查线缆。" % name)
                # 若正处于断电状态且通讯中断 → 判定电池撑不住
                if st["mains"] is False and st["lost_at"]:
                    record_outage_end(name, time.time() - st["lost_at"], True)
                    st["lost_at"] = None
                    st["mains"] = None
            with state_lock:
                st["data"] = {"ups.status": "UNKNOWN", "ups.comm_fail": str(st["fails"])}
            time.sleep(POLL_INTERVAL)
            continue

        d, point = parse_q1(raw, dev_cfg)
        if st["fails"] >= 3:
            log_event("comm_restored", "与 UPS 通讯恢复", name)
            notify("comm_restored", "【UPS】通讯恢复", "设备 %s 已恢复通讯。" % name)
        st["fails"] = 0
        with state_lock:
            st["data"] = d

        if point:
            st["history"].append(point)
            append_history(name, point)

            # 市电状态迁移
            mains_now = bool(point["mains"])
            prev = st["mains"]
            if prev is None:
                st["mains"] = mains_now
                if not mains_now:
                    st["lost_at"] = time.time()
            elif prev != mains_now:
                st["mains"] = mains_now
                if mains_now:
                    if st["lost_at"]:
                        dur = time.time() - st["lost_at"]
                        record_outage_end(name, dur, False)
                        log_event("mains_restored", "市电恢复（断电持续 %.1f 秒）" % dur, name)
                        notify("mains_restored", "【UPS】市电恢复",
                               "设备 %s 市电已恢复，本次断电持续 %.1f 秒。" % (name, dur))
                        st["lost_at"] = None
                    shutdown_done.discard("%s|on_battery" % name)
                else:
                    st["lost_at"] = time.time()
                    log_event("mains_lost", "市电中断，输入电压 %s V" % d.get("input.voltage"), name)
                    notify("mains_lost", "【UPS】市电中断",
                           "设备 %s 市电中断，输入电压 %s V，请及时处理。"
                           % (name, d.get("input.voltage")))

            # 阈值事件（边沿触发：只在进入/退出超限状态时告警，避免每轮刷屏）
            sc = CFG.get("shutdown", {})
            try:
                temp = float(d.get("ups.temperature", 0))
                temp_limit = float(sc.get("on_temp_c", 55))
            except Exception:
                temp = 0.0
                temp_limit = 55.0
            temp_over = temp >= temp_limit
            if temp_over and not st.get("temp_alert"):
                st["temp_alert"] = True
                log_event("temp_high", "温度过高：%.1f ℃" % temp, name)
                notify("temp_high", "【UPS】温度过高", "设备 %s 温度 %.1f ℃。" % (name, temp))
            elif not temp_over and st.get("temp_alert"):
                st["temp_alert"] = False
                shutdown_done.discard("%s|temp" % name)
                log_event("temp_high", "温度恢复正常：%.1f ℃" % temp, name)
            if temp_over and sc.get("enabled"):
                do_shutdown("温度 %.1f℃ 超过阈值" % temp, name, "temp")

            try:
                load_limit = int(sc.get("on_load_percent", 95))
            except Exception:
                load_limit = 95
            load_over = point["load"] >= load_limit
            if load_over and not st.get("load_alert"):
                st["load_alert"] = True
                log_event("load_high", "负载过高：%d%%" % point["load"], name)
                notify("load_high", "【UPS】负载过高", "设备 %s 负载 %d%%。" % (name, point["load"]))
            elif not load_over and st.get("load_alert"):
                st["load_alert"] = False
                shutdown_done.discard("%s|load" % name)
                log_event("load_high", "负载恢复正常：%d%%" % point["load"], name)
            if load_over and sc.get("enabled"):
                do_shutdown("负载 %d%% 超过阈值" % point["load"], name, "load")

            # 断电超时关机
            if sc.get("enabled") and st["mains"] is False and st["lost_at"]:
                elapsed = time.time() - st["lost_at"]
                if elapsed >= float(sc.get("on_battery_seconds", 300)):
                    do_shutdown("断电已持续 %d 秒" % int(elapsed), name, "on_battery")

            mqtt_publish(name, d, point)

        time.sleep(POLL_INTERVAL)


# ==================== NUT upsd 模拟 ====================
def upsd_client(conn, addr):
    try:
        conn.settimeout(10)
        conn.sendall(b"Network UPS Tools - PDSD Direct Server 0.3 (2.8.0)\n"
                     b"Copyright (C) 1998-2022 NUT Team\n")
        buf = b""
        while running:
            try:
                chunk = conn.recv(1024)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                cmd = line.decode(errors="replace").strip()
                if not cmd:
                    continue
                if cmd == "VER":
                    conn.sendall(b"Network UPS Tools upsd direct-server 0.3\n")
                elif cmd == "NETVER":
                    conn.sendall(b"1\n")
                elif cmd == "LIST UPS":
                    out = b""
                    with state_lock:
                        for nm in devices:
                            out += ("UPS %s \"PDSD UPS\"\n" % nm).encode()
                    conn.sendall(out)
                elif cmd == "LIST VAR":
                    m = re.search(r"(\S+)\s*$", cmd)
                    nm = m.group(1) if m else ""
                    with state_lock:
                        data = dict(devices.get(nm, {}).get("data") or {})
                    if nm in devices:
                        out = b""
                        for k, v in data.items():
                            out += ("VAR %s %s \"%s\"\n" % (nm, k, v)).encode()
                        conn.sendall(out)
                    else:
                        conn.sendall(b"ERR UNKNOWN-UPS\n")
                elif cmd.startswith("GET"):
                    p = cmd.split()
                    if len(p) >= 3 and p[1] in devices:
                        with state_lock:
                            data = dict(devices[p[1]]["data"])
                        if p[2] in data:
                            conn.sendall(("GET %s %s: \"%s\"\n" % (p[1], p[2], data[p[2]])).encode())
                        else:
                            conn.sendall(b"ERR VAR-NOT-SUPPORTED\n")
                    else:
                        conn.sendall(b"ERR UNKNOWN-UPS\n")
                elif cmd in ("LOGOUT", "QUIT", "BYE"):
                    conn.sendall(b"OK Goodbye\n")
                    return
                else:
                    conn.sendall(b"ERR UNKNOWN-COMMAND\n")
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def upsd_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", UPSD_PORT))
    srv.listen(16)
    print("[upsd] 监听 :%d" % UPSD_PORT)
    while running:
        try:
            conn, addr = srv.accept()
            threading.Thread(target=upsd_client, args=(conn, addr), daemon=True).start()
        except Exception:
            if running:
                time.sleep(0.5)


# ==================== 自检提醒 ====================
def self_test_reminder_loop():
    while running:
        try:
            days = int(CFG.get("self_test_reminder_days", 90) or 0)
            bh = load_battery()
            last = bh.get("last_test") or ""
            if days > 0:
                due = True
                if last:
                    try:
                        last_t = time.mktime(time.strptime(last, "%Y-%m-%d %H:%M:%S"))
                        due = (time.time() - last_t) > days * 86400
                    except Exception:
                        due = True
                if due:
                    log_event("selftest", "建议进行断电自检（已超过 %d 天未测试）" % days)
                    bh["last_test"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    save_battery(bh)
        except Exception:
            pass
        time.sleep(6 * 3600)


# ==================== Web ====================
HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>UPS 监控 - 普迪斯盾 PDSD</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#0f1621;color:#dbe4ee;padding:18px}
.wrap{max-width:1100px;margin:0 auto}
h1{font-size:20px;color:#4fc3f7;margin-bottom:14px;display:flex;align-items:center;gap:9px;flex-wrap:wrap}
h1:before{content:"";width:5px;height:20px;background:#4fc3f7;border-radius:3px}
select{background:#182231;color:#dbe4ee;border:1px solid #2b3b4d;border-radius:7px;padding:5px 9px;font-size:13px}
.bar{padding:12px 16px;border-radius:10px;font-weight:600;font-size:14px;margin-bottom:16px;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}
.ok{background:linear-gradient(90deg,#14532d,#166534)}
.bat{background:linear-gradient(90deg,#7c2d12,#9a3412)}
.off{background:linear-gradient(90deg,#7f1d1d,#991b1b)}
.unk{background:linear-gradient(90deg,#334155,#475569)}
.grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin-bottom:16px;grid-auto-rows:minmax(86px,1fr)}
.grid .card.wide{grid-column:span 2}
@media (max-width:900px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
.card{background:#182231;border:1px solid #22303f;border-radius:11px;padding:13px 14px;display:flex;flex-direction:column;justify-content:center}
.card .l{font-size:11px;color:#7f94a8;margin-bottom:6px}
.card .v{font-size:25px;font-weight:700;color:#f1f5f9}
.card .u{font-size:13px;color:#7f94a8;margin-left:3px;font-weight:400}
.panel{background:#182231;border:1px solid #22303f;border-radius:11px;padding:14px;margin-bottom:16px}
.panel h2{font-size:14px;color:#a8c0d6;margin-bottom:10px;font-weight:600;display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
.panel h3{font-size:13px;color:#8fa6bb;margin:14px 0 8px}
canvas{width:100%;height:215px;display:block}
.legend{display:flex;gap:16px;font-size:12px;color:#8fa6bb;margin-top:8px;flex-wrap:wrap}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px}
.events{max-height:230px;overflow:auto}
.ev{display:flex;gap:9px;padding:7px 4px;border-bottom:1px solid #1e2a38;font-size:13px}
.ev .t{color:#64798d;font-family:monospace;font-size:12px;flex:0 0 auto}
.ev .k{flex:0 0 auto;padding:0 7px;border-radius:4px;font-size:11px;line-height:18px;height:18px;color:#fff}
.k-mains_lost{background:#991b1b}.k-mains_restored{background:#166534}
.k-comm_lost{background:#78350f}.k-comm_restored{background:#155e75}
.k-temp_high{background:#831843}.k-load_high{background:#713f12}
.k-battery_weak{background:#7f1d1d}.k-shutdown{background:#4c1d95}
.k-selftest{background:#1e3a5f}.k-start{background:#1e3a5f}.k-mqtt{background:#134e4a}
a.btn{font-size:12px;color:#4fc3f7;text-decoration:none;border:1px solid #24425c;padding:4px 10px;border-radius:6px}
a.btn:hover{background:#1b2a38}
.row{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;margin-bottom:9px;font-size:13px}
.row label{display:flex;align-items:center;gap:6px;color:#b6c7d8}
input[type=text],input[type=password],input[type=number]{background:#0f1621;border:1px solid #2b3b4d;color:#dbe4ee;border-radius:6px;padding:5px 8px;font-size:13px;min-width:150px}
input[type=checkbox]{width:15px;height:15px}
button{background:#1d4ed8;color:#fff;border:none;border-radius:7px;padding:7px 16px;font-size:13px;cursor:pointer}
button:hover{background:#2563eb}
button.ghost{background:#243447}
.tip{color:#64798d;font-size:12px;margin-top:6px}
.stat{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;font-size:13px}
.stat div{background:#0f1621;border:1px solid #22303f;border-radius:8px;padding:9px 11px}
.stat b{display:block;color:#f1f5f9;font-size:17px;margin-top:3px}
.foot{text-align:center;color:#4a5c6e;font-size:12px;margin-top:8px}
</style>
</head>
<body>
<div class="wrap">
  <h1>UPS 不间断电源监控 <select id="dev"></select></h1>
  <div id="bar" class="bar unk">连接中...</div>
  <div class="grid" id="grid"></div>

  <div class="panel">
    <h2><span>最近 60 分钟趋势</span><a class="btn" id="csv" href="#">导出 CSV</a></h2>
    <canvas id="chart"></canvas>
    <div class="legend">
      <span><i class="dot" style="background:#4fc3f7"></i>输入电压 (V)</span>
      <span><i class="dot" style="background:#f59e0b"></i>负载 (%)</span>
      <span><i class="dot" style="background:#34d399"></i>温度 (℃)</span>
    </div>
  </div>

  <div class="panel">
    <h2><span>事件日志</span><span id="evc" style="color:#64798d;font-weight:400;font-size:12px"></span></h2>
    <div class="events" id="events"></div>
  </div>

  <div class="panel">
    <h2><span>电池健康与统计</span></h2>
    <div class="stat" id="stats"></div>
    <div class="tip" id="bhtip">暂无断电记录</div>
  </div>

  <div class="panel">
    <h2><span>设置</span><span id="saveMsg" style="font-size:12px;color:#34d399"></span></h2>

    <h3>串口设备（修改后需在应用中心重启应用生效）</h3>
    <div class="row">
      <label>设备名 <input type="text" id="dev_name" style="min-width:120px"></label>
      <label>串口 <input type="text" id="dev_port" placeholder="/dev/ttyUSB0" style="min-width:160px"></label>
      <label>波特率 <input type="number" id="dev_baud" style="min-width:90px"></label>
    </div>

    <h3>访问认证</h3>
    <div class="row">
      <label><input type="checkbox" id="web_auth"> 启用访问认证</label>
      <label>用户名 <input type="text" id="web_user" style="min-width:120px"></label>
      <label>新密码 <input type="password" id="web_pass" placeholder="留空表示不修改" style="min-width:160px"></label>
    </div>

    <h3>电池参数（任填一项，其余自动换算；保存即生效）</h3>
    <div class="row">
      <label>12V 电池块数 <input type="number" id="bat_blocks" min="0.5" max="10" step="0.5" style="min-width:80px" oninput="batSync('blocks')"> 块</label>
      <label>电池组标称电压 <input type="number" id="bat_nom" min="2" max="120" step="2" style="min-width:90px" oninput="batSync('nom')"> V</label>
      <label>单体节数 <input type="number" id="bat_cells" min="1" max="60" style="min-width:80px" oninput="batSync('cells')"> 节</label>
    </div>
    <div class="row">
      <label>电池规格（可选） <input type="text" id="bat_spec" placeholder="留空自动生成，例如 12V 9Ah ×1" style="min-width:240px"></label>
    </div>
    <div class="row" id="bat_preview" style="font-size:12px;color:#5c7185"></div>

    <h3>告警推送（可多选）</h3>
    <div class="row"><label><input type="checkbox" id="n_enabled"> 启用推送</label></div>
    <div class="row"><label><input type="checkbox" id="ch_feishu"> 飞书机器人</label><input type="text" id="feishu_url" placeholder="Webhook 地址"></div>
    <div class="row"><label><input type="checkbox" id="ch_webhook"> 通用 Webhook</label><input type="text" id="webhook_url" placeholder="https://..."></div>
    <div class="row"><label><input type="checkbox" id="ch_tg"> Telegram</label><input type="text" id="tg_token" placeholder="Bot Token"><input type="text" id="tg_chat" placeholder="Chat ID"></div>
    <div class="row"><label><input type="checkbox" id="ch_mail"> 邮件</label>
      <input type="text" id="mail_smtp" placeholder="SMTP 主机"><input type="number" id="mail_port" placeholder="端口" style="min-width:80px">
      <label><input type="checkbox" id="mail_ssl"> SSL</label>
      <input type="text" id="mail_user" placeholder="账号"><input type="password" id="mail_pass" placeholder="密码">
      <input type="text" id="mail_to" placeholder="收件人(多个用逗号)">
    </div>

    <h3>关机策略</h3>
    <div class="row"><label><input type="checkbox" id="sd_enabled"> 启用自动关机</label>
      <label><input type="checkbox" id="sd_dry"> 仅演练（不真正关机）</label></div>
    <div class="row">
      <label>断电持续 <input type="number" id="sd_sec" style="min-width:80px"> 秒后关机</label>
      <label>温度超过 <input type="number" id="sd_temp" style="min-width:80px"> ℃</label>
      <label>负载超过 <input type="number" id="sd_load" style="min-width:80px"> %</label>
    </div>

    <h3>其他</h3>
    <div class="row"><label>自检提醒间隔 <input type="number" id="st_days" style="min-width:80px"> 天</label>
      <label><input type="checkbox" id="upsd_en"> 启用 NUT 兼容服务（端口 3493）</label></div>
    <div class="row"><label><input type="checkbox" id="mq_enabled"> MQTT 发布</label>
      <input type="text" id="mq_host" placeholder="Broker 地址"><input type="number" id="mq_port" placeholder="1883" style="min-width:90px">
      <input type="text" id="mq_topic" placeholder="主题前缀(ups)"><input type="text" id="mq_user" placeholder="用户名"><input type="password" id="mq_pass" placeholder="密码">
    </div>

    <div class="row" style="margin-top:12px"><button onclick="saveCfg()">保存设置</button>
      <button class="ghost" onclick="loadCfg()">重新载入</button></div>
    <div class="tip">提示：自动关机在“仅演练”勾选时只记录日志和发通知，不会真正关机。建议先演练确认策略无误。</div>
  </div>

  <div class="foot">普迪斯盾 PDSD · 串口直连 · 每 2 秒采样</div>
</div>

<script>
var cur="";
function $(id){return document.getElementById(id)}
function fmt(s){if(!s)return["unk","⚪ 无数据"];var t=s.toUpperCase();
 if(t.indexOf("LOW-VOLT")>=0)return["bat","⚠ 市电偏低 ("+s+")"];
 if(t.indexOf("OB")>=0)return["off","🔴 市电中断 · 电池供电 ("+s+")"];
 if(t.indexOf("OL")>=0)return["ok","🟢 市电正常 ("+s+")"];
 if(t.indexOf("UNKNOWN")>=0||t.indexOf("ERROR")>=0)return["unk","⚪ "+s];
 return["unk","⚡ "+s]}
function cards(d){var g=$("grid");g.innerHTML="";
 [["input.voltage","输入电压","V"],["output.voltage","输出电压","V"],["ups.load","负载","%"],
  ["input.frequency","频率","Hz"],["ups.temperature","温度","℃"],["battery.voltage.cell","电池单体电压","V"],
  ["battery.voltage","电池组电压","V"],["battery.charge","估算电量","%"],["ups.battery.spec","电池规格","",2]
 ].forEach(function(it){var v=d[it[0]];if(v===undefined)return;
  g.innerHTML+='<div class="card'+(it[3]===2?" wide":"")+'"><div class="l">'+it[1]+'</div><div class="v">'+v+'<span class="u">'+it[2]+'</span></div></div>'})}
function draw(ps){var cv=$("chart"),dpr=window.devicePixelRatio||1,w=cv.clientWidth,h=215;
 cv.width=w*dpr;cv.height=h*dpr;var x=cv.getContext("2d");x.scale(dpr,dpr);x.clearRect(0,0,w,h);
 if(!ps||ps.length<2)return;var pl=36,pr=8,pt=10,pb=18,cw=w-pl-pr,ch=h-pt-pb,n=ps.length;
 function px(i){return pl+cw*i/(n-1)}
 x.strokeStyle="#1e2a38";for(var r=0;r<=4;r++){var y=pt+ch*r/4;x.beginPath();x.moveTo(pl,y);x.lineTo(w-pr,y);x.stroke()}
 function ln(k,mn,mx,c){x.beginPath();x.strokeStyle=c;x.lineWidth=1.8;
  for(var i=0;i<n;i++){var v=ps[i][k];if(v==null)continue;var y=pt+ch-(v-mn)/(mx-mn)*ch;
   i===0?x.moveTo(px(i),y):x.lineTo(px(i),y)}x.stroke()}
 ln("vin",180,260,"#4fc3f7");ln("load",0,100,"#f59e0b");ln("temp",15,60,"#34d399");
 x.fillStyle="#5c7185";x.font="10px monospace";x.fillText("260",4,pt+4);x.fillText("180",4,pt+ch+4);
 x.fillText(new Date(ps[0].t*1000).toTimeString().slice(0,5),pl,h-4);
 x.fillText(new Date(ps[n-1].t*1000).toTimeString().slice(0,5),w-pr-30,h-4)}
var KN={mains_lost:"市电中断",mains_restored:"市电恢复",comm_lost:"通讯中断",comm_restored:"通讯恢复",
 temp_high:"温度高",load_high:"负载高",battery_weak:"电池弱",shutdown:"关机",selftest:"自检",start:"启动",mqtt:"MQTT"};
function evs(l){var b=$("events");$("evc").textContent=l.length?("共 "+l.length+" 条"):"";
 if(!l.length){b.innerHTML='<div class="ev"><span class="t">—</span><span>暂无事件</span></div>';return}
 b.innerHTML=l.map(function(e){return '<div class="ev"><span class="t">'+e.time.slice(11)+'</span>'
  +'<span class="k k-'+(e.kind||"start")+'">'+(KN[e.kind]||e.kind)+'</span>'
  +'<span>'+(e.dev?"["+e.dev+"] ":"")+e.msg+'</span></div>'}).join("")}
async function refresh(){
 try{var d=await (await fetch("/api/ups?dev="+encodeURIComponent(cur))).json();
  var s=fmt(d["ups.status"]),b=$("bar");b.className="bar "+s[0];
  b.innerHTML="<span>"+s[1]+"</span><span style='font-weight:400;color:#cbd5e1'>"+(d["ups.last_update"]||"")+"</span>";cards(d)
 }catch(e){$("bar").className="bar unk";$("bar").textContent="⚪ 监控服务无响应"}
 try{draw(await (await fetch("/api/history?mins=60&dev="+encodeURIComponent(cur))).json());}catch(e){}
 try{evs(await (await fetch("/api/events")).json());}catch(e){}
 try{var st=await (await fetch("/api/stats?dev="+encodeURIComponent(cur))).json();
  $("stats").innerHTML=st.cards.map(function(c){return '<div>'+c[0]+'<b>'+c[1]+'</b></div>'}).join("");
  $("bhtip").textContent=st.bh||"暂无断电记录"}catch(e){}
}
async function initDevs(){
 try{var ds=await (await fetch("/api/devices")).json();
  var sel=$("dev");sel.innerHTML="";
  ds.forEach(function(n){var o=document.createElement("option");o.value=n;o.textContent=n;sel.appendChild(o)});
  if(ds.length){cur=ds[0];sel.value=cur}
  sel.onchange=function(){cur=sel.value;$("csv").href="/api/history.csv?dev="+encodeURIComponent(cur);refresh()};
  $("csv").href="/api/history.csv?dev="+encodeURIComponent(cur);
 }catch(e){}
}
var CFG_CACHE=null;
function batSync(src){
 var cells;
 if(src=="blocks"){cells=Math.round(parseFloat($("bat_blocks").value||0)*6)}
 else if(src=="nom"){cells=Math.round(parseFloat($("bat_nom").value||0)/2)}
 else{cells=Math.round(parseFloat($("bat_cells").value||0))}
 if(!isFinite(cells)||cells<1)cells=1; if(cells>60)cells=60;
 if(src!="cells")$("bat_cells").value=cells;
 if(src!="blocks")$("bat_blocks").value=+(cells/6).toFixed(2);
 if(src!="nom")$("bat_nom").value=cells*2;
 batPreview()}
function batPreview(){
 var cells=parseInt($("bat_cells").value||6);
 var blocks=(cells/6).toFixed(2).replace(/\.?0+$/,"");
 $("bat_preview").textContent="换算结果："+cells+" 节单体（2V/节）· 电池组标称 "+(cells*2)+" V · 约 "+blocks+" 块 12V 电池；电池组电压 = 单体电压 × "+cells+"；估算电量 = (单体电压 − 1.67) / 0.53 × 100，仅供参考。"}
function loadCfg(){
 fetch("/api/config").then(r=>r.json()).then(function(c){
  CFG_CACHE=c;
  var dv=(c.devices||[])[0]||{};
  $("dev_name").value=dv.name||"PDSD-UPS";
  $("dev_port").value=dv.port||"/dev/ttyUSB0";
  $("dev_baud").value=dv.baud||2400;
  var w=c.web||{};
  $("web_auth").checked=w.auth_enabled!==false;
  $("web_user").value=w.username||"admin";
  $("web_pass").value=w.password||"";
  $("upsd_en").checked=(c.upsd||{}).enabled!==false;
  var b=c.battery||{};
  $("bat_cells").value=b.cells||6;
  $("bat_spec").value=b.spec||"";
  batSync("cells");
  $("n_enabled").checked=!!c.notify.enabled;
  $("ch_feishu").checked=!!c.notify.feishu.enabled; $("feishu_url").value=c.notify.feishu.webhook||"";
  $("ch_webhook").checked=!!c.notify.webhook.enabled; $("webhook_url").value=c.notify.webhook.url||"";
  $("ch_tg").checked=!!c.notify.telegram.enabled; $("tg_token").value=c.notify.telegram.token||""; $("tg_chat").value=c.notify.telegram.chat_id||"";
  $("ch_mail").checked=!!c.notify.email.enabled; $("mail_smtp").value=c.notify.email.smtp||"";
  $("mail_port").value=c.notify.email.port||465; $("mail_ssl").checked=!!c.notify.email.ssl;
  $("mail_user").value=c.notify.email.user||""; $("mail_pass").value=c.notify.email.password||"";
  $("mail_to").value=c.notify.email.to||"";
  $("sd_enabled").checked=!!c.shutdown.enabled; $("sd_dry").checked=!!c.shutdown.dry_run;
  $("sd_sec").value=c.shutdown.on_battery_seconds; $("sd_temp").value=c.shutdown.on_temp_c;
  $("sd_load").value=c.shutdown.on_load_percent; $("st_days").value=c.self_test_reminder_days;
  $("mq_enabled").checked=!!c.mqtt.enabled; $("mq_host").value=c.mqtt.host||"";
  $("mq_port").value=c.mqtt.port||1883; $("mq_topic").value=c.mqtt.topic||"ups";
  $("mq_user").value=c.mqtt.user||""; $("mq_pass").value=c.mqtt.password||"";
 })}
function saveCfg(){
 var old=(CFG_CACHE&&CFG_CACHE.devices)||[];
 var first=old[0]||{name:"PDSD-UPS",port:"/dev/ttyUSB0",baud:2400,enabled:true};
 var dev={name:($("dev_name").value||"").trim()||first.name,
          port:($("dev_port").value||"").trim()||first.port,
          baud:parseInt($("dev_baud").value||first.baud||2400),
          enabled:first.enabled!==false};
 var c={devices:[dev].concat(old.slice(1)),
  notify:{enabled:$("n_enabled").checked,
   events:["mains_lost","mains_restored","comm_lost","comm_restored","temp_high","load_high","battery_weak","shutdown"],
   feishu:{enabled:$("ch_feishu").checked,webhook:$("feishu_url").value},
   webhook:{enabled:$("ch_webhook").checked,url:$("webhook_url").value},
   telegram:{enabled:$("ch_tg").checked,token:$("tg_token").value,chat_id:$("tg_chat").value},
   email:{enabled:$("ch_mail").checked,smtp:$("mail_smtp").value,port:parseInt($("mail_port").value||465),
    ssl:$("mail_ssl").checked,user:$("mail_user").value,password:$("mail_pass").value,to:$("mail_to").value}},
  shutdown:{enabled:$("sd_enabled").checked,dry_run:$("sd_dry").checked,
   on_battery_seconds:parseInt($("sd_sec").value||300),on_temp_c:parseInt($("sd_temp").value||55),
   on_load_percent:parseInt($("sd_load").value||95)},
  self_test_reminder_days:parseInt($("st_days").value||90),
  mqtt:{enabled:$("mq_enabled").checked,host:$("mq_host").value,port:parseInt($("mq_port").value||1883),
   topic:$("mq_topic").value||"ups",user:$("mq_user").value,password:$("mq_pass").value},
  prometheus:{enabled:true},
   web:{auth_enabled:$("web_auth").checked,username:($("web_user").value||"").trim()||"admin",
        password:$("web_pass").value},
   upsd:{enabled:$("upsd_en").checked},
   battery:{cells:parseInt($("bat_cells").value||6),
            blocks:parseFloat($("bat_blocks").value||1),
            nominal_v:parseInt($("bat_nom").value||12),
            spec:($("bat_spec").value||"").trim()}};
 fetch("/api/config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(c)})
  .then(r=>r.json()).then(function(j){var m=$("saveMsg");
   if(j&&j.need_restart){m.textContent="已保存，部分配置需重启应用后生效";
    alert("串口 / 监听地址 / upsd 等配置已修改，需在应用中心重启本应用后生效。")}
   else{m.textContent="已保存 ✓"}
   setTimeout(function(){m.textContent=""},4000)})
  .catch(function(){$("saveMsg").textContent="保存失败"})}
initDevs().then(function(){loadCfg();refresh()});
setInterval(refresh,5000);
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, ctype, body, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._send(200, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _auth_ok(self):
        w = CFG.get("web", {}) or {}
        pw = w.get("password") or ""
        if not w.get("auth_enabled", True) or not pw:
            return True
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(hdr[6:].strip()).decode("utf-8")
        except Exception:
            return False
        user, _, pwd = raw.partition(":")
        return (hmac.compare_digest(user, w.get("username", "admin"))
                and hmac.compare_digest(pwd, pw))

    def _require_auth(self):
        if self._auth_ok():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="UPS Monitor"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        if not self._require_auth():
            return
        path = self.path.split("?")[0]
        qs = self.path.split("?", 1)[1] if "?" in self.path else ""
        dev = ""
        m = re.search(r"dev=([^&]+)", qs)
        if m:
            from urllib.parse import unquote
            dev = unquote(m.group(1))
        if dev not in devices:
            dev = next(iter(devices), "")

        if path == "/api/devices":
            self._json(list(devices.keys()))

        elif path == "/api/ups":
            with state_lock:
                d = dict(devices.get(dev, {}).get("data") or {})
            self._json(d)

        elif path == "/api/events":
            with state_lock:
                self._json(list(events))

        elif path == "/api/history":
            mins = 60
            mm = re.search(r"mins=(\d+)", qs)
            if mm:
                mins = max(1, min(4320, int(mm.group(1))))
            cutoff = time.time() - mins * 60
            with state_lock:
                hist = devices.get(dev, {}).get("history")
                pts = [p for p in (hist or []) if p["t"] >= cutoff]
            if len(pts) > 360:
                step = len(pts) / 360.0
                pts = [pts[int(i * step)] for i in range(360)]
            self._json(pts)

        elif path == "/api/history.csv":
            try:
                with open(history_file(dev), "rb") as f:
                    body = f.read()
            except Exception:
                body = b"time,vin,vout,load,freq,cell_v,temp,mains\n"
            self._send(200, "text/csv; charset=utf-8", body,
                       {"Content-Disposition": 'attachment; filename="ups_history.csv"'})

        elif path == "/api/config":
            self._json(mask_config(CFG))

        elif path == "/api/stats":
            self._json(self._build_stats(dev))

        elif path == "/metrics":
            self._send(200, "text/plain; charset=utf-8", self._metrics().encode())

        elif path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", HTML.encode("utf-8"))

        else:
            self._send(404, "text/plain; charset=utf-8", b"Not Found")

    def do_POST(self):
        if not self._require_auth():
            return
        if self.path.split("?")[0] != "/api/config":
            self._send(404, "text/plain", b"Not Found")
            return
        global CFG
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n <= 0 or n > 256 * 1024:
                raise ValueError("请求体大小非法")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("配置必须是 JSON 对象")
            old_cfg = json.loads(json.dumps(CFG))
            old_devices = old_cfg.get("devices", [])
            patch = dict(body)
            # 页面未提交 devices 时保留现有串口配置，避免被默认值覆盖
            if not patch.get("devices"):
                patch["devices"] = old_devices
            # 同理：页面未提交电池参数时保留现有值
            if not patch.get("battery") and old_cfg.get("battery"):
                patch["battery"] = old_cfg["battery"]
            # 页面只填了块数或标称电压时，先换算成节数，避免被默认 cells 覆盖
            if isinstance(patch.get("battery"), dict):
                patch["battery"] = normalize_battery(patch["battery"])
            merged = restore_secrets(deep_merge(DEFAULT_CONFIG, patch), old_cfg)
            merged["battery"] = normalize_battery(merged.get("battery"))
            CFG = save_config(merged)
            new_web = CFG.get("web", {}) or {}
            old_web = old_cfg.get("web", {}) or {}
            need_restart = (CFG.get("devices", []) != old_devices
                            or new_web.get("host") != old_web.get("host")
                            or bool((CFG.get("upsd", {}) or {}).get("enabled", True))
                               != bool((old_cfg.get("upsd", {}) or {}).get("enabled", True)))
            log_event("config", "设置已更新" + ("（部分配置需重启应用生效）" if need_restart else ""))
            resp = dict(mask_config(CFG))
            resp["need_restart"] = need_restart
            self._json(resp)
        except Exception as e:
            self._send(400, "application/json", json.dumps({"error": str(e)}).encode())

    def _build_stats(self, dev):
        cards = []
        with state_lock:
            hist = list(devices.get(dev, {}).get("history") or [])
        if hist:
            vins = [p["vin"] for p in hist]
            loads = [p["load"] for p in hist]
            temps = [p["temp"] for p in hist]
            cards = [("样本数", len(hist)),
                     ("输入电压范围", "%.0f~%.0f V" % (min(vins), max(vins))),
                     ("平均负载", "%.0f%%" % (sum(loads) / len(loads))),
                     ("最高负载", "%d%%" % max(loads)),
                     ("最高温度", "%.1f ℃" % max(temps))]
        bh = load_battery()
        recs = [r for r in bh.get("records", []) if r.get("device") == dev]
        tip = "暂无断电记录"
        if recs:
            worst = max(recs, key=lambda r: r.get("seconds", 0))
            avg = sum(r.get("seconds", 0) for r in recs) / len(recs)
            weak = sum(1 for r in recs if r.get("comm_lost") or r.get("seconds", 0) < 5)
            cards.append(("断电次数", len(recs)))
            cards.append(("平均维持", "%.1f 秒" % avg))
            tip = "最近断电记录：最长维持 %.1f 秒；其中 %d 次电池未能支撑，%s" % (
                worst.get("seconds", 0), weak,
                "建议更换电池" if weak else "电池状态正常")
        return {"cards": cards, "bh": tip}

    def _metrics(self):
        lines = []
        with state_lock:
            items = list(devices.items())
        for name, st in items:
            lb = 'ups="%s"' % name
            d = st.get("data") or {}
            p = st["history"][-1] if st.get("history") else None
            if p:
                lines.append('pdsd_input_voltage{%s} %s' % (lb, p["vin"]))
                lines.append('pdsd_output_voltage{%s} %s' % (lb, p["vout"]))
                lines.append('pdsd_load_percent{%s} %s' % (lb, p["load"]))
                lines.append('pdsd_frequency_hz{%s} %s' % (lb, p["freq"]))
                lines.append('pdsd_temperature_celsius{%s} %s' % (lb, p["temp"]))
                lines.append('pdsd_battery_cell_voltage{%s} %s' % (lb, p["cell_v"]))
                lines.append('pdsd_mains_up{%s} %d' % (lb, p["mains"]))
            if d.get("battery.voltage"):
                lines.append('pdsd_battery_voltage{%s} %s' % (lb, d["battery.voltage"]))
            if d.get("battery.charge"):
                lines.append('pdsd_battery_charge_percent{%s} %s' % (lb, d["battery.charge"]))
            lines.append('pdsd_up{%s} %d' % (lb, 1 if d.get("ups.status") not in ("UNKNOWN", "COMM-ERROR") else 0))
        return "\n".join(lines) + "\n"

    def log_message(self, fmt, *args):
        pass


def web_server():
    host = (CFG.get("web", {}) or {}).get("host") or "0.0.0.0"
    srv = http.server.ThreadingHTTPServer((host, WEB_PORT), Handler)
    print("[web] 监听 %s:%d" % (host, WEB_PORT))
    srv.serve_forever()


# ==================== 入口 ====================
def main():
    global running
    print("=" * 60)
    print("  PDSD UPS Monitor v0.0.2")
    print("  Web :%d   upsd :%d   数据目录: %s" % (WEB_PORT, UPSD_PORT, VAR_DIR))
    for dc in CFG.get("devices", []):
        devices[dc["name"]] = {"cfg": dc, "data": {}, "history": collections.deque(maxlen=HISTORY_MAX),
                               "mains": None, "fails": 0, "lost_at": None}
        print("  设备 %s -> %s @ %s" % (dc["name"], dc.get("port"), dc.get("baud")))
    print("  MQTT 支持: %s" % ("是" if HAS_MQTT else "否（未安装 paho-mqtt）"))
    print("=" * 60)

    log_event("start", "UPS 监控服务启动 v0.0.2")

    ensure_web_password()

    for dc in CFG.get("devices", []):
        threading.Thread(target=device_loop, args=(dc,), daemon=True).start()

    time.sleep(2)
    if (CFG.get("upsd", {}) or {}).get("enabled", True):
        threading.Thread(target=upsd_server, daemon=True).start()
    threading.Thread(target=self_test_reminder_loop, daemon=True).start()
    mqtt_setup()

    try:
        web_server()
    except KeyboardInterrupt:
        running = False


if __name__ == "__main__":
    main()
