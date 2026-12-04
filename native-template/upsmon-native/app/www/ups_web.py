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
HTML_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")


def _load_html():
    try:
        with open(HTML_FILE, "r", encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        return ("<!DOCTYPE html><meta charset=\"utf-8\"><title>UPS 监控</title>"
                "<body style=\"background:#0a0e13;color:#e6edf5;font-family:sans-serif;padding:40px\">"
                "<h2>页面文件缺失</h2><p>index.html 未找到：%s</p>" % e)


HTML = _load_html()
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
