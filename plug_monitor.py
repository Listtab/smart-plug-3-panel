"""小米智能插座3 本地监视/控制面板（单文件，无需 Home Assistant）。

用法:
  1. 填好 plug_config.json（ip / token），首次可用 获取token.bat 自动生成
  2. 双击 启动面板.bat，或运行: python plug_monitor.py
  3. 浏览器自动打开 http://127.0.0.1:8765

数据全部走局域网 miIO（UDP 54321），不经过小米云；token 只存在本机。
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from miio.miot_device import MiotDevice

# 打包成 exe 后，配置/日志放在 exe 同目录；源码运行时放在脚本目录
if getattr(sys, "frozen", False):
    BASE = os.path.dirname(sys.executable)
else:
    BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "plug_config.json")
STATE_PATH = os.path.join(BASE, "plug_state.json")
LOG_PATH = os.path.join(BASE, "plug_log.csv")
QR_IMG = os.path.join(BASE, "qr_cache.jpg")
PORT = 8765
HISTORY_MAX = 3000  # 0.6s x 3000 ≈ 30 分钟曲线

DEFAULT_CFG = {
    "ip": "192.168.1.50",
    "token": "0123456789abcdef0123456789abcdef",
    "model": "cuco.plug.v3",
    "interval": 0.6,
}

# MIoT-Spec-V2: urn:miot-spec-v2:device:outlet:0000A002:cuco-v3:2
# t: bool / int / enum / ro(只读)
FIELDS = [
    {"k": "on", "s": 2, "p": 1, "t": "bool"},
    {"k": "power_default", "s": 2, "p": 2, "t": "enum", "min": 0, "max": 2},
    {"k": "fault", "s": 2, "p": 3, "t": "ro"},
    {"k": "lock", "s": 7, "p": 1, "t": "bool"},
    {"k": "watt", "s": 11, "p": 2, "t": "ro"},
    {"k": "led", "s": 13, "p": 1, "t": "bool"},
    {"k": "dnd_mode", "s": 3, "p": 2, "t": "bool"},
    {"k": "dnd_start", "s": 3, "p": 3, "t": "int", "min": 0, "max": 1440},
    {"k": "dnd_end", "s": 3, "p": 4, "t": "int", "min": 0, "max": 1440},
    {"k": "cp_on", "s": 4, "p": 1, "t": "bool"},
    {"k": "cp_power", "s": 4, "p": 2, "t": "int", "min": 2, "max": 10},
    {"k": "cp_time", "s": 4, "p": 3, "t": "int", "min": 1, "max": 10},
    {"k": "cp_ext_power", "s": 14, "p": 1, "t": "int", "min": 2, "max": 600},
    {"k": "cp_ext_time", "s": 14, "p": 2, "t": "int", "min": 1, "max": 300},
    {"k": "cd_on", "s": 8, "p": 1, "t": "bool"},
    {"k": "cd_dur", "s": 8, "p": 2, "t": "int", "min": 0, "max": 1440},
    {"k": "cd_left", "s": 8, "p": 3, "t": "ro"},
    {"k": "mp_on", "s": 9, "p": 1, "t": "bool"},
    {"k": "mp_power", "s": 9, "p": 2, "t": "int", "min": 1500, "max": 2500, "step": 100},
    {"k": "mp_ext", "s": 15, "p": 1, "t": "int", "min": 300, "max": 2500, "step": 100},
    {"k": "ou_on", "s": 10, "p": 1, "t": "bool"},
    {"k": "ou_day", "s": 10, "p": 2, "t": "int", "min": 1, "max": 60},
    {"k": "ou_month", "s": 10, "p": 3, "t": "int", "min": 20, "max": 1800, "step": 20},
    {"k": "count", "s": 12, "p": 1, "t": "ro"},
    {"k": "temp", "s": 12, "p": 2, "t": "ro"},
]
FIELD_BY_KEY = {f["k"]: f for f in FIELDS}

lock = threading.Lock()
op_lock = threading.Lock()  # 快速轮询/写入共用，串行化设备操作
slow_lock = threading.Lock()  # 慢速全量轮询专用设备，互不阻塞
state = {
    "online": False,
    "error": None,
    "today_kwh": 0.0,
    "total_kwh": 0.0,
    "day": date.today().isoformat(),
    "updated": None,
    "history": [],  # [{"t": epoch, "w": watt}]
    "props": {},    # k -> value
    "peak60": None, # 最近 60 秒最高功率
    "configured": False,  # 是否已有有效 IP+token
    "login": {"running": False, "error": None, "mode": None, "qr_ready": False, "qr_ver": 0},  # 登录状态
    "cloud": {"enabled": False, "ok": False, "last": None, "error": None},  # 云端上报状态
}
CLOUD_HISTORY = []  # [[epoch_sec, watt], ...] 最近 2 小时，随状态一起上传
device = None
slow_device = None
LOGIN_PROC = None
last_power = None
_last_ts = None
cfg = {}


def token_valid(c):
    tok = str(c.get("token", "")).strip().lower()
    ip = str(c.get("ip", "")).strip()
    return bool(ip) and ip != "0.0.0.0" and len(tok) == 32 and tok != DEFAULT_CFG["token"] and all(ch in "0123456789abcdef" for ch in tok)


def load_cfg():
    if not os.path.exists(CFG_PATH):
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CFG, f, ensure_ascii=False, indent=2)
        return dict(DEFAULT_CFG)
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return dict(DEFAULT_CFG)


def load_state():
    if cfg.get("store", True) is False:
        return
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for k in ("today_kwh", "total_kwh", "day"):
                state[k] = saved.get(k, state[k])
        except Exception:
            pass


def save_state():
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({k: state[k] for k in ("today_kwh", "total_kwh", "day")}, f)


def make_device():
    return MiotDevice(
        cfg["ip"], cfg["token"], model=cfg.get("model") or "cuco.plug.v3",
        mapping={
            "power": {"siid": 11, "piid": 2},
            "switch": {"siid": 2, "piid": 1},
        },
    )


def accumulate(power, now):
    """功率积分 -> kWh，按天归零当日用量。now 单位: 秒"""
    global last_power, _last_ts
    if last_power is None or _last_ts is None:
        last_power = power
        _last_ts = now
        return
    dt = now - _last_ts  # 秒
    _last_ts = now
    if 0 < dt <= 60 and power is not None and last_power is not None:
        # W * s / 3,600,000 = kWh
        kwh = ((power + last_power) / 2.0) * dt / 3_600_000.0
        state["total_kwh"] += kwh
        if state["day"] != date.today().isoformat():
            state["day"] = date.today().isoformat()
            state["today_kwh"] = 0.0
        state["today_kwh"] += kwh
    last_power = power


def read_fields(dev, fields):
    """分批读取（单次 8 个，设备对一次 get_properties 的数量有限制）；失败的分片逐个重试。"""
    out = {}
    seen = set()
    for i in range(0, len(fields), 8):
        chunk = [f for f in fields[i:i + 8] if f["k"] not in seen]
        if not chunk:
            continue
        seen.update(f["k"] for f in chunk)
        props = [{"did": f"{f['s']}-{f['p']}", "siid": f["s"], "piid": f["p"]} for f in chunk]
        res = None
        try:
            res = dev.get_properties(props, property_getter="get_properties")
        except Exception:
            res = None
        if res:
            for item in res:
                if item.get("code", 0) != 0 or "value" not in item:
                    continue
                s, p = item.get("siid"), item.get("piid")
                for f in chunk:
                    if f["s"] == s and f["p"] == p:
                        out[f["k"]] = item["value"]
        else:
            for f in chunk:
                try:
                    r = dev.get_property_by(f["s"], f["p"])
                    if r and r[0].get("code", 0) == 0 and "value" in r[0]:
                        out[f["k"]] = r[0]["value"]
                except Exception:
                    pass  # 该属性当前固件不支持
    return out


FAST_FIELDS = [FIELD_BY_KEY["on"], FIELD_BY_KEY["watt"]]
force_refresh = threading.Event()


def read_all(dev):
    return read_fields(dev, FIELDS)


_last_scan = 0.0


def _discover_ips(timeout=2.5):
    """向局域网广播 miIO hello，收集响应的设备 IP（UDP 54321）。"""
    import socket
    hello = bytes.fromhex("21310020" + "ff" * 28)
    ips = []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.4)
        for _ in range(2):
            try:
                s.sendto(hello, ("255.255.255.255", 54321))
            except Exception:
                pass
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = s.recvfrom(1024)
            except socket.timeout:
                continue
            if len(data) >= 32 and data[:2] == b"\x21\x31" and addr[0] not in ips:
                ips.append(addr[0])
    finally:
        s.close()
    return ips


def rediscover_ip():
    """插座换了 IP 后重新找回来：广播发现局域网 miIO 设备，再用已保存的 token 验证是不是同一只插座。"""
    if not token_valid(cfg):
        return None
    tok = str(cfg.get("token", ""))
    model = cfg.get("model") or "cuco.plug.v3"
    for ip in _discover_ips():
        if ip == cfg.get("ip"):
            continue
        try:
            d = MiotDevice(ip, tok, model=model, timeout=2,
                           mapping={"switch": {"siid": 2, "piid": 1}})
            r = d.get_property_by(2, 1)
            if r and r[0].get("code", 0) == 0:
                return ip
        except Exception:
            continue
    return None


def _persist_new_ip(ip):
    cfg["ip"] = ip
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["ip"] = ip
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def fast_loop(interval):
    """高频读 开关+实时功率（约 0.6s 一次）。偶发超时不算离线，连续 3 次才标离线；离线后自动找新 IP。"""
    global device, slow_device, _last_scan
    fails = 0
    n = 0
    while True:
        t0 = time.time()
        if not state["configured"]:
            with lock:
                state["online"] = False
                state["error"] = None
                state["props"] = {k: v for k, v in state["props"].items() if k not in ("watt", "on")}
            time.sleep(0.4)
            continue
        try:
            with op_lock:
                if device is None:
                    device = make_device()
                vals = read_fields(device, FAST_FIELDS)
            now = time.time()
            fails = 0
            with lock:
                state.update(online=True, error=None, updated=now)
                state["props"] = {**state["props"], **vals}
                accumulate(state["props"].get("watt"), now)
                state["history"].append({"t": now, "w": state["props"].get("watt")})
                del state["history"][:-HISTORY_MAX]
                recent = [p["w"] for p in state["history"] if p["t"] >= now - 60 and p["w"] is not None]
                state["peak60"] = round(max(recent), 1) if recent else None
            # store=false 时不落盘：不写 CSV 日志、不保存电量状态，数据只在内存里
            if cfg.get("store", True) is not False:
                with open(LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},{state['props'].get('watt')}\n")
                n += 1
                if n % 10 == 0:
                    save_state()
        except Exception as e:
            fails += 1
            device = None
            if fails >= 3:
                with lock:
                    state["online"] = False
                    state["error"] = f"{type(e).__name__}: {e}"
                # 路由 DHCP 换了插座 IP 时：自动广播发现并用 token 验证，找回后自动更新配置
                if cfg.get("auto_ip", True) is not False and time.time() - _last_scan > 15:
                    _last_scan = time.time()
                    new_ip = rediscover_ip()
                    if new_ip and new_ip != cfg.get("ip"):
                        _persist_new_ip(new_ip)
                        slow_device = None
                        with lock:
                            state["error"] = f"检测到插座 IP 变化，已自动更新为 {new_ip}"
                        fails = 0
        time.sleep(max(0.05, interval - (time.time() - t0)))


def slow_loop(wait=4.5):
    """低频读其余设置/只读属性（每 ~5 秒一轮），用独立连接，不阻塞功率轮询。"""
    global slow_device
    while True:
        if not state["configured"]:
            force_refresh.wait(1.0)
            force_refresh.clear()
            continue
        try:
            with slow_lock:
                if slow_device is None:
                    slow_device = make_device()
                vals = read_fields(slow_device, FIELDS)
            with lock:
                state["props"] = {**state["props"], **vals}
        except Exception:
            slow_device = None
        # 写入后 force_refresh 会立刻唤醒，快速回读最新设置
        if force_refresh.wait(wait):
            force_refresh.clear()


def coerce_write(k, value):
    f = FIELD_BY_KEY.get(k)
    if not f:
        raise ValueError("未知字段")
    t = f["t"]
    if t == "ro":
        raise ValueError("该属性只读")
    if t == "bool":
        if not isinstance(value, bool):
            raise ValueError("需要 true/false")
        return value
    if t == "enum":
        v = int(value)
        if not (f["min"] <= v <= f["max"]):
            raise ValueError(f"范围 {f['min']}~{f['max']}")
        return v
    if t == "int":
        v = int(round(float(value)))
        if not (f["min"] <= v <= f["max"]):
            raise ValueError(f"范围 {f['min']}~{f['max']}")
        if f.get("step") and (v - f["min"]) % f["step"]:
            raise ValueError(f"需为 {f['step']} 的步长")
        return v
    raise ValueError("不支持的类型")


def write_field(k, value):
    global device
    f = FIELD_BY_KEY[k]
    v = coerce_write(k, value)
    with op_lock:
        if device is None:
            device = make_device()
        device.set_property_by(f["s"], f["p"], v)
    with lock:
        state["props"][k] = v
    force_refresh.set()


def extractor_path():
    """找到 token_extractor.exe；打包版会从内置资源复制到软件目录再运行，
    避免子进程占用 PyInstaller 临时目录导致退出时弹 Warning 对话框。"""
    base_exe = os.path.join(BASE, "token_extractor.exe")
    if os.path.exists(base_exe):
        return base_exe
    if getattr(sys, "frozen", False):
        src = os.path.join(getattr(sys, "_MEIPASS", ""), "token_extractor.exe")
        try:
            if os.path.exists(src):
                import shutil
                shutil.copy2(src, base_exe)
                return base_exe
        except Exception:
            pass
        if os.path.exists(src):
            return src
    return None


def _pick_plug_from_tokens(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    devices = []
    for srv in (data if isinstance(data, list) else [data]):
        for home in (srv.get("homes") or []):
            devices.extend(home.get("devices") or [])
    plugs = [d for d in devices if str(d.get("model", "")) == "cuco.plug.v3" and d.get("token")]
    if not plugs:
        raise RuntimeError("账号下没找到小米智能插座3 (cuco.plug.v3)")
    plugs.sort(key=lambda d: 0 if (d.get("localip") and d.get("localip") != "0.0.0.0") else 1)
    d = plugs[0]
    ip = str(d.get("localip") or "").strip()
    if not ip or ip == "0.0.0.0":
        raise RuntimeError("云端未返回插座 IP（插座可能离线），请让插座通电联网后重试")
    return {"ip": ip, "token": str(d["token"]).strip(), "model": "cuco.plug.v3",
            "interval": float(cfg.get("interval", 0.6))}


def _kill_tree(proc):
    """结束进程及其子进程（token_extractor 单文件版是父+子两级进程）。"""
    if not proc:
        return
    try:
        if proc.poll() is None or os.name == "nt":
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                proc.kill()
    except Exception:
        pass


def _stop_proc(proc):
    try:
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                pass
            _kill_tree(proc)
    except Exception:
        pass


def kill_login():
    """关闭软件时调用：立即结束登录小工具及其子进程，避免占用资源或残留。"""
    _kill_tree(LOGIN_PROC)


def login_worker(mode="qr"):
    """登录取 token：
    - qr（默认）：后台隐藏运行 token_extractor，二维码图片从本地 31415 端口取回显示在软件里；
    - password：保留原来的黑窗口方式，手动输入 p/账号/密码/验证码。
    生成 tokens.json 后自动写入配置并重连，无需重启。
    """
    global device, slow_device, LOGIN_PROC
    lp = state["login"]
    tokens = os.path.join(BASE, "tokens.json")
    proc = None
    try:
        exe = extractor_path()
        if not exe:
            raise RuntimeError("找不到 token_extractor.exe（应位于软件同目录或已内置）")
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/IM", "token_extractor.exe"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.3)
        if os.path.exists(tokens):
            os.remove(tokens)
        if os.path.exists(QR_IMG):
            os.remove(QR_IMG)

        if mode == "password":
            proc = subprocess.Popen([exe, "-o", "tokens.json", "-s", "cn"], cwd=BASE,
                                    creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        else:
            proc = subprocess.Popen(
                [exe, "-o", "tokens.json", "-s", "cn"], cwd=BASE,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                proc.stdin.write(b"q\n")  # 自动选择二维码登录
                proc.stdin.flush()
            except Exception:
                pass
            out_tail = []

            def _drain():
                try:
                    for raw in iter(proc.stdout.readline, b""):
                        txt = re.sub(r"\x1b\[[0-9;]*m", "", raw.decode("utf-8", "replace")).strip()
                        if txt:
                            out_tail.append(txt)
                            del out_tail[:-12]
                except Exception:
                    pass

            threading.Thread(target=_drain, daemon=True).start()
        LOGIN_PROC = proc
        deadline = time.time() + 600
        last_qr = None
        while time.time() < deadline:
            time.sleep(0.5)
            # 二维码：token_extractor 会在 127.0.0.1:31415 提供二维码图片
            if mode == "qr" and not state["login"].get("qr_ready"):
                try:
                    with urllib.request.urlopen("http://127.0.0.1:31415/", timeout=1) as r:
                        img = r.read()
                    if len(img) > 500 and img != last_qr:
                        last_qr = img
                        with open(QR_IMG, "wb") as f:
                            f.write(img)
                        with lock:
                            lp["qr_ready"] = True
                            lp["qr_ver"] = int(lp.get("qr_ver", 0)) + 1
                except Exception:
                    pass
            if os.path.exists(tokens):
                try:
                    newcfg = _pick_plug_from_tokens(tokens)
                except Exception:
                    if proc.poll() is not None:
                        raise RuntimeError("登录结果解析失败，请重试")
                    continue  # 文件可能还没写完，下一轮再读
                with open(CFG_PATH, "w", encoding="utf-8") as f:
                    json.dump(newcfg, f, ensure_ascii=False, indent=2)
                cfg.update(newcfg)
                with lock:
                    state["configured"] = True
                    state["error"] = None
                    lp["qr_ready"] = False
                # 切换为新 IP/token 重新连接
                with op_lock:
                    device = None
                with slow_lock:
                    slow_device = None
                force_refresh.set()
                _stop_proc(proc)
                proc = None
                return
            if proc.poll() is not None:
                hint = ""
                if out_tail:
                    tail = [x for x in out_tail if any(k in x for k in ("Unable", "Error", "error"))]
                    if tail:
                        hint = "：" + tail[-1][:120]
                msg = ("二维码登录未完成（二维码过期/未扫码确认，或登录失败）" if mode == "qr"
                       else "账号密码登录未完成（窗口被关闭或登录失败）")
                raise RuntimeError(msg + hint + "，请点右上角重试")
        raise RuntimeError("登录超时，请重试")
    except Exception as e:
        with lock:
            lp["error"] = str(e)
    finally:
        _stop_proc(proc)
        LOGIN_PROC = None
        try:
            if os.path.exists(QR_IMG):
                os.remove(QR_IMG)
        except Exception:
            pass
        with lock:
            lp["running"] = False
            lp["qr_ready"] = False


def start_login(mode="qr"):
    with lock:
        if state["login"]["running"]:
            return False
        state["login"].update(running=True, error=None, mode=mode, qr_ready=False)
    threading.Thread(target=login_worker, args=(mode,), daemon=True).start()
    return True


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>智能插座3 面板</title>
<style>
:root{--bg:#f5f6f8;--card:#fff;--text:#1c1e21;--muted:#6b7280;--line:#e5e7eb;--accent:#2563eb;--ok:#16a34a;--off:#9ca3af;--danger:#dc2626;--soft:#f0f3f9}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--text:#e6e8eb;--muted:#9aa1ab;--line:#272b34;--accent:#60a5fa;--ok:#34d399;--off:#6b7280;--danger:#f87171;--soft:#1f2430}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:920px;margin:0 auto;padding:24px 16px 48px}
header{display:flex;align-items:center;justify-content:space-between;margin-bottom:16px}
h1{font-size:18px;margin:0;font-weight:600}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;background:var(--off)}
.dot.on{background:var(--ok)}.dot.err{background:var(--danger)}
.status{color:var(--muted);font-size:13px}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:12px}
.grid .card{margin:0}
.label{color:var(--muted);font-size:12px;margin-bottom:6px}
.val{font-size:28px;font-weight:650;font-variant-numeric:tabular-nums;line-height:1.1}
.unit{font-size:13px;color:var(--muted);font-weight:400;margin-left:4px}
canvas{width:100%;height:240px;display:block}
.row{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}
.btn{border:1px solid var(--line);background:var(--card);color:var(--text);border-radius:10px;padding:9px 18px;font-size:14px;cursor:pointer}
.btn:hover{border-color:var(--accent);color:var(--accent)}.btn:disabled{opacity:.5;cursor:default}
.btn.sw{min-width:110px}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:12px}
h2{font-size:14px;margin:0 0 12px;font-weight:600}
.item{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:7px 0;border-top:1px dashed var(--line)}
.item:first-of-type{border-top:0}
.item .name{font-size:13px}
.item .hint{color:var(--muted);font-size:11px;margin-top:1px}
.ctrl{display:flex;align-items:center;gap:6px;flex-shrink:0}
input[type=number],select{width:86px;padding:6px 8px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font-size:13px}
select{width:110px}
input[type=number]:disabled,select:disabled{opacity:.45}
input[type=checkbox]{width:16px;height:16px;accent-color:var(--accent);cursor:pointer}
.switch{position:relative;width:40px;height:22px;border-radius:11px;background:var(--off);cursor:pointer;transition:.15s;flex-shrink:0}
.switch::after{content:"";position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#fff;transition:.15s}
.switch.on{background:var(--ok)}.switch.on::after{left:20px}
.kv{display:flex;justify-content:space-between;padding:6px 0;border-top:1px dashed var(--line);font-size:13px}
.kv:first-of-type{border-top:0}.kv b{font-weight:600;font-variant-numeric:tabular-nums}
.muted{color:var(--muted);font-size:12px}
.err{color:var(--danger);font-size:12px;margin-top:8px;word-break:break-all}
.status{display:flex;align-items:center;gap:10px}
.btn.mini{padding:5px 10px;font-size:12px;border-radius:8px}
.banner{background:var(--soft);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:12px;font-size:13px;line-height:1.6}
.banner.warn{border-color:var(--accent);}
.banner .btn{margin-left:8px}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#111827;color:#fff;padding:9px 16px;border-radius:10px;font-size:13px;opacity:0;pointer-events:none;transition:.2s;z-index:9}
.toast.show{opacity:.95}
@media(max-width:640px){.grid{grid-template-columns:repeat(2,1fr)}.val{font-size:24px}.cols{grid-template-columns:1fr}}
</style></head><body><div class="wrap">
<header><h1>小米智能插座3</h1><div class="status"><span class="muted" id="cloudst"></span><span id="dot" class="dot"></span><span id="st">连接中…</span></div></header>
<div class="banner" id="banner" style="display:none"></div>
<div class="banner warn" id="qrbox" style="display:none">
  <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap">
    <img id="qrimg" width="190" height="190" alt="登录二维码" style="border-radius:10px;background:#fff;display:none">
    <div style="flex:1;min-width:220px">
      <div style="font-weight:600;margin-bottom:4px">用米家 App 扫码登录</div>
      <div class="muted" style="line-height:1.7">打开手机 <b>米家 App → 首页右上角“扫一扫”</b>，扫左侧二维码，再在手机上点确认。<br>登录成功后会自动写入授权并重连，不用再操作其它窗口。</div>
      <div class="muted" id="qrtip" style="margin-top:6px">正在获取二维码…</div>
    </div>
  </div>
</div>

<div class="grid">
  <div class="card"><div class="label">当前功率</div><div class="val"><span id="power">--</span><span class="unit">W</span></div></div>
  <div class="card"><div class="label">开关状态</div><div class="val" id="sw">--</div></div>
  <div class="card"><div class="label">今日用电</div><div class="val"><span id="today">0.000</span><span class="unit">kWh</span></div></div>
  <div class="card"><div class="label">累计用电</div><div class="val"><span id="total">0.000</span><span class="unit">kWh</span></div></div>
</div>

<div class="card">
  <div class="row"><div class="label" style="margin:0">功率曲线（最近 30 分钟）</div><div class="muted" id="curt">--</div></div>
  <canvas id="c"></canvas>
  <div class="err" id="err"></div>
</div>

<div class="cols">
  <div class="card">
    <h2>开关与指示灯</h2>
    <div class="item"><div><div class="name">插座开关</div><div class="hint">点击切换通断电</div></div><div class="switch" id="sw_on"></div></div>
    <div class="item"><div><div class="name">物理控制锁</div><div class="hint">锁定后机身按键不可用</div></div><input type="checkbox" id="lock"></div>
    <div class="item"><div><div class="name">指示灯</div></div><input type="checkbox" id="led"></div>
    <div class="item"><div><div class="name">默认上电状态</div><div class="hint">0 恢复断电前 / 1 上电打开 / 2 上电关闭</div></div><select id="power_default"><option value="0">恢复断电前</option><option value="1">上电打开</option><option value="2">上电关闭</option></select></div>
    <div class="kv"><span class="muted">故障状态</span><b id="fault">--</b></div>
    <div class="kv"><span class="muted">设备温度</span><b id="temp">--</b></div>
    <div class="kv"><span class="muted">开关次数</span><b id="count">--</b></div>
  </div>

  <div class="card">
    <h2>安全保护</h2>
    <div class="item"><div><div class="name">最大功率限制</div><div class="hint">超过阈值自动断电</div></div><input type="checkbox" id="mp_on"></div>
    <div class="item"><div><div class="name">保护阈值</div><div class="hint">1500~2500 W，步长 100</div></div><div class="ctrl"><input type="number" id="mp_power" min="1500" max="2500" step="100"><span class="muted">W</span></div></div>
    <div class="item"><div><div class="name">阈值扩展</div><div class="hint">300~2500 W，步长 100</div></div><div class="ctrl"><input type="number" id="mp_ext" min="300" max="2500" step="100"><span class="muted">W</span></div></div>
    <div class="item"><div><div class="name">充电保护</div><div class="hint">低功率持续一段时间后关闭</div></div><input type="checkbox" id="cp_on"></div>
    <div class="item"><div><div class="name">保护功率阈值</div><div class="hint">2~10 W</div></div><div class="ctrl"><input type="number" id="cp_power" min="2" max="10" step="1"><span class="muted">W</span></div></div>
    <div class="item"><div><div class="name">保护时长</div><div class="hint">1~10 分钟</div></div><div class="ctrl"><input type="number" id="cp_time" min="1" max="10" step="1"><span class="muted">min</span></div></div>
    <div class="item"><div><div class="name">充电保护扩展阈值</div><div class="hint">2~600 W</div></div><div class="ctrl"><input type="number" id="cp_ext_power" min="2" max="600"><span class="muted">W</span></div></div>
    <div class="item"><div><div class="name">充电保护扩展时长</div><div class="hint">1~300 分钟</div></div><div class="ctrl"><input type="number" id="cp_ext_time" min="1" max="300"><span class="muted">min</span></div></div>
  </div>

  <div class="card">
    <h2>用电提醒</h2>
    <div class="item"><div><div class="name">过度用电提醒</div></div><input type="checkbox" id="ou_on"></div>
    <div class="item"><div><div class="name">每日提醒阈值</div><div class="hint">1~60</div></div><div class="ctrl"><input type="number" id="ou_day" min="1" max="60"></div></div>
    <div class="item"><div><div class="name">每月提醒阈值</div><div class="hint">20~1800，步长 20</div></div><div class="ctrl"><input type="number" id="ou_month" min="20" max="1800" step="20"></div></div>
  </div>

  <div class="card">
    <h2>定时与勿扰</h2>
    <div class="item"><div><div class="name">快捷倒计时关闭</div><div class="hint">开启后到时自动断电</div></div><input type="checkbox" id="cd_on"></div>
    <div class="item"><div><div class="name">倒计时时长</div><div class="hint">0~1440 分钟</div></div><div class="ctrl"><input type="number" id="cd_dur" min="0" max="1440"><span class="muted">min</span></div></div>
    <div class="item"><div><div class="name">剩余时间</div><div class="hint">0 表示未开启</div></div><div class="ctrl"><b id="cd_left">--</b><span class="muted">min</span></div></div>
    <div class="item"><div><div class="name">指示灯勿扰模式</div><div class="hint">夜间熄灭指示灯</div></div><input type="checkbox" id="dnd_mode"></div>
    <div class="item"><div><div class="name">勿扰开始时间</div><div class="hint">0~1440 分钟（0 点起）</div></div><div class="ctrl"><input type="number" id="dnd_start" min="0" max="1440"></div></div>
    <div class="item"><div><div class="name">勿扰结束时间</div><div class="hint">0~1440 分钟（0 点起）</div></div><div class="ctrl"><input type="number" id="dnd_end" min="0" max="1440"></div></div>
  </div>
</div>
<div class="toast" id="toast"></div>
</div>
<script>
const $=id=>document.getElementById(id); let data=null, busy=false;
const boolIds=['lock','led','mp_on','cp_on','ou_on','cd_on','dnd_mode'];
const numIds=['mp_power','mp_ext','cp_power','cp_time','cp_ext_power','cp_ext_time','ou_day','ou_month','cd_dur','dnd_start','dnd_end'];
function toast(t){const el=$('toast');el.textContent=t;el.classList.add('show');clearTimeout(el._t);el._t=setTimeout(()=>el.classList.remove('show'),2200);}
async function setField(k,v){
  if(busy)return; busy=true;
  try{
    const r=await fetch('/api/set',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({k,v})});
    const j=await r.json();
    if(!j.ok) toast('设置失败: '+(j.error||'未知错误'));
    else toast('已设置');
  }catch(e){toast('设置失败: 服务未响应')}
  busy=false; setTimeout(refresh,400);
}
function render(p){
  // 开关/指示灯/选择
  const on=p.on===true; $('sw_on').className='switch'+(on?' on':'');
  $('sw').textContent=p.on==null?'--':(on?'已开启':'已关闭');
  $('lock').checked=p.lock===true; $('led').checked=p.led===true;
  if(p.power_default!=null) $('power_default').value=String(p.power_default);
  $('fault').textContent=p.fault==null?'--':({0:'无故障',1:'过温',2:'过载'}[p.fault]??p.fault);
  $('temp').textContent=p.temp==null?'--':p.temp+' °C';
  $('count').textContent=p.count==null?'--':p.count+' 次';
  for(const id of boolIds) if(p[id]!=null) $(id).checked=p[id]===true;
  for(const id of numIds) if(document.activeElement.id!==id && p[id]!=null) $(id).value=p[id];
  $('cd_left').textContent=p.cd_left==null?'--':p.cd_left;
  $('curt').textContent=p.watt==null?'':('当前 '+p.watt+' W'+(data.peak60!=null?'　近1分钟最高 '+data.peak60+' W':''));
}
function draw(h){
  const c=$('c'),dpr=window.devicePixelRatio||1,W=c.clientWidth,H=c.clientHeight;
  c.width=W*dpr;c.height=H*dpr;const x=c.getContext('2d');x.scale(dpr,dpr);x.clearRect(0,0,W,H);
  const cs=getComputedStyle(document.documentElement),line=cs.getPropertyValue('--line').trim(),muted=cs.getPropertyValue('--muted').trim(),acc=cs.getPropertyValue('--accent').trim();
  const L=46,R=10,T=12,B=24,pw=W-L-R,ph=H-T-B;
  if(h.length<2){x.fillStyle=muted;x.font='13px sans-serif';x.fillText('等待数据…',L,H/2);return;}
  const ws=h.map(p=>p.w||0),max=Math.max(10,Math.ceil(Math.max(...ws)/10)*10),min=0;
  x.strokeStyle=line;x.fillStyle=muted;x.font='11px sans-serif';x.lineWidth=1;
  for(let i=0;i<=4;i++){const y=T+ph*i/4;x.beginPath();x.moveTo(L,y);x.lineTo(W-R,y);x.stroke();
    x.fillText(Math.round(max-(max-min)*i/4)+'W',4,y+4);}
  const px=i=>L+pw*i/(h.length-1),py=w=>T+ph*(1-(w-min)/(max-min));
  x.beginPath();x.moveTo(px(0),T+ph);h.forEach((p,i)=>x.lineTo(px(i),py(p.w||0)));x.lineTo(px(h.length-1),T+ph);x.closePath();
  const g=x.createLinearGradient(0,T,0,T+ph);g.addColorStop(0,acc+'55');g.addColorStop(1,acc+'00');x.fillStyle=g;x.fill();
  x.beginPath();h.forEach((p,i)=>i?x.lineTo(px(i),py(p.w||0)):x.moveTo(px(i),py(p.w||0)));x.strokeStyle=acc;x.lineWidth=2;x.stroke();
  x.fillStyle=muted;const t0=h[0].t,t1=h[h.length-1].t;
  for(let i=0;i<=4;i++){const tt=t0+(t1-t0)*i/4,lab=new Date(tt*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});x.fillText(lab,L+pw*i/4-(i==0?0:i==4?30:14),H-6);}
}
async function refresh(){
  try{
    const r=await fetch('/api/status',{cache:'no-store'}); data=await r.json();
    $('dot').className='dot '+(data.online?'on':'err');
    $('st').textContent=(data.online?'在线 ':'离线 ')+(data.updated?new Date(data.updated*1000).toLocaleTimeString():'');
    const w=data.props&&data.props.watt;
    $('power').textContent=w==null?'--':Math.round(w*10)/10;
    $('today').textContent=data.today_kwh.toFixed(3);
    $('total').textContent=data.total_kwh.toFixed(3);
    $('err').textContent=data.online?'':(data.error||'');
    if(data.props) render(data.props);
    renderBanner(data);
    renderCloud(data.cloud);
    draw(data.history||[]);
  }catch(e){$('dot').className='dot err';$('st').textContent='服务未响应';}
}
function renderCloud(c){
  const el=$('cloudst'); if(!el) return;
  if(!c||!c.enabled){el.textContent='';el.title='';return;}
  if(c.ok){el.textContent='云同步 '+(c.last?new Date(c.last*1000).toLocaleTimeString():'');el.title='已上报到在线网页';}
  else{el.textContent='云同步失败';el.title=(c.error||'');}
}
let qrVerShown=-1;
function doLogin(mode){
  fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:mode||'qr'})}).then(r=>r.json()).then(j=>{
    toast(j.started?'正在获取登录二维码…':'登录进行中，请看页面');
    setTimeout(refresh,600);
  }).catch(()=>toast('操作失败，服务未响应'));
}
function renderBanner(d){
  const b=$('banner'),q=$('qrbox'),img=$('qrimg'),tip=$('qrtip'),lg=d.login||{};
  if(lg.running && lg.mode==='qr'){
    b.style.display='none';q.style.display='block';
    if(lg.qr_ready){
      img.style.display='block';
      if(qrVerShown!==lg.qr_ver){qrVerShown=lg.qr_ver;img.src='/api/qr?t='+Date.now();}
      tip.textContent='二维码已就绪，请用米家 App 扫一扫（几分钟内有效；过期后页面会提示，按提示重新扫码即可）';
    }else{
      img.style.display='none';tip.textContent='正在获取二维码…';
    }
    return;
  }
  q.style.display='none';
  if(lg.running){
    b.style.display='block';b.className='banner warn';
    b.innerHTML='正在登录中，请稍候…';
    return;
  }
  if(lg.error){
    b.style.display='block';b.className='banner warn';
    b.innerHTML='登录未完成：<b>'+lg.error+'</b> <button class="btn mini" onclick="doLogin(\'qr\')">重新扫码登录</button>';
    return;
  }
  if(!d.configured){
    b.style.display='block';b.className='banner warn';
    b.innerHTML='还没有拿到插座授权。 <button class="btn mini" onclick="doLogin(\'qr\')">扫码登录</button> 页面会显示二维码，用米家 App 扫一扫即可，成功后自动连接。';
    return;
  }
  if(d.online===false && (d.error || d.updated) && !lg.running){
    b.style.display='block';b.className='banner warn';
    b.innerHTML='识别不到插座（离线）。可能是插座断电/不在同一 Wi-Fi，也可能是授权失效或路由器换了 IP。 <button class="btn mini" onclick="doLogin(\'qr\')">重新扫码登录</button> <span class="muted">（先确认插座通电联网；若仍连不上再扫码）</span>';
    return;
  }
  b.style.display='none';
}
$('sw_on').onclick=()=>{const on=data&&data.props&&data.props.on===true; setField('on',!on);};
$('power_default').onchange=e=>setField('power_default',parseInt(e.target.value,10));
for(const id of boolIds) $(id).onchange=e=>setField(id,e.target.checked);
for(const id of numIds) $(id).onchange=e=>{const v=e.target.value; if(v!=='') setField(id,parseInt(v,10));};
refresh();setInterval(refresh,600);window.addEventListener('resize',()=>data&&draw(data.history||[]));
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        if self.path.startswith("/api/status"):
            with lock:
                payload = json.dumps(state, ensure_ascii=False).encode("utf-8")
            self._send(200, payload, "application/json; charset=utf-8")
        elif self.path.startswith("/api/qr"):
            if os.path.exists(QR_IMG):
                with open(QR_IMG, "rb") as f:
                    img = f.read()
                ctype = "image/png" if img[:4] == b"\x89PNG" else "image/jpeg"
                self._send(200, img, ctype)
            else:
                self._send(404, b"", "text/plain")
        elif self.path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/api/login":
                started = start_login(str(body.get("mode") or "qr"))
                self._json({"ok": True, "started": started})
            elif self.path == "/api/set":
                write_field(body.get("k"), body.get("v"))
                self._json({"ok": True})
            elif self.path == "/api/switch":
                write_field("on", bool(body.get("on")))
                self._json({"ok": True})
            else:
                self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False  # Windows 下 True 会导致两个实例同时监听同一端口


def cloud_loop():
    """把当前状态和最近 2 小时功率曲线定时上报到云端（单行 upsert），供在线网页查询。
    仅上传：设备ID、功率、开关、用电量、峰值、曲线、时间；不上传 IP/token/账号。"""
    c = cfg.get("cloud") or {}
    interval = max(2.0, float(c.get("interval", 5)))
    url = c.get("endpoint", "").rstrip("/") + "/.cloud/database/rest/plug_live?on_conflict=device_id"
    while True:
        time.sleep(interval)
        c = cfg.get("cloud") or {}
        if not c.get("endpoint") or not c.get("key"):
            with lock:
                state["cloud"]["enabled"] = False
            continue
        with lock:
            if not state["configured"] or not state["online"]:
                continue  # 离线时不覆盖云端最后一次数据
            p = state["props"]
            now = time.time()
            watt = p.get("watt")
            CLOUD_HISTORY.append([round(now, 1), watt])
            cutoff = now - 7200
            while CLOUD_HISTORY and CLOUD_HISTORY[0][0] < cutoff:
                CLOUD_HISTORY.pop(0)
            payload = {
                "device_id": str(c.get("device", "default")),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "watt": None if watt is None else round(float(watt), 2),
                "is_on": None if p.get("on") is None else bool(p.get("on")),
                "today_kwh": round(float(state["today_kwh"]), 4),
                "total_kwh": round(float(state["total_kwh"]), 4),
                "peak60": state.get("peak60"),
                "history": CLOUD_HISTORY,
            }
        try:
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST", headers={
                "x-wb-webapp-access-key": c["key"],
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
                "User-Agent": "SmartPlug3Panel",
            })
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read()
            with lock:
                state["cloud"].update(enabled=True, ok=True, last=now, error=None)
        except Exception as e:
            with lock:
                state["cloud"].update(enabled=True, ok=False, error=f"{type(e).__name__}: {e}")


def start_server():
    """启动后台采样线程 + 本地 HTTP 服务，返回 (srv, port)。未配置也能启动，页面里点登录即可。"""
    cfg.update(load_cfg())
    state["configured"] = token_valid(cfg)
    load_state()
    interval = max(0.3, min(1.0, float(cfg.get("interval", 0.6))))
    threading.Thread(target=fast_loop, args=(interval,), daemon=True).start()
    threading.Thread(target=slow_loop, daemon=True).start()
    cc = cfg.get("cloud") or {}
    if cc.get("endpoint") and cc.get("key"):
        state["cloud"]["enabled"] = True
        threading.Thread(target=cloud_loop, daemon=True).start()
    srv, port = None, PORT
    for port in range(PORT, PORT + 11):
        try:
            srv = LocalServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            print(f"端口 {port} 被占用，尝试下一个...")
    if srv is None:
        print("8765~8775 端口都被占用，请关闭旧的面板窗口后重试。")
        return None, None
    return srv, port


def main(open_browser=True):
    srv, port = start_server()
    if srv is None:
        return
    print(f"面板已启动: http://127.0.0.1:{port}  (Ctrl+C 退出)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
