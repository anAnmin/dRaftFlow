#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
稿序 · 画稿排单工具
单文件本地应用：Python 标准库 + 内嵌前端页面，数据保存在同目录 data.json。

运行：  python app.py
可选：  python app.py --no-browser    （不自动打开窗口，仅启动服务）
        python app.py --port 8765     （指定端口，默认自动分配）
退出：  在终端按 Ctrl + C
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FROZEN = getattr(sys, "frozen", False)


def _runtime_dir():
    """打包成 exe 后数据放在 exe 同目录；目录不可写时退回用户数据目录。"""
    base = (os.path.dirname(os.path.abspath(sys.executable)) if FROZEN
            else os.path.dirname(os.path.abspath(__file__)))
    try:
        probe = os.path.join(base, ".write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return base
    except OSError:
        fallback = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "DraftFlow")
        os.makedirs(fallback, exist_ok=True)
        return fallback


BASE_DIR = _runtime_dir()
BUNDLE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)  # 打包后图标等资源在临时解包目录
DATA_FILE = os.path.join(BASE_DIR, "data.json")
LAST_PING = time.time()

STATUSES = ["待开始", "进行中", "待审核", "已完成"]
PRIORITIES = ["普通", "紧急", "加急"]
TYPES = ["封面插画", "内页插画", "角色设定", "分镜", "条漫", "海报", "商业插画", "其他"]
PLATFORMS = ["米画师", "画加", "约稿吧", "B站工坊", "涂鸦王国", "站酷", "Lofter",
             "小红书", "微博", "Pixiv", "ArtStation", "淘宝", "QQ / 微信", "私人约稿", "朋友介绍"]
FIELDS = ("title", "client", "platform", "type", "due", "priority", "status", "progress", "note")
TIME_FIELDS = ("createdAt", "updatedAt", "completedAt")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}(?::\d{2})?)?$")
BACKUP_FORMAT = "draftflow-backup"

_lock = threading.Lock()


# ---------------------------------------------------------------- 数据层

def now_str():
    """统一时间格式：年-月-日 时:分:秒（历史单与备份都用它）。"""
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _ts(value):
    """校验并保留备份里的时间字符串；兼容旧版「年-月-日 时:分」。"""
    return value[:19] if isinstance(value, str) and TS_RE.match(value) else ""


def _offset(n):
    return (date.today() + timedelta(days=n)).isoformat()


def sample_orders():
    """首次运行时载入的一组示例排单，日期相对今天生成。"""
    rows = [
        ("《山海拾遗》封面插画", "星野文化", "米画师", "封面插画", 2, "加急", "进行中", 75, "甲方希望突出青铜质感，二稿补光"),
        ("角色设定 · 青岚", "漫游记工作室", "画加", "角色设定", 1, "紧急", "待审核", 90, "待确认服饰纹样"),
        ("城市漫步系列 03", "柚子编辑部", "站酷", "商业插画", 5, "普通", "进行中", 45, "跨页构图，暖色调"),
        ("《晚风》内页 12P", "纸飞机出版", "私人约稿", "内页插画", 9, "普通", "待开始", 0, "需先出两张气氛图"),
        ("春日限定海报主视觉", "拾光咖啡", "小红书", "海报", -1, "紧急", "进行中", 60, "文案待定，先出主视觉"),
        ("短篇分镜《雨巷》", "独立委托", "B站工坊", "分镜", 12, "普通", "待开始", 0, "共 8 页"),
        ("品牌 IP 形象延展", "云朵科技", "涂鸦王国", "角色设定", -3, "普通", "已完成", 100, "已交付源文件"),
        ("节气条漫 · 立冬", "二十四节气企划", "微博", "条漫", 3, "加急", "进行中", 30, "6 格，竖版"),
    ]
    now = now_str()
    out = []
    for i, (t, c, plat, ty, d, p, s, pr, n) in enumerate(rows):
        created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - (16 - i) * 86400))
        out.append({
            "id": uuid.uuid4().hex,
            "title": t, "client": c, "platform": plat, "type": ty, "due": _offset(d),
            "priority": p, "status": s, "progress": pr, "note": n,
            "createdAt": created, "updatedAt": now,
            "completedAt": now if s == "已完成" else "",
        })
    return out


DEFAULT_PROFILE = {"name": "画师", "avatar": ""}


def default_data(with_sample=True):
    return {
        "orders": sample_orders() if with_sample else [],
        "meta": {"version": 2, "sample": with_sample, "profile": dict(DEFAULT_PROFILE),
                 "lastBackupAt": ""},
    }


def load_data():
    with _lock:
        if not os.path.exists(DATA_FILE):
            data = default_data(True)
            _write(data)
            return data
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data.get("orders"), list):
                raise ValueError("orders 字段格式错误")
            # 旧版本没有「平台」字段，读取时补齐，保证导出 / 搜索 / 展示一致
            for row in data["orders"]:
                if isinstance(row, dict):
                    row.setdefault("platform", "")
            data.setdefault("meta", {"version": 2, "sample": False})
            meta = data["meta"]
            if not isinstance(meta.get("profile"), dict):
                meta["profile"] = dict(DEFAULT_PROFILE)
            meta["profile"].setdefault("name", DEFAULT_PROFILE["name"])
            meta["profile"].setdefault("avatar", "")
            meta.setdefault("sample", False)
            meta.setdefault("lastBackupAt", "")
            return data
        except (ValueError, OSError, json.JSONDecodeError):
            # 数据损坏时备份原文件，避免直接丢数据
            try:
                shutil.copyfile(DATA_FILE, DATA_FILE + ".bak")
            except OSError:
                pass
            data = default_data(False)
            _write(data)
            return data


def _write(data):
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, DATA_FILE)


def save_data(data):
    with _lock:
        _write(data)


def clean(raw, existing=None, preserve_time=False):
    """按白名单清洗字段，防止写入任意内容。

    preserve_time=True 用于备份导入：保留原稿的创建/修改/完成时间，
    而不是把它们改写成导入时刻。
    """
    item = dict(existing) if existing else {}
    # 备份导入必须沿用原订单编号，否则合并去重与历史追溯都会失效
    rid = raw.get("id")
    if preserve_time and isinstance(rid, str) and re.match(r"^[A-Za-z0-9_-]{1,64}$", rid):
        item["id"] = rid
    for key in FIELDS:
        if key not in raw:
            continue
        val = raw[key]
        if key in ("title", "client", "platform", "type", "due", "priority", "status", "note"):
            val = "" if val is None else str(val).strip()[:300]
        if key == "type" and val not in TYPES:
            val = "其他"
        if key == "priority" and val not in PRIORITIES:
            val = "普通"
        if key == "status" and val not in STATUSES:
            val = "待开始"
        if key == "due" and val:
            try:
                date.fromisoformat(val)
            except ValueError:
                val = ""
        if key == "progress":
            try:
                val = max(0, min(100, int(val)))
            except (TypeError, ValueError):
                val = 0
        item[key] = val
    for key in FIELDS:
        item.setdefault(key, 0 if key == "progress" else "")
    if not item.get("id"):
        item["id"] = uuid.uuid4().hex
    now = now_str()
    if preserve_time:
        item["createdAt"] = _ts(raw.get("createdAt")) or _ts(item.get("createdAt")) or now
        item["updatedAt"] = _ts(raw.get("updatedAt")) or item["createdAt"]
        item["completedAt"] = _ts(raw.get("completedAt")) or (
            item["updatedAt"] if item.get("status") == "已完成" else "")
    else:
        if not _ts(item.get("createdAt")):
            item["createdAt"] = _ts(raw.get("createdAt")) or now
        item["updatedAt"] = now
        if item.get("status") == "已完成":
            if not _ts(item.get("completedAt")):
                item["completedAt"] = now
        else:
            item["completedAt"] = ""
    return item


def mutate(fn):
    data = load_data()
    fn(data)
    data["meta"]["sample"] = False
    save_data(data)
    return data


# ---------------------------------------------------------------- 备份层

BACKUP_DIR = os.path.join(BASE_DIR, "backups")
MAX_SNAPSHOTS = 12
SNAP_RE = re.compile(r"^backup_\d{8}_\d{6}(?:_\d+)?\.json$")


def _backup_dir():
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        return BACKUP_DIR
    except OSError:
        fallback = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                                "DraftFlow", "backups")
        os.makedirs(fallback, exist_ok=True)
        return fallback


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _apply_profile(meta, prof):
    """把备份里的头像与名字还原到资料卡（同样做白名单校验）。"""
    if not isinstance(prof, dict):
        return
    p = meta.setdefault("profile", dict(DEFAULT_PROFILE))
    if "name" in prof:
        p["name"] = str(prof.get("name") or "").strip()[:24] or DEFAULT_PROFILE["name"]
    if "avatar" in prof:
        a = prof.get("avatar")
        if isinstance(a, str) and (a == "" or (a.startswith("data:image/") and len(a) <= 400000)):
            p["avatar"] = a


def make_backup(reason="手动导出"):
    """完整备份：全部订单（含创建/修改/完成时间、交稿日期、备注）+ 资料卡。"""
    data = load_data()
    return {
        "format": BACKUP_FORMAT,
        "app": "稿序 DraftFlow",
        "version": 2,
        "exportedAt": now_str(),
        "reason": reason,
        "count": len(data["orders"]),
        "historyCount": sum(1 for o in data["orders"] if o.get("status") == "已完成"),
        "profile": dict(data["meta"].get("profile") or DEFAULT_PROFILE),
        "orders": data["orders"],
    }


def create_snapshot(reason="自动备份"):
    """把当前数据存一份到 backups/，任何覆盖性操作前都会先调用它。"""
    directory = _backup_dir()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    name, n = "backup_%s.json" % stamp, 1
    while os.path.exists(os.path.join(directory, name)):
        name, n = "backup_%s_%d.json" % (stamp, n), n + 1
    bak = make_backup(reason)
    path = os.path.join(directory, name)
    _write_json(path, bak)
    files = sorted([f for f in os.listdir(directory) if SNAP_RE.match(f)], reverse=True)
    for old in files[MAX_SNAPSHOTS:]:
        try:
            os.remove(os.path.join(directory, old))
        except OSError:
            pass
    return {"file": name, "time": bak["exportedAt"], "count": bak["count"],
            "historyCount": bak["historyCount"], "reason": reason,
            "size": os.path.getsize(path)}


def list_snapshots():
    directory = _backup_dir()
    out = []
    for name in sorted(os.listdir(directory), reverse=True):
        if not SNAP_RE.match(name):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            out.append({"file": name, "time": d.get("exportedAt") or "",
                        "count": len(d.get("orders") or []),
                        "historyCount": d.get("historyCount") or 0,
                        "reason": d.get("reason") or "", "size": os.path.getsize(path)})
        except (ValueError, OSError, json.JSONDecodeError):
            continue
    return out[:MAX_SNAPSHOTS]


def snapshot_path(name):
    """按白名单解析快照文件名，杜绝路径穿越。"""
    if not SNAP_RE.match(name or ""):
        return ""
    path = os.path.join(_backup_dir(), name)
    return path if os.path.isfile(path) else ""


def backup_summary():
    data = load_data()
    meta = data["meta"]
    return {
        "count": len(data["orders"]),
        "historyCount": sum(1 for o in data["orders"] if o.get("status") == "已完成"),
        "lastBackupAt": meta.get("lastBackupAt") or "",
        "dataFile": DATA_FILE,
        "snapshots": list_snapshots(),
    }


# ---------------------------------------------------------------- 页面

HTML = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>稿序 · 画稿排单</title>
<style>
:root{
  --bg:#F5F4F1; --panel:#FFFFFF; --soft:#FAF9F7;
  --ink:#22201D; --ink2:#4A4640; --muted:#8B867E; --line:#E9E6E0;
  --accent:#D25632; --accent-soft:#FBEDE8;
  --side:#211F1C; --side2:#302D29; --side-muted:#938D84;
  --st0:#9A958C; --st1:#D25632; --st2:#BE8B33; --st3:#4E7B60; --danger:#C4402F;
  --shadow:0 1px 2px rgba(30,28,24,.04), 0 10px 28px rgba(30,28,24,.045);
  --ease:cubic-bezier(.22,.61,.36,1);
  --ease-out:cubic-bezier(.16,1,.3,1);
  --ease-spring:cubic-bezier(.34,1.34,.5,1);
  --t:.28s; --t-fast:.16s; --t-slow:.55s;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{
  background:var(--bg); color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  font-size:14px; -webkit-font-smoothing:antialiased;
}
button,input,select,textarea{font:inherit;color:inherit;outline:none}
button{cursor:pointer;border:0;background:none}
svg{display:block}
.app{display:flex;min-height:100vh}

/* ---------- 侧栏 ---------- */
.sidebar{
  width:238px;flex:0 0 238px;background:var(--side);color:#F3F0EB;
  display:flex;flex-direction:column;padding:28px 18px 20px;position:sticky;top:0;height:100vh;
}
.brand{display:flex;align-items:center;gap:11px;padding:0 8px 30px}
.brand-mark{
  width:38px;height:38px;border-radius:11px;background:#35312C;color:#F3F0EB;
  display:grid;place-items:center;flex:0 0 38px;
}
.brand-name{font-size:17px;font-weight:650;letter-spacing:2px;line-height:1.25}
.brand-sub{font-size:9px;letter-spacing:2.2px;color:var(--side-muted);margin-top:3px}
.nav-label{font-size:10px;letter-spacing:2px;color:#716C65;padding:0 10px;margin:6px 0 10px}
.nav{display:flex;flex-direction:column;gap:3px}
.nav-item{
  display:flex;align-items:center;gap:11px;width:100%;padding:10px 11px;border-radius:9px;
  color:#BBB5AC;font-size:13px;text-align:left;transition:.18s;position:relative;
}
.nav-item svg{opacity:.8;flex:0 0 16px}
.nav-item:hover{background:var(--side2);color:#F3F0EB}
.nav-item.active{background:#37332E;color:#fff;font-weight:550}
.nav-item.active:before{content:"";position:absolute;left:-18px;top:9px;bottom:9px;width:3px;border-radius:0 3px 3px 0;background:var(--accent)}
.nav-count{margin-left:auto;font-size:11px;color:#8E8880;font-variant-numeric:tabular-nums}
.nav-item.active .nav-count{color:#E4A08B}
.side-sep{height:1px;background:#35322E;margin:24px 10px 20px}
.side-stats{padding:0 10px;display:flex;flex-direction:column;gap:15px}
.ss-row{display:flex;align-items:center;gap:9px;font-size:12px;color:#BBB5AC}
.ss-dot{width:7px;height:7px;border-radius:50%;flex:0 0 7px}
.ss-num{margin-left:auto;color:#F3F0EB;font-variant-numeric:tabular-nums}
.ss-bar{height:3px;border-radius:9px;background:#3B3732;margin-top:7px;overflow:hidden}
.ss-bar i{display:block;height:100%;border-radius:9px;transition:width .4s}
.side-foot{margin-top:auto;padding:16px 10px 0;border-top:1px solid #35322E;font-size:11px;color:#7B766E;line-height:1.8}
.side-foot b{color:#B9B3AA;font-weight:500}
.quit{margin-top:11px;font-size:11px;color:#8E8880;padding:5px 10px;border:1px solid #403C37;border-radius:7px;transition:.16s}
.quit:hover{color:#F3F0EB;border-color:#6B655C;background:var(--side2)}
.live-dot{display:inline-block;width:6px;height:6px;border-radius:50%;background:#6E9C78;margin-right:6px;vertical-align:1px}

/* ---------- 主区 ---------- */
.main{flex:1;min-width:0;padding:34px 42px 60px;max-width:1600px}
.topbar{display:flex;align-items:flex-end;justify-content:space-between;gap:24px;flex-wrap:wrap}
.eyebrow{font-size:11px;letter-spacing:1.6px;color:var(--muted);text-transform:uppercase;margin-bottom:9px}
h1{font-size:27px;font-weight:650;letter-spacing:.5px;line-height:1.2}
.page-desc{font-size:12.5px;color:var(--muted);margin-top:8px}
.top-actions{display:flex;align-items:center;gap:10px}
.search{
  display:flex;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);
  border-radius:10px;padding:0 12px;height:38px;width:218px;transition:.2s;
}
.search:focus-within{border-color:#D8B6A9;box-shadow:0 0 0 3px var(--accent-soft)}
.search svg{color:#A9A49C;flex:0 0 15px}
.search input{border:0;background:none;width:100%;font-size:12.5px}
.search input::placeholder{color:#A9A49C}
.btn{
  height:38px;padding:0 15px;border-radius:10px;display:inline-flex;align-items:center;
  justify-content:center;gap:7px;font-size:12.5px;font-weight:550;
  border:1px solid var(--line);background:var(--panel);color:var(--ink2);transition:.18s;white-space:nowrap;
}
.btn:hover{border-color:#D5D0C8;transform:translateY(-1px);box-shadow:var(--shadow)}
.btn.primary{background:var(--ink);border-color:var(--ink);color:#fff;padding:0 17px}
.btn.primary:hover{background:#000}
.btn.icon{width:38px;padding:0;font-size:18px;letter-spacing:1px;line-height:1}
.btn.ghost{background:transparent;border-color:transparent;color:var(--muted)}
.btn.ghost:hover{background:var(--soft);box-shadow:none;border-color:transparent}
.menu-wrap{position:relative}
.dropdown{
  display:none;position:absolute;right:0;top:45px;width:200px;background:var(--panel);
  border:1px solid var(--line);border-radius:12px;box-shadow:0 14px 40px rgba(30,28,24,.13);
  padding:6px;z-index:40;
}
.dropdown.open{display:block;animation:pop .16s ease}
.dropdown button{width:100%;text-align:left;padding:9px 11px;border-radius:8px;font-size:12.5px;color:var(--ink2)}
.dropdown button:hover{background:var(--soft)}
.dropdown .sep{height:1px;background:var(--line);margin:5px 4px}
.dropdown .danger{color:var(--danger)}
@keyframes pop{from{opacity:0;transform:translateY(-5px) scale(.98)}to{opacity:1;transform:none}}

/* ---------- KPI ---------- */
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:28px 0 24px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:17px 18px;box-shadow:var(--shadow);position:relative;overflow:hidden}
.kpi-top{display:flex;align-items:center;justify-content:space-between;color:var(--muted);font-size:11.5px}
.kpi-ico{width:26px;height:26px;border-radius:8px;background:var(--soft);display:grid;place-items:center;color:#9C968D}
.kpi-num{font-size:29px;font-weight:650;letter-spacing:-.5px;margin-top:12px;line-height:1;font-variant-numeric:tabular-nums}
.kpi-num.warn{color:var(--accent)} .kpi-num.bad{color:var(--danger)}
.kpi-sub{font-size:11px;color:var(--muted);margin-top:8px}
.kpi:after{content:"";position:absolute;right:-28px;top:-28px;width:80px;height:80px;border-radius:50%;background:var(--soft);opacity:.65}

/* ---------- 筛选 ---------- */
.filters{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:18px}
.chip{
  height:31px;padding:0 13px;border-radius:999px;border:1px solid var(--line);
  background:var(--panel);font-size:12px;color:var(--ink2);transition:.16s;display:inline-flex;align-items:center;gap:7px;
}
.chip:hover{border-color:#CFC9C0}
.chip.on{background:var(--ink);border-color:var(--ink);color:#fff}
.chip .n{font-size:10.5px;opacity:.6;font-variant-numeric:tabular-nums}
.filters .spacer{flex:1}
.result-count{font-size:11.5px;color:var(--muted)}

/* ---------- 列表 ---------- */
.content{animation:fade .25s ease}
@keyframes fade{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.list{display:flex;flex-direction:column;gap:9px}
.order-card{
  display:grid;grid-template-columns:46px minmax(200px,1fr) 124px 96px 84px;gap:16px;align-items:center;
  background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:14px 16px;
  box-shadow:var(--shadow);transition:.18s;position:relative;overflow:hidden;
}
.order-card:hover{transform:translateY(-2px);border-color:#DAD5CC;box-shadow:0 8px 26px rgba(30,28,24,.09)}
.order-card.done{opacity:.72}
.cover{
  width:46px;height:46px;border-radius:11px;display:grid;place-items:center;color:#fff;
  font-size:15px;font-weight:600;letter-spacing:1px;position:relative;
}
.cover:after{content:"";position:absolute;inset:0;border-radius:11px;border:1px solid rgba(255,255,255,.22)}
.oc-title{font-size:14.5px;font-weight:600;display:flex;align-items:center;gap:9px;flex-wrap:wrap;line-height:1.4}
.oc-meta{font-size:11.5px;color:var(--muted);margin-top:6px;display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.oc-meta .dot{width:3px;height:3px;border-radius:50%;background:#C7C2BA}
.oc-progress{display:flex;align-items:center;gap:9px;margin-top:10px;max-width:280px}
.bar{height:4px;border-radius:9px;background:#F0EEE9;flex:1;overflow:hidden}
.bar i{display:block;height:100%;border-radius:9px;background:var(--accent);transition:width .4s}
.oc-progress span{font-size:10.5px;color:var(--muted);width:32px;text-align:right;font-variant-numeric:tabular-nums}
.pri{font-size:10px;padding:2px 7px;border-radius:5px;font-weight:600;letter-spacing:.3px}
.pri-加急{background:#FBE8E1;color:#BE4525}
.pri-紧急{background:#F8EFD9;color:#9A6F16}
.pri-普通{background:#F1F0EC;color:#8B867E}
.oc-due{text-align:right}
.due-date{font-size:13px;font-weight:600;font-variant-numeric:tabular-nums}
.due-hint{font-size:10.5px;color:var(--muted);margin-top:5px}
.due-hint.late{color:var(--danger);font-weight:600}
.due-hint.today{color:var(--accent);font-weight:600}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:11px;padding:5px 10px;border-radius:999px;white-space:nowrap;font-weight:550}
.pill:before{content:"";width:5px;height:5px;border-radius:50%;background:currentColor}
.s-待开始{background:#F1F0EC;color:#7E7971}
.s-进行中{background:#FBEDE8;color:#C04A28}
.s-待审核{background:#F8F0DC;color:#9C7520}
.s-已完成{background:#E9F1EA;color:#3F6B50}
.oc-ops{display:flex;gap:2px;justify-content:flex-end;opacity:0;transition:.18s}
.order-card:hover .oc-ops{opacity:1}
.op{width:26px;height:26px;border-radius:7px;color:var(--muted);display:grid;place-items:center;font-size:13px;transition:.15s}
.op:hover{background:var(--soft);color:var(--ink)}
.op.del:hover{background:#FBEAE7;color:var(--danger)}

/* ---------- 看板 ---------- */
.board{display:grid;grid-template-columns:repeat(4,minmax(215px,1fr));gap:14px;align-items:start}
.kb-col{background:#EFEDE9;border:1px solid #E7E4DE;border-radius:14px;padding:12px;min-height:260px;transition:.18s}
.kb-col.over{background:var(--accent-soft);border-color:#E6B9A8}
.kb-head{display:flex;align-items:center;gap:8px;padding:2px 4px 12px;font-size:12.5px;font-weight:600}
.kb-head .cnt{margin-left:auto;font-size:11px;color:var(--muted);background:#fff;border-radius:6px;padding:2px 7px;font-variant-numeric:tabular-nums}
.kb-list{display:flex;flex-direction:column;gap:9px}
.kb-card{
  background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:13px;
  box-shadow:0 1px 3px rgba(30,28,24,.04);cursor:grab;transition:.16s;
}
.kb-card:hover{transform:translateY(-2px);box-shadow:0 8px 20px rgba(30,28,24,.09)}
.kb-card.dragging{opacity:.4;transform:rotate(1deg)}
.kb-title{font-size:13px;font-weight:600;line-height:1.5}
.kb-meta{font-size:11px;color:var(--muted);margin-top:6px}
.kb-foot{display:flex;align-items:center;justify-content:space-between;margin-top:12px;gap:8px}
.kb-due{font-size:10.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.kb-due.late{color:var(--danger);font-weight:600}
.kb-bar{height:3px;border-radius:9px;background:#F0EEE9;margin-top:10px;overflow:hidden}
.kb-bar i{display:block;height:100%;background:var(--accent);border-radius:9px}
.kb-empty{font-size:11.5px;color:#A9A49C;text-align:center;padding:26px 0;border:1px dashed #DCD8D1;border-radius:10px}

/* ---------- 排期 ---------- */
.timeline{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px;box-shadow:var(--shadow);margin-bottom:20px}
.tl-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px}
.tl-head h3{font-size:13px;font-weight:600}
.tl-head span{font-size:11px;color:var(--muted)}
.days{display:flex;gap:7px;overflow-x:auto;padding-bottom:4px}
.day{
  flex:1 1 58px;min-width:58px;border:1px solid var(--line);border-radius:10px;background:var(--soft);
  padding:10px 5px;text-align:center;cursor:pointer;transition:.16s;
}
.day:hover{border-color:#D3CEC5;background:#fff}
.day.on{background:var(--ink);border-color:var(--ink);color:#fff}
.day.today .dw{color:var(--accent)}
.day.on.today .dw{color:#F3AE96}
.day.overdue{border-color:#F0D6D1;background:#FDF3F1}
.dw{font-size:10.5px;color:var(--muted)}
.dd{font-size:16px;font-weight:600;margin:5px 0 7px;font-variant-numeric:tabular-nums}
.dn{display:inline-grid;place-items:center;min-width:19px;height:19px;padding:0 5px;border-radius:999px;background:#EDEAE4;color:#8B867E;font-size:10.5px;font-variant-numeric:tabular-nums}
.day.on .dn{background:#4A4640;color:#fff}
.day.has .dn{background:var(--accent-soft);color:var(--accent);font-weight:650}
.day.overdue .dn{background:#F8E3DF;color:var(--danger)}
.group{margin-bottom:20px}
.group-head{display:flex;align-items:center;gap:10px;margin-bottom:10px;padding:0 2px}
.group-head b{font-size:12.5px;font-weight:600}
.group-head .line{flex:1;height:1px;background:var(--line)}
.group-head .num{font-size:11px;color:var(--muted)}
.tl-row{
  display:flex;align-items:center;gap:13px;background:var(--panel);border:1px solid var(--line);
  border-radius:11px;padding:11px 14px;margin-bottom:7px;box-shadow:var(--shadow);transition:.16s;
}
.tl-row:hover{transform:translateX(2px)}
.tl-row .stripe{width:3px;height:28px;border-radius:9px;flex:0 0 3px}
.tl-row .t{font-size:13px;font-weight:550}
.tl-row .m{font-size:11px;color:var(--muted);margin-top:4px}
.tl-row .right{margin-left:auto;display:flex;align-items:center;gap:12px}

/* ---------- 空状态 ---------- */
.empty{
  background:var(--panel);border:1px dashed #DCD8D1;border-radius:16px;padding:60px 20px;text-align:center;
  display:flex;flex-direction:column;align-items:center;gap:12px;
}
.empty svg{color:#CFC9C0;margin-bottom:4px}
.empty h3{font-size:15px;font-weight:600}
.empty p{font-size:12px;color:var(--muted);max-width:320px;line-height:1.8}
.empty .btn{margin-top:10px}

/* ---------- 弹窗 ---------- */
.backdrop{
  position:fixed;inset:0;background:rgba(28,26,23,.42);backdrop-filter:blur(3px);
  display:none;align-items:center;justify-content:center;z-index:100;padding:20px;
}
.backdrop.open{display:flex}
.modal{
  background:var(--panel);border-radius:18px;width:min(620px,100%);max-height:90vh;overflow:auto;
  box-shadow:0 24px 70px rgba(20,18,15,.28);animation:modalIn .22s ease;
}
@keyframes modalIn{from{opacity:0;transform:translateY(12px) scale(.98)}to{opacity:1;transform:none}}
.modal-head{padding:24px 26px 16px;display:flex;align-items:flex-start;justify-content:space-between;gap:20px}
.modal-head h2{font-size:18px;font-weight:650}
.modal-head p{font-size:11.5px;color:var(--muted);margin-top:6px}
.x{width:28px;height:28px;border-radius:8px;color:var(--muted);font-size:19px;display:grid;place-items:center}
.x:hover{background:var(--soft);color:var(--ink)}
.form{padding:0 26px 8px;display:grid;grid-template-columns:1fr 1fr;gap:16px}
.field{display:flex;flex-direction:column;gap:7px}
.field.full{grid-column:1/-1}
.field label{font-size:11.5px;color:var(--ink2);font-weight:550}
.field label .req{color:var(--accent)}
.field input,.field select,.field textarea{
  width:100%;border:1px solid var(--line);background:var(--soft);border-radius:9px;
  padding:10px 12px;font-size:13px;transition:.16s;
}
.field input:focus,.field select:focus,.field textarea:focus{border-color:#D8B6A9;background:#fff;box-shadow:0 0 0 3px var(--accent-soft)}
.field textarea{resize:vertical;min-height:72px;line-height:1.6}
.field input[type=date]{min-height:39px}
.range-wrap{display:flex;align-items:center;gap:12px;min-height:39px}
.range-wrap input[type=range]{flex:1;accent-color:var(--accent);padding:0;background:none;border:0}
.range-wrap b{font-size:12px;width:36px;text-align:right;font-variant-numeric:tabular-nums}
.modal-foot{padding:18px 26px 24px;display:flex;align-items:center;justify-content:flex-end;gap:9px}
.modal-foot .left{margin-right:auto;font-size:11px;color:var(--muted)}
.btn.solid{background:var(--accent);border-color:var(--accent);color:#fff;padding:0 20px}
.btn.solid:hover{background:#BC4725}
.confirm{background:var(--panel);border-radius:16px;width:min(390px,100%);padding:26px;box-shadow:0 24px 70px rgba(20,18,15,.28);animation:modalIn .2s ease}
.confirm h3{font-size:16px;font-weight:650}
.confirm p{font-size:12.5px;color:var(--muted);line-height:1.8;margin-top:10px}
.confirm .modal-foot{padding:22px 0 0}
.btn.danger-solid{background:var(--danger);border-color:var(--danger);color:#fff}
.toast{
  position:fixed;bottom:26px;left:50%;transform:translate(-50%,20px);opacity:0;pointer-events:none;
  background:var(--ink);color:#fff;font-size:12.5px;padding:11px 18px;border-radius:10px;
  box-shadow:0 12px 30px rgba(20,18,15,.25);z-index:200;transition:.24s;
}
.toast.show{opacity:1;transform:translate(-50%,0)}
.hint-bar{
  display:flex;align-items:center;gap:9px;background:var(--accent-soft);border:1px solid #F1DCD3;
  color:#9C4A2F;border-radius:10px;padding:9px 13px;font-size:11.5px;margin-bottom:16px;
}
.hint-bar button{margin-left:auto;color:#9C4A2F;font-size:11.5px;text-decoration:underline;font-weight:600}
@media(max-width:1080px){
  .sidebar{width:200px;flex-basis:200px}
  .main{padding:28px 26px 50px}
  .kpis{grid-template-columns:repeat(2,1fr)}
  .board{grid-template-columns:repeat(2,1fr)}
  .order-card{grid-template-columns:42px minmax(160px,1fr) 110px 90px}
  .oc-ops{display:none}
}
@media(max-width:720px){
  .app{flex-direction:column}
  .sidebar{width:100%;height:auto;position:static;flex-basis:auto;padding:16px}
  .brand{padding-bottom:14px}.nav{flex-direction:row}.side-stats,.side-sep,.nav-label{display:none}
  .main{padding:22px 16px 40px}
  .kpis{grid-template-columns:repeat(2,1fr)}
  .board{grid-template-columns:1fr}
  .order-card{grid-template-columns:40px 1fr;gap:12px}
  .oc-due,.oc-status,.oc-ops{display:none}
  .form{grid-template-columns:1fr}
}

/* ============================================================
   动效层：统一缓动曲线，覆盖所有可交互元素
   ============================================================ */
html{scroll-behavior:smooth}
*,*::before,*::after{
  transition:
    background-color var(--t) var(--ease),
    border-color var(--t) var(--ease),
    color var(--t) var(--ease),
    box-shadow var(--t) var(--ease),
    opacity var(--t) var(--ease),
    transform var(--t) var(--ease),
    filter var(--t) var(--ease);
}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#DCD8D1;border-radius:9px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#BEB8AE}

/* 侧栏与导航 */
.sidebar{animation:sideIn .55s var(--ease-out) backwards}
@keyframes sideIn{from{opacity:0;transform:translateX(-18px)}to{opacity:1;transform:none}}
.brand-mark:hover{transform:rotate(-7deg) scale(1.07)}
.nav-item:hover{transform:translateX(3px)}
.nav-item:active{transform:scale(.98)}
.nav-item.active:before{transform-origin:center;animation:navMark .4s var(--ease-out) backwards}
@keyframes navMark{from{transform:scaleY(.05)}to{transform:scaleY(1)}}
.nav-item svg{transition:transform var(--t-slow) var(--ease-spring),opacity var(--t) var(--ease)}
.nav-item:hover svg{transform:scale(1.14);opacity:1}
.side-stats > div{animation:itemIn .5s var(--ease-out) backwards}
.side-stats > div:nth-child(1){animation-delay:.06s}
.side-stats > div:nth-child(2){animation-delay:.12s}
.side-stats > div:nth-child(3){animation-delay:.18s}
.side-stats > div:nth-child(4){animation-delay:.24s}
.ss-dot{transition:transform var(--t-slow) var(--ease-spring),background-color var(--t) var(--ease)}
.ss-row:hover .ss-dot{transform:scale(1.5)}
.ss-bar i{transition:width var(--t-slow) var(--ease-out),background-color var(--t) var(--ease)}

/* 左下角资料卡：头像 + 名字 */
.profile{display:flex;align-items:center;gap:10px;padding:14px 8px 2px;margin-top:auto;border-top:1px solid #35322E}
.avatar{
  width:38px;height:38px;flex:0 0 38px;border-radius:12px;background:#35312C;
  display:grid;place-items:center;position:relative;overflow:hidden;cursor:pointer;
  color:#C8C2B9;border:1px solid #45403A;
}
.avatar img{width:100%;height:100%;object-fit:cover;display:block}
.avatar:hover{transform:scale(1.07);border-color:#857767;box-shadow:0 6px 18px rgba(0,0,0,.3)}
.avatar:active{transform:scale(.94)}
.avatar:after{content:"";position:absolute;inset:0;background:rgba(20,18,16,.55);opacity:0}
.avatar:hover:after{opacity:1}
.avatar .cam{position:absolute;z-index:2;color:#fff;opacity:0;transition:opacity var(--t) var(--ease),transform var(--t) var(--ease-spring)}
.avatar:hover .cam{opacity:1;transform:scale(1.12)}
.profile-info{min-width:0;flex:1}
.profile-name{
  font-size:12.5px;font-weight:600;color:#F0EDE7;cursor:text;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis;border-bottom:1px dashed transparent;
}
.profile-name:hover{color:#fff;border-bottom-color:#6B655C}
.profile-sub{font-size:10px;color:#7B766E;margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.name-input{width:100%;background:#302D29;border:1px solid #7A6E62;border-radius:6px;padding:4px 6px;font-size:12px;color:#fff}
.name-input:focus{box-shadow:0 0 0 3px rgba(210,86,50,.25)}
.side-foot{margin-top:0;padding:8px 10px 0;border-top:0}
.quit:hover{transform:translateY(-1px)}
.quit:active{transform:scale(.96)}
.live-dot{animation:livePulse 2.6s var(--ease) infinite}
@keyframes livePulse{0%,100%{box-shadow:0 0 0 0 rgba(110,156,120,.4)}50%{box-shadow:0 0 0 4px rgba(110,156,120,0)}}

/* 主区与按钮 */
.main{animation:mainIn .6s var(--ease-out) backwards .06s}
@keyframes mainIn{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
h1{animation:titleIn .45s var(--ease-out) backwards}
@keyframes titleIn{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:none}}
.btn:active{transform:translateY(1px) scale(.985)}
.btn.primary:hover{transform:translateY(-2px);box-shadow:0 9px 22px rgba(30,28,24,.2)}
.btn.solid:hover{transform:translateY(-2px);box-shadow:0 9px 22px rgba(210,86,50,.3)}
.btn.icon:hover{transform:rotate(90deg)}
.btn.ghost:hover{transform:translateY(-1px)}
.x:hover{transform:rotate(90deg)}
.search:hover{border-color:#D8D3CB}
.search:focus-within{transform:translateY(-1px)}
.op:hover{transform:scale(1.14)}
.op:active{transform:scale(.9)}
.dropdown.open{animation:pop .28s var(--ease-spring) backwards}
@keyframes pop{from{opacity:0;transform:translateY(-8px) scale(.96)}to{opacity:1;transform:none}}
.dropdown button:hover{transform:translateX(3px)}
.dropdown button:active{transform:scale(.98)}

/* KPI */
.kpi:hover{transform:translateY(-3px);box-shadow:0 14px 32px rgba(30,28,24,.1)}
.kpi:hover .kpi-ico{transform:rotate(-8deg) scale(1.1);color:var(--accent)}
.kpi:hover:after{transform:scale(1.25)}
.kpi-ico{transition:transform var(--t-slow) var(--ease-spring),color var(--t) var(--ease),background-color var(--t) var(--ease)}
.kpi:after{transition:transform var(--t-slow) var(--ease-out)}
.kpi-num{animation:numIn .5s var(--ease-out) backwards}
@keyframes numIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}

/* 筛选与搜索 */
.chip:hover{transform:translateY(-2px);box-shadow:0 5px 14px rgba(30,28,24,.07)}
.chip:active{transform:scale(.94)}
.chip.on{transform:translateY(-1px)}
.result-count{animation:itemIn .4s var(--ease-out) backwards}
.hint-bar{animation:slideDown .45s var(--ease-out) backwards}
@keyframes slideDown{from{opacity:0;transform:translateY(-9px)}to{opacity:1;transform:none}}
.hint-bar button:hover{transform:translateX(2px)}

/* 列表卡片 */
.content{animation:viewIn .4s var(--ease-out) backwards}
@keyframes viewIn{from{opacity:0;transform:translateY(9px)}to{opacity:1;transform:none}}
.order-card:hover{transform:translateY(-3px);border-color:#DAD5CC;box-shadow:0 12px 30px rgba(30,28,24,.1)}
.order-card:hover .cover{transform:scale(1.05) rotate(-3deg)}
.cover:hover{transform:scale(1.07) rotate(-4deg)}
.cover:after{transition:border-color var(--t) var(--ease)}
.pill:hover,.pri:hover{transform:scale(1.07)}
.oc-ops{transform:translateX(6px)}
.order-card:hover .oc-ops{transform:none}
.bar i,.kb-bar i{transform-origin:left;transition:width var(--t-slow) var(--ease-out),background-color var(--t) var(--ease)}
.bar i,.kb-bar i{animation:barGrow .78s var(--ease-out) backwards;animation-delay:calc(var(--i,0) * 45ms + 90ms)}
@keyframes barGrow{from{transform:scaleX(0)}to{transform:scaleX(1)}}
.due-hint.late{animation:lateBlink 3s var(--ease) infinite}
@keyframes lateBlink{0%,100%{opacity:1}50%{opacity:.68}}

/* 看板 */
.kb-col.over{transform:scale(1.012);box-shadow:inset 0 0 0 2px #E6B9A8}
.kb-card:active{cursor:grabbing}
.kb-card.dragging{opacity:.45;transform:rotate(2deg) scale(1.03);box-shadow:0 16px 34px rgba(30,28,24,.2)}
.kb-card:hover .kb-bar i{filter:brightness(1.12)}
.kb-empty{animation:itemIn .5s var(--ease-out) backwards}

/* 排期 */
.day:hover{transform:translateY(-3px);box-shadow:0 7px 18px rgba(30,28,24,.09)}
.day:active{transform:scale(.94)}
.day.on{transform:translateY(-2px)}
.dn{transition:transform var(--t-slow) var(--ease-spring),background-color var(--t) var(--ease),color var(--t) var(--ease)}
.day:hover .dn{transform:scale(1.14)}
.tl-row:hover{transform:translateX(5px);box-shadow:0 9px 24px rgba(30,28,24,.09)}
.tl-row .stripe{transition:height var(--t) var(--ease),transform var(--t) var(--ease-spring)}
.tl-row:hover .stripe{height:34px;transform:scaleX(1.4)}
.group-head{animation:itemIn .46s var(--ease-out) backwards}

/* 空状态 */
.empty{animation:itemIn .5s var(--ease-out) backwards}
.empty svg{animation:floaty 3.4s var(--ease) infinite}
@keyframes floaty{0%,100%{transform:translateY(0)}50%{transform:translateY(-6px)}}

/* 逐项错落入场（--i 由 JS 按分组写入） */
:is(.list>.order-card,.kb-col,.kb-list>.kb-card,.group>.tl-row,.kpi,.filters>.chip,.days>.day,.timeline){
  animation:itemIn .48s var(--ease-out) backwards;
  animation-delay:calc(var(--i,0) * 45ms);
}
@keyframes itemIn{from{opacity:0;transform:translateY(12px) scale(.985)}to{opacity:1;transform:none}}
.content.quiet :is(.list>.order-card,.kb-col,.kb-list>.kb-card,.group>.tl-row,.days>.day,.timeline){
  animation-duration:.16s;animation-delay:0ms;
}

/* 弹窗：进 / 出都带动画 */
.backdrop.open{animation:backdropIn .3s var(--ease) backwards}
@keyframes backdropIn{from{opacity:0}to{opacity:1}}
.backdrop.open .modal,.backdrop.open .confirm{animation:modalIn .42s var(--ease-spring) backwards}
@keyframes modalIn{from{opacity:0;transform:translateY(22px) scale(.95)}to{opacity:1;transform:none}}
.backdrop.closing{animation:backdropOut .2s var(--ease) forwards}
@keyframes backdropOut{to{opacity:0}}
.backdrop.closing .modal,.backdrop.closing .confirm{animation:modalOut .2s var(--ease) forwards}
@keyframes modalOut{to{opacity:0;transform:translateY(10px) scale(.975)}}
.field input:hover,.field select:hover,.field textarea:hover{border-color:#D8D3CB}
.range-wrap input[type=range]{cursor:pointer;transition:filter var(--t) var(--ease)}
.range-wrap input[type=range]:hover{filter:brightness(1.1)}
.range-wrap b{transition:color var(--t) var(--ease),transform var(--t-slow) var(--ease-spring)}

/* Toast */
.toast{transition:opacity var(--t) var(--ease),transform var(--t-slow) var(--ease-spring)}

/* 尊重系统「减少动态效果」设置 */
@media(prefers-reduced-motion:reduce){
  html{scroll-behavior:auto}
  *,*::before,*::after{
    animation-duration:.01ms !important;animation-delay:0ms !important;
    animation-iteration-count:1 !important;transition-duration:.01ms !important;
    scroll-behavior:auto !important;
  }
}
@media(max-width:720px){
  .profile{margin-top:8px;padding-top:10px}
  .side-foot{padding-top:4px}
}

/* ---------- 历史订单 ---------- */
.hist-toolbar{
  display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;
  background:var(--panel);border:1px solid var(--line);border-radius:14px;
  padding:14px 18px;margin-bottom:18px;box-shadow:var(--shadow);
}
.ht-txt{font-size:12.5px;color:var(--ink2);line-height:1.8}
.ht-txt b{font-size:18px;color:var(--ink);font-variant-numeric:tabular-nums}
.ht-btns{display:flex;gap:8px;flex-wrap:wrap}
.hist-group{margin-bottom:20px}
.hist-row{
  display:grid;grid-template-columns:4px minmax(0,1fr) 208px 32px;gap:14px;align-items:center;
  background:var(--panel);border:1px solid var(--line);border-radius:12px;
  padding:13px 15px;margin-top:9px;box-shadow:var(--shadow);
}
.hist-row .stripe{width:4px;height:38px;border-radius:6px;display:block}
.hr-main{min-width:0}
.hr-title{font-size:13.5px;font-weight:600;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.hr-meta{font-size:11px;color:var(--muted);margin-top:5px}
.hr-note{font-size:11px;color:var(--ink2);margin-top:6px;background:var(--soft);border-radius:6px;
  padding:5px 8px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hr-times{display:grid;gap:4px;font-size:10.5px;color:var(--ink2);font-variant-numeric:tabular-nums}
.hr-times div{display:flex;justify-content:space-between;gap:8px}
.hr-times span{color:var(--muted);flex:none}
.hr-right{display:flex;justify-content:flex-end}
.hist-row:hover{transform:translateX(5px);border-color:#DAD5CC;box-shadow:0 9px 24px rgba(30,28,24,.09)}
.hist-row:hover .stripe{transform:scaleX(1.5)}
@media(max-width:820px){
  .hist-row{grid-template-columns:4px minmax(0,1fr) 32px}
  .hr-times{grid-column:2}
}

/* ---------- 备份中心 ---------- */
#confirmLayer{z-index:120}
#backupLayer{z-index:100}
.bk-radio b{font-weight:600}
.backup-modal{width:min(600px,100%);max-height:min(86vh,760px);display:flex;flex-direction:column}
.backup-modal .modal-head{flex:none}
.bk-body{overflow-y:auto;padding:4px 26px 22px}
.bk-status{background:var(--soft);border:1px solid var(--line);border-radius:12px;
  padding:13px 15px;margin-bottom:18px;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.bk-ico{width:34px;height:34px;border-radius:10px;background:var(--ink);color:#fff;display:grid;place-items:center;flex:none}
.bk-txt{font-size:12px;color:var(--ink2);line-height:1.8}
.bk-txt b{color:var(--ink);font-size:14px;font-variant-numeric:tabular-nums}
.bk-last{margin-left:auto;font-size:11px;color:var(--muted)}
.bk-sec{border:1px solid var(--line);border-radius:12px;padding:15px 16px;margin-bottom:13px;background:var(--panel)}
.bk-sec-head{display:flex;gap:11px;align-items:flex-start;margin-bottom:13px}
.bk-num{font-size:10px;font-weight:700;color:var(--accent);background:var(--accent-soft);
  border-radius:6px;padding:3px 6px;flex:none;letter-spacing:.5px}
.bk-sec-head b{display:block;font-size:13px;font-weight:600}
.bk-sec-head small{display:block;font-size:11px;color:var(--muted);margin-top:4px;line-height:1.6}
.bk-btn{width:100%;border:1px solid var(--line);background:var(--soft);color:var(--ink2);
  border-radius:9px;padding:10px 12px;font-size:12.5px;cursor:pointer;
  text-align:left;display:flex;align-items:center;gap:9px}
.bk-btn:hover{border-color:#D8D3CB;background:#fff;transform:translateY(-2px)}
.bk-btn:active{transform:scale(.985)}
.bk-btn.solid{background:var(--ink);border-color:var(--ink);color:#fff;justify-content:center;font-weight:600}
.bk-btn.solid:hover{background:#38342F}
.bk-btn .arrow{margin-left:auto;opacity:.5}
.bk-row{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin-top:9px}
.bk-radio{display:flex;gap:9px;align-items:flex-start;font-size:12px;color:var(--ink2);
  padding:8px 10px;border:1px solid var(--line);border-radius:9px;margin-bottom:7px;cursor:pointer;line-height:1.6}
.bk-radio:hover{background:var(--soft);transform:translateX(2px)}
.bk-radio input{margin-top:2px;accent-color:var(--accent)}
.bk-radio small{display:block;color:var(--muted);font-size:10.5px}
.bk-radio.on{border-color:var(--ink);background:var(--soft)}
.bk-file{font-size:11px;color:var(--muted);margin:9px 0 0;line-height:1.7;word-break:break-all}
.bk-snap{display:flex;align-items:center;gap:10px;border:1px solid var(--line);border-radius:9px;
  padding:9px 11px;margin-bottom:7px;background:var(--soft)}
.bk-snap:hover{background:#fff;transform:translateY(-2px)}
.sn-time{font-size:11.5px;color:var(--ink2);font-variant-numeric:tabular-nums}
.sn-meta{font-size:10.5px;color:var(--muted);margin-top:2px}
.sn-ops{margin-left:auto;display:flex;gap:5px;flex:none}
.sn-ops button{font-size:10.5px;padding:4px 8px;border:1px solid var(--line);
  border-radius:6px;background:#fff;color:var(--ink2);cursor:pointer}
.sn-ops button:hover{border-color:var(--ink);color:var(--ink)}
.bk-empty-snap{font-size:11.5px;color:var(--muted);padding:10px 0}
.bk-tip{font-size:11px;color:var(--muted);line-height:1.8;background:var(--accent-soft);
  border-radius:10px;padding:11px 13px;margin-top:4px}
.bk-tip b{color:var(--ink2)}
/* 紧凑排布：让导出 / 导入 / 快照三个操作尽量一屏可见 */
.bk-body{padding:2px 24px 16px}
.backup-modal .modal-head{padding-top:18px;padding-bottom:12px}
.bk-status{padding:11px 14px;margin-bottom:12px}
.bk-sec{padding:12px 14px;margin-bottom:10px}
.bk-sec-head{margin-bottom:10px}
.bk-btn{padding:9px 12px}
.bk-radio{padding:6px 10px;margin-bottom:6px}
.bk-file{margin:7px 0 0}
.bk-snap{padding:8px 10px;margin-bottom:6px}
.bk-tip{padding:9px 12px}
:is(.bk-status,.bk-sec,.hist-toolbar,.hist-group>.hist-row){
  animation:itemIn .48s var(--ease-out) backwards;animation-delay:calc(var(--i,0) * 45ms);
}
@media(max-width:720px){
  .bk-row{grid-template-columns:1fr}
  .bk-body{padding:4px 16px 18px}
}

/* ============================================================
   V2 · 光感 / 玻璃 / 编排动效（视觉升级层）
   保留原有骨架，只覆盖质感、层次、色彩与动画编排
   ============================================================ */
:root{
  --bg:#F3F2EF;
  --panel:rgba(255,255,255,.84);
  --soft:rgba(247,246,243,.72);
  --line:rgba(34,32,29,.075);
  --accent:#DB5B34;
  --accent-soft:rgba(219,91,52,.10);
  --grad:linear-gradient(135deg,#EA7143 0%,#C94728 100%);
  --grad-ink:linear-gradient(135deg,#2C2925,#171614);
  --cool:#5F8798;
  --glass:blur(18px) saturate(1.4);
  --lift:0 1px 2px rgba(30,28,24,.03), 0 18px 42px -24px rgba(30,28,24,.32);
  --lift-hi:0 2px 6px rgba(30,28,24,.05), 0 28px 58px -24px rgba(30,28,24,.38);
  --shadow:var(--lift);
  --side:#191817; --side2:#262320;
}

/* 环境光：双色柔光晕（跟随指针）+ 极细网格底纹 */
body{background:var(--bg);position:relative}
body::before{
  content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
  background:
    radial-gradient(540px circle at var(--gx,32vw) var(--gy,12vh), rgba(232,126,78,.17), transparent 64%),
    radial-gradient(640px circle at 88% 4%, rgba(95,135,152,.12), transparent 66%),
    radial-gradient(620px circle at 96% 88%, rgba(95,135,152,.10), transparent 68%),
    radial-gradient(760px circle at 6% 96%, rgba(232,126,78,.075), transparent 70%);
}
body::after{
  content:"";position:fixed;inset:0;z-index:0;pointer-events:none;opacity:.55;
  background-image:
    linear-gradient(rgba(34,32,29,.022) 1px,transparent 1px),
    linear-gradient(90deg,rgba(34,32,29,.022) 1px,transparent 1px);
  background-size:46px 46px;
  -webkit-mask-image:linear-gradient(180deg,rgba(0,0,0,.7),transparent 70%);
  mask-image:linear-gradient(180deg,rgba(0,0,0,.7),transparent 70%);
}
.app{position:relative;z-index:1}
@media(max-width:720px){ body::after{display:none} }

/* 侧栏：墨黑渐变 + 顶部暖光 */
.sidebar{
  background:
    radial-gradient(115% 38% at 8% -6%, rgba(232,126,78,.16), transparent 72%),
    linear-gradient(168deg,#1E1C1A 0%,#161514 56%,#191716 100%);
  border-right:1px solid rgba(255,255,255,.05);
}
.brand-mark{
  background:linear-gradient(145deg,#3B352F,#24211E);border:1px solid rgba(255,255,255,.08);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.1),0 10px 24px -12px rgba(0,0,0,.8);
}
.brand-name{font-weight:700;letter-spacing:2.8px}
.nav-item{border-radius:11px}
.nav-item.active{
  background:linear-gradient(100deg,rgba(232,126,78,.2),rgba(232,126,78,.05) 74%,transparent);
  color:#fff;box-shadow:inset 0 0 0 1px rgba(232,126,78,.14);
}
.nav-item.active:before{
  background:linear-gradient(180deg,#F7AE7C,#CE4E29);
  box-shadow:0 0 14px 1px rgba(235,120,70,.65);
}
.side-sep{background:linear-gradient(90deg,transparent,rgba(255,255,255,.11),transparent)}
.side-foot{border-top:1px solid rgba(255,255,255,.07)}
.profile{border-top:1px solid rgba(255,255,255,.07)}

/* 排版：更强的字重与字号对比 */
.eyebrow{
  display:flex;align-items:center;gap:9px;font-size:10px;letter-spacing:2.3px;
  font-weight:600;color:#9A948B;
}
.eyebrow:before{content:"";width:18px;height:1px;background:linear-gradient(90deg,var(--accent),transparent)}
h1{font-size:30px;font-weight:720;letter-spacing:-.9px}
.page-desc{color:#8B867E}

/* 顶栏：玻璃输入与渐变 CTA */
.search{
  background:rgba(255,255,255,.6);backdrop-filter:var(--glass);
  border:1px solid rgba(255,255,255,.9);border-radius:12px;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.75),0 6px 18px -12px rgba(30,28,24,.4);
}
.search:focus-within{
  border-color:rgba(219,91,52,.42);
  box-shadow:0 0 0 4px rgba(219,91,52,.11),0 8px 22px -12px rgba(219,91,52,.5);
}
.btn,.bk-btn,.chip{position:relative;overflow:hidden}
.btn{
  background:rgba(255,255,255,.66);border-color:rgba(255,255,255,.9);
  backdrop-filter:var(--glass);border-radius:11px;
}
.btn.primary{
  background:var(--grad);border-color:transparent;color:#fff;font-weight:650;
  box-shadow:0 9px 24px -10px rgba(201,71,40,.85),inset 0 1px 0 rgba(255,255,255,.3);
}
.btn.primary:hover{
  background:linear-gradient(135deg,#F07A4A,#D24F2C);
  box-shadow:0 14px 30px -10px rgba(201,71,40,.95),inset 0 1px 0 rgba(255,255,255,.36);
}
.btn.solid{background:var(--grad);border-color:transparent;box-shadow:0 8px 22px -10px rgba(201,71,40,.8)}
.btn.solid:hover{background:linear-gradient(135deg,#F07A4A,#D24F2C)}
.dropdown{
  background:rgba(255,255,255,.94);backdrop-filter:var(--glass);
  border-color:rgba(255,255,255,.9);box-shadow:0 20px 50px -18px rgba(30,28,24,.4);
}

/* 涟漪 */
.ripple{
  position:absolute;border-radius:50%;pointer-events:none;background:rgba(34,32,29,.13);
  transform:scale(0);animation:rippleGo .6s var(--ease-out) forwards;
}
.btn.primary .ripple,.btn.solid .ripple,.bk-btn.solid .ripple,.chip.on .ripple{background:rgba(255,255,255,.42)}
@keyframes rippleGo{to{transform:scale(2.8);opacity:0}}

/* KPI：玻璃卡 + 渐变数字 */
.kpi{
  background:linear-gradient(165deg,rgba(255,255,255,.94),rgba(255,255,255,.66));
  backdrop-filter:var(--glass);border:1px solid rgba(255,255,255,.92);
  border-radius:16px;box-shadow:var(--lift);
}
.kpi:before{
  content:"";position:absolute;left:12%;right:12%;top:0;height:1px;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.95),transparent);
}
.kpi:after{
  width:120px;height:120px;right:-36px;top:-40px;opacity:1;
  background:radial-gradient(circle,rgba(232,126,78,.2),transparent 68%);
}
.kpi:hover{box-shadow:var(--lift-hi);border-color:#fff}
.kpi-num{
  font-size:34px;font-weight:700;letter-spacing:-1.5px;
  background:linear-gradient(175deg,#25221F,#59534B);
  -webkit-background-clip:text;background-clip:text;color:transparent;
}
.kpi-num.warn{background:linear-gradient(175deg,#D95A31,#A93A20);-webkit-background-clip:text;background-clip:text;color:transparent}
.kpi-num.bad{background:linear-gradient(175deg,#C4402F,#8E2A1E);-webkit-background-clip:text;background-clip:text;color:transparent}
.kpi-ico{background:rgba(34,32,29,.045);border:1px solid rgba(255,255,255,.85)}

/* 筛选 */
.chip{
  background:rgba(255,255,255,.62);backdrop-filter:blur(10px);
  border-color:rgba(255,255,255,.9);box-shadow:0 3px 10px -7px rgba(30,28,24,.35);
}
.chip.on{background:var(--grad-ink);border-color:transparent;color:#fff;box-shadow:0 8px 20px -10px rgba(20,18,16,.8)}

/* 卡片：玻璃 + 顶部高光 + 指针光泽 */
.order-card,.kb-card,.hist-row,.hist-toolbar,.bk-sec,.bk-status,.empty{
  background:linear-gradient(160deg,rgba(255,255,255,.94),rgba(255,255,255,.72));
  backdrop-filter:var(--glass);
  border:1px solid rgba(255,255,255,.92);
  box-shadow:var(--lift);
}
.order-card{border-radius:15px}
.order-card:before{
  content:"";position:absolute;left:10%;right:10%;top:0;height:1px;z-index:3;pointer-events:none;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.95),transparent);
}
.order-card:after,.kb-card:after{
  content:"";position:absolute;inset:0;z-index:2;pointer-events:none;border-radius:inherit;
  background:radial-gradient(340px circle at var(--px,50%) var(--py,50%),rgba(232,126,78,.14),transparent 62%);
  opacity:0;transition:opacity .35s var(--ease);
}
.kb-card{position:relative;overflow:hidden;border-radius:13px}
.kb-card:after{background:radial-gradient(280px circle at var(--px,50%) var(--py,50%),rgba(232,126,78,.13),transparent 65%)}
.order-card:hover:after,.kb-card:hover:after{opacity:1}
.order-card:hover,.kb-card:hover,.hist-row:hover,.tl-row:hover{
  box-shadow:var(--lift-hi);border-color:#fff;
}
.hist-row,.tl-row{border-radius:13px}
[data-tilt]{
  transition:transform .13s ease-out,box-shadow .32s var(--ease),border-color .32s var(--ease),
             background-color .28s var(--ease),opacity .28s var(--ease);
}

/* 进度条：渐变 + 悬浮流光 */
.bar i,.kb-bar i{
  background:linear-gradient(90deg,#C94728,#F09A63);position:relative;overflow:hidden;
}
.bar i:after,.kb-bar i:after{
  content:"";position:absolute;inset:0;transform:translateX(-100%);
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.6),transparent);
}
.order-card:hover .bar i:after,.kb-card:hover .kb-bar i:after{animation:shimmer 1.8s var(--ease) infinite}
@keyframes shimmer{to{transform:translateX(100%)}}

/* 看板列 / 日期格 */
.kb-col{
  background:rgba(233,230,225,.62);border-color:rgba(255,255,255,.82);
  backdrop-filter:blur(10px);border-radius:16px;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.85),inset 0 -1px 0 rgba(34,32,29,.025);
}
.kb-col.over{
  background:rgba(219,91,52,.09);border-color:rgba(219,91,52,.32);
  box-shadow:inset 0 0 0 1px rgba(219,91,52,.18);
}
.day{background:rgba(255,255,255,.7);border-color:rgba(255,255,255,.9);backdrop-filter:blur(10px)}
.day.on{border-color:rgba(219,91,52,.4);box-shadow:0 8px 22px -12px rgba(219,91,52,.7)}

/* 提示条 / 表单 / 弹窗 / Toast */
.hint-bar{
  background:linear-gradient(100deg,rgba(219,91,52,.1),rgba(240,154,99,.05));
  border:1px solid rgba(219,91,52,.16);border-radius:12px;backdrop-filter:blur(8px);
}
.field input:focus,.field select:focus,.field textarea:focus{
  border-color:rgba(219,91,52,.45);box-shadow:0 0 0 4px rgba(219,91,52,.1);
  background:rgba(255,255,255,.95);
}
.backdrop{background:rgba(22,20,18,.4);backdrop-filter:blur(8px) saturate(1.2)}
.modal,.confirm{
  position:relative;
  background:linear-gradient(170deg,rgba(255,255,255,.985),rgba(249,248,245,.97));
  backdrop-filter:blur(28px);border:1px solid rgba(255,255,255,.9);
  box-shadow:0 32px 90px -24px rgba(20,18,15,.5),0 2px 8px rgba(20,18,15,.06);
}
.modal:before,.confirm:before{
  content:"";position:absolute;left:0;right:0;top:0;height:2px;z-index:2;pointer-events:none;
  background:var(--grad);border-radius:18px 18px 0 0;opacity:.92;
}
.toast{
  background:var(--grad-ink);border:1px solid rgba(255,255,255,.12);
  box-shadow:0 18px 46px -16px rgba(20,18,15,.6);
}
::-webkit-scrollbar{width:8px;height:8px}
::-webkit-scrollbar-thumb{
  background:rgba(34,32,29,.18);border:2px solid transparent;
  background-clip:padding-box;border-radius:9px;
}
::-webkit-scrollbar-thumb:hover{background:rgba(34,32,29,.32);background-clip:padding-box}

/* ---- 编排式动效：揭示入场 / 消散出场 ---- */
@keyframes revealIn{
  0%{opacity:0;transform:translateY(18px) scale(.985);filter:blur(8px);clip-path:inset(0 0 28% 0)}
  100%{opacity:1;transform:none;filter:blur(0);clip-path:inset(0 0 0 0)}
}
:is(.list>.order-card,.kb-col,.kb-list>.kb-card,.group>.tl-row,.kpi,.filters>.chip,
    .days>.day,.timeline,.hist-group>.hist-row,.bk-sec,.bk-status,.hist-toolbar){
  animation:revealIn .64s var(--ease-out) backwards;
  animation-delay:calc(var(--i,0) * 55ms);
}
@keyframes viewIn2{
  0%{opacity:0;transform:translateY(12px) scale(.994);filter:blur(6px)}
  100%{opacity:1;transform:none;filter:blur(0)}
}
.content{animation:viewIn2 .46s var(--ease-out) backwards}
.content.quiet{animation-duration:.18s}
.content.quiet :is(.list>.order-card,.kb-col,.kb-list>.kb-card,.group>.tl-row,.days>.day,.timeline){
  animation-duration:.16s;animation-delay:0ms;
}
@keyframes sideIn{from{opacity:0;transform:translateX(-24px);filter:blur(8px)}to{opacity:1;transform:none;filter:blur(0)}}
@keyframes mainIn{from{opacity:0;transform:translateY(14px);filter:blur(6px)}to{opacity:1;transform:none;filter:blur(0)}}
@keyframes titleIn{from{opacity:0;transform:translateY(-10px);filter:blur(7px)}to{opacity:1;transform:none;filter:blur(0)}}
@keyframes titleSwap{from{opacity:0;transform:translateY(-9px);filter:blur(6px)}to{opacity:1;transform:none;filter:blur(0)}}
h1.title-swap{animation:titleSwap .44s var(--ease-out) backwards}
@keyframes numIn{from{opacity:0;transform:translateY(12px);filter:blur(5px)}to{opacity:1;transform:none;filter:blur(0)}}
@keyframes itemIn{from{opacity:0;transform:translateY(13px);filter:blur(5px)}to{opacity:1;transform:none;filter:blur(0)}}
@keyframes modalIn{
  0%{opacity:0;transform:translateY(26px) scale(.94);filter:blur(10px)}
  100%{opacity:1;transform:none;filter:blur(0)}
}
@keyframes modalOut{to{opacity:0;transform:translateY(12px) scale(.975);filter:blur(5px)}}
.backdrop.open .modal,.backdrop.open .confirm{animation:modalIn .48s var(--ease-spring) backwards}
@keyframes slideDown{from{opacity:0;transform:translateY(-11px);filter:blur(5px)}to{opacity:1;transform:none;filter:blur(0)}}
@keyframes pop{from{opacity:0;transform:translateY(-9px) scale(.95);filter:blur(4px)}to{opacity:1;transform:none;filter:blur(0)}}

/* ============================================================
   V3 · 纯白主题 / 极简导航 / 彩虹细线悬停
   覆盖在前面所有样式之后，只调整色彩、层次与新的悬停层
   ============================================================ */
:root{
  --bg:#FFFFFF; --panel:#FFFFFF; --soft:#FAFAF9; --line:#EBEBE8;
  --ink:#1C1C1A; --ink2:#5A5A54; --muted:#9A9A93;
  --accent:#D75A34; --accent-soft:rgba(215,90,52,.075);
  --side:#FFFFFF; --side2:#F5F5F3; --side-muted:#A2A29A;
  --grad:linear-gradient(135deg,#2C2B28,#141413);
  --grad-ink:linear-gradient(135deg,#2C2B28,#141413);
  --glass:blur(10px) saturate(1.04);
  --lift:0 1px 2px rgba(28,28,26,.025), 0 12px 32px -22px rgba(28,28,26,.22);
  --lift-hi:0 2px 8px rgba(28,28,26,.045), 0 22px 48px -22px rgba(28,28,26,.28);
  --shadow:var(--lift);
}
body{background:#FFFFFF}
body::before{
  background:
    radial-gradient(560px circle at var(--gx,32vw) var(--gy,12vh), rgba(120,150,220,.05), transparent 66%),
    radial-gradient(620px circle at 88% 4%, rgba(90,170,190,.035), transparent 66%),
    radial-gradient(700px circle at 6% 96%, rgba(230,150,110,.035), transparent 70%);
}
body::after{
  opacity:.4;
  background-image:
    linear-gradient(rgba(30,30,28,.015) 1px,transparent 1px),
    linear-gradient(90deg,rgba(30,30,28,.015) 1px,transparent 1px);
}

/* ---------- 侧栏：纯白 + 极简文字导航 ---------- */
.sidebar{
  background:#FFFFFF;color:var(--ink);
  border-right:1px solid #EFEFEC;
}
.brand-mark{
  background:#FAFAF9;border:1px solid #EAEAE7;color:#2C2C29;
  box-shadow:none;
}
.brand-name{color:var(--ink)}
.brand-sub{color:#B2B2AA}
.nav-label{color:#B4B4AC;font-size:9.5px;letter-spacing:2.2px}
.nav-item{
  color:#8C8C85;background:transparent;border-radius:9px;
  padding:9px 12px;font-size:12.5px;font-weight:500;box-shadow:none;
}
.nav-item svg{display:none}
.nav-item:hover{background:#F7F7F5;color:var(--ink);transform:translateX(2px)}
.nav-item.active{
  background:#F4F4F2;color:var(--ink);font-weight:650;box-shadow:none;
}
.nav-item.active:before{
  content:"";position:absolute;left:3px;top:50%;bottom:auto;
  width:5px;height:5px;border-radius:50%;background:#D75A34;
  transform:translateY(-50%);box-shadow:none;animation:none;
}
.nav-count{color:#B8B8B0;font-weight:400;font-size:10.5px}
.nav-item.active .nav-count{color:#9C9C94}
.side-sep{background:#F1F1EE;margin:20px 10px 16px}
.ss-row{color:#8C8C85}
.ss-num{color:var(--ink)}
.ss-bar{background:#F0F0ED}
.side-foot{border-top:1px solid #F1F1EE;color:#A6A69E}
.side-foot b{color:#6E6E67}
.quit{border:1px solid #EAEAE7;color:#8C8C85;background:#fff}
.quit:hover{color:var(--ink);border-color:#D8D8D2;background:#F7F7F5}
.profile{border-top:1px solid #F1F1EE}
.avatar{background:#F5F5F3;border:1px solid #EAEAE7;color:#8C8C85}
.avatar:hover{border-color:#D8D8D2;box-shadow:0 6px 18px rgba(0,0,0,.08)}
.avatar:after{background:rgba(255,255,255,.58)}
.avatar .cam{color:#3A3A36}
.profile-name{color:var(--ink)}
.profile-name:hover{color:var(--accent);border-bottom-color:#D8D8D2}
.profile-sub{color:#A6A69E}
.name-input{background:#fff;border:1px solid #D8D8D2;color:var(--ink)}
.name-input:focus{box-shadow:0 0 0 3px rgba(215,90,52,.12)}

/* ---------- 主区：白卡、细线、克制的深墨强调 ---------- */
.eyebrow{color:#A6A69E}
.eyebrow:before{background:linear-gradient(90deg,#D8D8D2,transparent)}
.page-desc{color:#9A9A93}
.search{
  background:#FFFFFF;border:1px solid var(--line);box-shadow:none;
  backdrop-filter:none;border-radius:11px;
}
.search:focus-within{border-color:rgba(215,90,52,.35);box-shadow:0 0 0 3px rgba(215,90,52,.08)}
.btn{
  background:#FFFFFF;border-color:var(--line);color:var(--ink2);
  backdrop-filter:none;border-radius:10px;box-shadow:none;
}
.btn:hover{border-color:#D8D8D2;box-shadow:var(--lift)}
.btn.primary,.btn.solid{
  background:var(--grad);border-color:transparent;color:#fff;
  box-shadow:0 8px 20px -12px rgba(20,20,18,.8);
}
.btn.primary:hover,.btn.solid:hover{
  background:linear-gradient(135deg,#3A3834,#111110);
  box-shadow:0 14px 28px -12px rgba(20,20,18,.85);
}
.btn.danger-solid{background:#C4402F;border-color:#C4402F}
.dropdown{background:#fff;border-color:var(--line);box-shadow:0 20px 50px -18px rgba(28,28,26,.2);backdrop-filter:none}
.dropdown button:hover{background:#F7F7F5}
.kpi{
  background:#FFFFFF;border:1px solid var(--line);border-radius:15px;
  box-shadow:var(--lift);backdrop-filter:none;
}
.kpi:before{background:linear-gradient(90deg,transparent,#F3F3F0,transparent)}
.kpi:after{background:radial-gradient(circle,rgba(120,150,220,.075),transparent 68%)}
.kpi:hover{box-shadow:var(--lift-hi);border-color:#E4E4E0}
.kpi-ico{background:#F7F7F5;border:1px solid #F0F0ED;color:#9A9A93}
.kpi-num,.kpi-num.warn,.kpi-num.bad{
  background:none;-webkit-background-clip:border-box;background-clip:border-box;
  -webkit-text-fill-color:currentColor;color:var(--ink);
}
.kpi-num.warn{color:var(--accent)}
.kpi-num.bad{color:var(--danger)}
.kpi-sub{color:#9A9A93}
.chip{
  background:#FFFFFF;border-color:var(--line);box-shadow:none;backdrop-filter:none;
}
.chip:hover{border-color:#D8D8D2}
.chip.on{background:var(--grad-ink);border-color:transparent;box-shadow:0 7px 18px -10px rgba(20,20,18,.7)}
.result-count{color:#9A9A93}
.order-card,.kb-card,.hist-row,.hist-toolbar,.bk-sec,.bk-status,.empty,.tl-row{
  background:#FFFFFF;border:1px solid var(--line);
  box-shadow:var(--lift);backdrop-filter:none;
}
.order-card:before,.kb-card:before{background:linear-gradient(90deg,transparent,#F3F3F0,transparent)}
.order-card:after,.kb-card:after{background:radial-gradient(340px circle at var(--px,50%) var(--py,50%),rgba(120,150,220,.1),transparent 62%)}
.order-card:hover,.kb-card:hover,.hist-row:hover,.tl-row:hover{box-shadow:var(--lift-hi);border-color:#E4E4E0}
.kb-col{background:#FAFAF9;border-color:#F0F0ED;border-radius:15px;backdrop-filter:none;box-shadow:none}
.kb-col.over{background:rgba(215,90,52,.055);border-color:rgba(215,90,52,.22);box-shadow:none}
.day{background:#FFFFFF;border-color:var(--line);backdrop-filter:none}
.day.on{border-color:rgba(215,90,52,.35);box-shadow:0 8px 22px -14px rgba(215,90,52,.5)}
.hint-bar{
  background:#FAFAF9;border:1px solid var(--line);color:#7A7A73;backdrop-filter:none;
}
.hint-bar button{color:var(--accent)}
.field input,.field select,.field textarea{background:#FFFFFF;border-color:var(--line)}
.field input:focus,.field select:focus,.field textarea:focus{
  border-color:rgba(215,90,52,.4);box-shadow:0 0 0 3px rgba(215,90,52,.08);background:#fff;
}
.backdrop{background:rgba(248,248,246,.74);backdrop-filter:blur(9px)}
.modal,.confirm{
  background:#FFFFFF;border:1px solid #F0F0ED;backdrop-filter:none;
  box-shadow:0 30px 84px -28px rgba(28,28,26,.32),0 2px 10px rgba(28,28,26,.05);
}
.modal:before,.confirm:before{
  height:2px;opacity:.7;
  background:linear-gradient(90deg,#FF7FA1,#FFC978,#8ADBAE,#77C9F0,#B79BFF);
}
.modal-head h2,.confirm h3{color:var(--ink)}
.modal-head p{color:#9A9A93}
.x{color:#9A9A93}
.x:hover{background:#F7F7F5}
.op{color:#9A9A93}
.op:hover{background:#F7F7F5}
.range-wrap input[type=range]{accent-color:var(--accent)}
.bk-btn{background:#FFFFFF;border-color:var(--line);color:var(--ink2)}
.bk-btn:hover{background:#FAFAF9;border-color:#D8D8D2}
.bk-btn.solid{background:var(--grad);border-color:transparent;color:#fff}
.bk-btn.solid:hover{background:#33322F}
.bk-ico{background:var(--grad-ink);color:#fff}
.bk-num{background:#F4F4F2;color:var(--ink2)}
.bk-radio.on{border-color:#D8D8D2;background:#FAFAF9}
.bk-tip{background:#FAFAF9;color:#8C8C85;border:1px solid var(--line)}
.bk-tip b{color:var(--ink2)}
.sn-ops button{background:#fff;border-color:var(--line)}
.sn-ops button:hover{border-color:#D8D8D2;color:var(--ink)}
.hr-note{background:#FAFAF9}
.empty{border:1px dashed #E4E4E0}
.plat{
  display:inline-flex;align-items:center;height:18px;padding:0 7px;border-radius:5px;
  background:#F6F6F4;border:1px solid #EDEDEA;color:#7C7C75;
  font-size:10.5px;font-weight:550;white-space:nowrap;
}
::-webkit-scrollbar-thumb{background:#DEDED9;border-color:#FFFFFF}

/* ---------- 彩虹细线悬停层：只保留贴边一圈细线，缓慢流动 ---------- */
@property --rb-a{syntax:"<angle>";inherits:false;initial-value:0deg}
@keyframes rbFlow{to{--rb-a:360deg}}
.rb-halo{
  position:fixed;left:0;top:0;width:0;height:0;z-index:9998;pointer-events:none;
  opacity:0;border-radius:14px;--rb-x:50%;--rb-y:50%;
  transition:opacity .3s var(--ease), left .3s var(--ease-out), top .3s var(--ease-out),
             width .3s var(--ease-out), height .3s var(--ease-out), border-radius .3s var(--ease-out);
}
.rb-halo.on{opacity:1}
.rb-halo i{position:absolute;border-radius:inherit;display:block;pointer-events:none}
.rb-halo .rb-lines{
  inset:0;padding:3px;
  background:repeating-conic-gradient(from var(--rb-a) at var(--rb-x) var(--rb-y),
    transparent 0deg 11deg, rgba(255,120,150,.9) 11deg 12deg,
    transparent 12deg 23deg, rgba(240,190,110,.85) 23deg 24deg,
    transparent 24deg 35deg, rgba(110,195,160,.85) 35deg 36deg,
    transparent 36deg 47deg, rgba(105,180,235,.85) 47deg 48deg,
    transparent 48deg 59deg, rgba(170,145,235,.85) 59deg 60deg);
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
  -webkit-mask-composite:xor;
  mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
  mask-composite:exclude;
  animation:rbFlow 16s linear infinite;
}
@media(prefers-reduced-motion:reduce){
  .rb-halo .rb-lines{animation:none}
}
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-mark">
        <svg width="21" height="21" viewBox="0 0 32 32" fill="none">
          <path d="M8 4.5h11l5 5V27H8z" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>
          <path d="M19 4.5v5h5" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>
          <path d="M12 18.5c2.6-4.2 5.6 2 8.8-2.4" stroke="#E07A55" stroke-width="1.8" stroke-linecap="round"/>
          <path d="M12 22.5h6" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" opacity=".55"/>
        </svg>
      </div>
      <div><div class="brand-name">稿序</div><div class="brand-sub">DRAFT FLOW</div></div>
    </div>

    <div class="nav-label">工作区</div>
    <nav class="nav" id="nav">
      <button class="nav-item active" data-view="list">
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M3 3.5h10M3 8h10M3 12.5h10" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>
        稿件清单 <span class="nav-count" id="navCount">0</span>
      </button>
      <button class="nav-item" data-view="board">
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none"><rect x="2" y="2.5" width="3.4" height="11" rx="1" stroke="currentColor" stroke-width="1.4"/><rect x="6.4" y="2.5" width="3.4" height="7.5" rx="1" stroke="currentColor" stroke-width="1.4"/><rect x="10.8" y="2.5" width="3.2" height="9.5" rx="1" stroke="currentColor" stroke-width="1.4"/></svg>
        看板排单
      </button>
      <button class="nav-item" data-view="timeline">
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none"><rect x="2" y="3" width="12" height="10.5" rx="1.6" stroke="currentColor" stroke-width="1.4"/><path d="M2 6.2h12M5.5 2v2.2M10.5 2v2.2" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/><circle cx="5.4" cy="9.4" r=".9" fill="#E07A55"/></svg>
        交稿排期
      </button>
      <button class="nav-item" data-view="history">
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M8 2.2a5.8 5.8 0 1 1-5.7 6.9" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/><path d="M2.2 6.2l.2 2.9 2.8-.4" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/><path d="M8 5.2V8l2 1.3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>
        历史订单 <span class="nav-count" id="historyCount">0</span>
      </button>
    </nav>

    <div class="side-sep"></div>
    <div class="nav-label">状态概览</div>
    <div class="side-stats" id="sideStats"></div>

    <div class="profile">
      <div class="avatar" id="avatarBox" data-act="avatar" title="点击更换头像">
        <span id="avatarVisual"><svg width="20" height="20" viewBox="0 0 20 20" fill="none"><circle cx="10" cy="7" r="3.2" stroke="currentColor" stroke-width="1.4"/><path d="M3.6 17c.6-3.2 3-5 6.4-5s5.8 1.8 6.4 5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg></span>
        <svg class="cam" width="15" height="15" viewBox="0 0 16 16" fill="none">
          <path d="M2 5.6h2.4l1-1.5h5.2l1 1.5H14v7.4H2z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>
          <circle cx="8" cy="9.2" r="2.2" stroke="currentColor" stroke-width="1.3"/>
        </svg>
      </div>
      <div class="profile-info">
        <div class="profile-name" id="profileName" data-act="rename" title="点击修改名字">画师</div>
        <div class="profile-sub" id="profileSub">我的工作台 · 点击改名 / 换头像</div>
      </div>
      <input type="file" id="avatarFile" accept="image/*" hidden>
    </div>

    <div class="side-foot">
      <span class="live-dot"></span><b>仅存本机</b>，无需联网<br>
      <span id="fileHint">data.json</span><br>
      <button class="quit" data-act="backup" style="margin-right:6px">备份与迁移</button>
      <button class="quit" data-act="quit">退出应用</button>
    </div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div>
        <div class="eyebrow" id="todayLabel"></div>
        <h1 id="pageTitle">稿件清单</h1>
        <p class="page-desc" id="pageDesc"></p>
      </div>
      <div class="top-actions">
        <div class="search">
          <svg width="15" height="15" viewBox="0 0 16 16" fill="none"><circle cx="7.1" cy="7.1" r="4.6" stroke="currentColor" stroke-width="1.5"/><path d="M10.6 10.6L14 14" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>
          <input id="search" placeholder="搜索稿件 / 客户 / 平台 / 备注" autocomplete="off">
        </div>
        <button class="btn primary" data-act="new"><span style="font-size:16px;line-height:1">+</span> 新建稿件</button>
        <div class="menu-wrap">
          <button class="btn icon" data-act="more" title="更多">···</button>
          <div class="dropdown" id="moreMenu">
            <button data-act="backup">备份与迁移 · 换电脑用</button>
            <button data-act="export-csv">导出 CSV 排单表</button>
            <button data-act="export-history-csv">导出历史订单 CSV</button>
            <div class="sep"></div>
            <button data-act="sample">载入示例数据</button>
            <button data-act="clear" class="danger">清空全部数据</button>
            <div class="sep"></div>
            <button data-act="quit">退出应用</button>
          </div>
        </div>
      </div>
    </header>

    <section class="kpis" id="kpis"></section>
    <section class="filters" id="filters"></section>
    <div id="hint"></div>
    <section class="content" id="content"></section>
  </main>
</div>

<div class="backdrop" id="modalLayer">
  <div class="modal" role="dialog">
    <div class="modal-head">
      <div><h2 id="modalTitle">新建稿件</h2><p>把这条稿子排进你的工作节奏里</p></div>
      <button class="x" data-act="close-modal">×</button>
    </div>
    <form class="form" id="form">
      <div class="field full"><label>稿件名称 <span class="req">*</span></label><input id="f-title" maxlength="80" placeholder="例：《山海拾遗》封面插画" required></div>
      <div class="field"><label>客户 / 项目</label><input id="f-client" maxlength="60" placeholder="例：星野文化"></div>
      <div class="field"><label>平台</label>
        <input id="f-platform" list="platformList" maxlength="40" placeholder="例：米画师 / 私人约稿" autocomplete="off">
        <datalist id="platformList">
          <option value="米画师"></option><option value="画加"></option><option value="约稿吧"></option>
          <option value="B站工坊"></option><option value="涂鸦王国"></option><option value="站酷"></option>
          <option value="Lofter"></option><option value="小红书"></option><option value="微博"></option>
          <option value="Pixiv"></option><option value="ArtStation"></option><option value="淘宝"></option>
          <option value="QQ / 微信"></option><option value="私人约稿"></option><option value="朋友介绍"></option>
        </datalist>
      </div>
      <div class="field"><label>稿件类型</label><select id="f-type"></select></div>
      <div class="field"><label>交稿日期</label><input id="f-due" type="date"></div>
      <div class="field"><label>优先级</label><select id="f-priority"></select></div>
      <div class="field"><label>当前状态</label><select id="f-status"></select></div>
      <div class="field full">
        <label>完成进度</label>
        <div class="range-wrap"><input id="f-progress" type="range" min="0" max="100" step="5" value="0"><b id="progressVal">0%</b></div>
      </div>
      <div class="field full"><label>备注</label><textarea id="f-note" maxlength="500" placeholder="沟通要点、修改意见、交付要求…"></textarea></div>
    </form>
    <div class="modal-foot">
      <span class="left" id="modalFootHint">数据自动保存到本机</span>
      <button class="btn" data-act="close-modal">取消</button>
      <button class="btn solid" data-act="save">保存稿件</button>
    </div>
  </div>
</div>

<div class="backdrop" id="confirmLayer">
  <div class="confirm" role="dialog">
    <h3 id="confirmTitle">确认操作</h3>
    <p id="confirmText"></p>
    <div class="modal-foot">
      <button class="btn" data-act="confirm-cancel">取消</button>
      <button class="btn danger-solid" data-act="confirm-ok">确认</button>
    </div>
  </div>
</div>

<div class="backdrop" id="backupLayer">
  <div class="modal backup-modal" role="dialog">
    <div class="modal-head">
      <div><h2>备份与迁移</h2><p>换电脑时，导出一份文件就能带走全部历史订单</p></div>
      <button class="x" data-act="close-backup">×</button>
    </div>
    <div class="bk-body">
      <div class="bk-status">
        <span class="bk-ico"><svg width="17" height="17" viewBox="0 0 20 20" fill="none"><path d="M4 6.5h12v9.5H4z" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><path d="M4 6.5L6 3h8l2 3.5M8.5 10h3" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round" stroke-linecap="round"/></svg></span>
        <div class="bk-txt" id="bkSummary">正在读取本机数据…</div>
        <span class="bk-last" id="bkLast"></span>
      </div>

      <section class="bk-sec">
        <div class="bk-sec-head"><span class="bk-num">01</span><div><b>一键导出 · 换电脑带走</b><small>含全部订单、平台、创建 / 修改 / 完成时间、交稿日期、备注、头像与名字</small></div></div>
        <button class="bk-btn solid" data-act="backup-export">↓ 导出完整备份（.json）</button>
        <div class="bk-row">
          <button class="bk-btn" data-act="export-history-csv">历史订单 CSV<span class="arrow">→</span></button>
          <button class="bk-btn" data-act="export-all-csv">全部订单 CSV<span class="arrow">→</span></button>
        </div>
      </section>

      <section class="bk-sec">
        <div class="bk-sec-head"><span class="bk-num">02</span><div><b>导入备份 · 换电脑还原</b><small>导入前会自动留存当前数据的快照，随时可以恢复</small></div></div>
        <label class="bk-radio on"><input type="radio" name="bkMode" value="replace" checked><span><b>覆盖导入 · 换电脑还原</b><small>用备份文件完整替换当前排单，平台、原始时间与备注原样保留</small></span></label>
        <label class="bk-radio"><input type="radio" name="bkMode" value="merge"><span><b>合并导入 · 追加历史单</b><small>保留现有订单，按订单编号去重，同一条取更新时间较新的版本</small></span></label>
        <button class="bk-btn" data-act="backup-import">↑ 选择备份文件并导入</button>
        <input type="file" id="backupFile" accept=".json,application/json" hidden>
        <p class="bk-file" id="bkFileHint">支持本工具导出的 .json、旧版 JSON 备份，或纯订单数组。</p>
      </section>

      <section class="bk-sec">
        <div class="bk-sec-head"><span class="bk-num">03</span><div><b>本机快照</b><small>保存在应用目录 backups/ 下，最多保留 12 份；覆盖、清空、导入前都会自动留存</small></div></div>
        <div id="bkSnapshots"><div class="bk-empty-snap">正在读取快照…</div></div>
        <button class="bk-btn" data-act="backup-snapshot">＋ 立即创建一份快照</button>
      </section>

      <div class="bk-tip"><b>迁移步骤：</b>旧电脑点「导出完整备份」→ 把 .json 文件拷到新电脑 → 新电脑打开稿序，点「选择备份文件并导入」并选「覆盖导入」。历史订单的平台、创建时间、修改时间、完成时间、交稿日期与备注都会原样保留。</div>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>
<div class="rb-halo" id="rbHalo" aria-hidden="true"><i class="rb-lines"></i></div>

<script>
(function(){
"use strict";

const STATUSES = ["待开始","进行中","待审核","已完成"];
const PRIORITIES = ["普通","紧急","加急"];
const TYPES = ["封面插画","内页插画","角色设定","分镜","条漫","海报","商业插画","其他"];
const TYPE_COLORS = {"封面插画":"#D25632","内页插画":"#7C6BA8","角色设定":"#3E7C8C","分镜":"#B7832F","条漫":"#5B7F52","海报":"#B0506A","商业插画":"#4A6B9E","其他":"#8B867E"};
const STATUS_COLORS = {"待开始":"#9A958C","进行中":"#D25632","待审核":"#BE8B33","已完成":"#4E7B60"};
const WEEK = ["周日","周一","周二","周三","周四","周五","周六"];
const VIEW_META = {
  list:{title:"稿件清单",desc:"所有画稿一目了然，按交稿日期由近到远排列"},
  board:{title:"看板排单",desc:"拖动卡片即可推进状态，适合每天开工前梳理"},
  timeline:{title:"交稿排期",desc:"按日期铺开未来两周的工作量，避免撞档"},
  history:{title:"历史订单",desc:"已交付的稿件按完成月份归档，含创建时间、完成时间、交稿日期与备注"}
};

let S = {orders:[],view:"list",q:"",status:"全部",day:null,sample:false,editing:null,pendingConfirm:null,profile:{name:"画师",avatar:""},backup:{}};
let dragId = null;
const initView = new URLSearchParams(location.search).get("view");
if(initView && VIEW_META[initView]) S.view = initView;
function setView(v){
  if(v === "history"){ S.status = "全部"; S.day = null; }
  S.view = v; S.day = null; render();
  const h = $("pageTitle");
  h.style.animation = "none"; void h.offsetWidth; h.style.animation = "";
  try{ history.replaceState(null, "", "?view=" + v); }catch(err){}
}

const $ = id => document.getElementById(id);
const esc = s => String(s == null ? "" : s)
  .replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")
  .replace(/"/g,"&quot;").replace(/\u0027/g,"&#39;");

async function api(path, opts){
  const o = Object.assign({headers:{"Content-Type":"application/json"}}, opts || {});
  const r = await fetch("/api" + path, o);
  if(!r.ok) throw new Error("请求失败 " + r.status);
  return r.json();
}
function toast(msg){
  const t = $("toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(t._timer); t._timer = setTimeout(()=>t.classList.remove("show"), 2200);
}

/* ---------- 动效辅助 ---------- */
function closeLayer(id, done){
  const l = $(id);
  if(!l.classList.contains("open")){ if(done) done(); return; }
  if(l.classList.contains("closing")) return;
  l.classList.add("closing");
  setTimeout(()=>{
    if(!l.classList.contains("closing")) return;  /* 期间又被打开则放弃关闭 */
    l.classList.remove("open","closing");
    if(done) done();
  }, 190);
}
function stagger(){
  [".kpi",".filters > .chip",".days > .day",".timeline",".list > .order-card",".kb-col",".kb-list > .kb-card",".group > .tl-row",".hist-group > .hist-row",".bk-sec",".bk-status",".hist-toolbar"].forEach(sel=>{
    document.querySelectorAll(sel).forEach((el,i)=>el.style.setProperty("--i", Math.min(i,14)));
  });
}
let lastNums = null;
function animateNums(values){
  const els = document.querySelectorAll(".kpi-num");
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if(reduce || !lastNums){
    els.forEach((el,i)=>{ el.textContent = values[i]; });
    lastNums = values.slice(); return;
  }
  els.forEach((el,i)=>{
    const from = lastNums[i], to = values[i];
    if(from === to){ el.textContent = to; return; }
    const t0 = performance.now(), dur = 540;
    const step = t => {
      const p = Math.min(1,(t-t0)/dur), e = 1 - Math.pow(1-p,3);
      el.textContent = Math.round(from + (to-from)*e);
      if(p < 1) requestAnimationFrame(step); else el.textContent = to;
    };
    requestAnimationFrame(step);
  });
  lastNums = values.slice();
}

/* ---------- 左下角资料卡 ---------- */
function renderProfile(){
  const p = S.profile || {};
  $("avatarVisual").innerHTML = p.avatar
    ? '<img src="' + esc(p.avatar) + '" alt="头像">'
    : '<svg width="20" height="20" viewBox="0 0 20 20" fill="none"><circle cx="10" cy="7" r="3.2" stroke="currentColor" stroke-width="1.4"/><path d="M3.6 17c.6-3.2 3-5 6.4-5s5.8 1.8 6.4 5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>';
  $("profileName").textContent = p.name || "画师";
  $("profileSub").textContent = "我的工作台 · 点击改名 / 换头像";
}
async function saveProfile(patch){
  try{
    const d = await api("/profile",{method:"POST",body:JSON.stringify(patch)});
    S.profile = d.profile; renderProfile(); toast("已保存");
  }catch(e){ toast("保存失败：" + e.message); }
}
function editProfileName(){
  const el = $("profileName");
  if(el.querySelector("input")) return;
  const cur = (S.profile && S.profile.name) || "画师";
  el.innerHTML = '<input class="name-input" id="nameInput" maxlength="24" value="' + esc(cur) + '">';
  const inp = $("nameInput");
  inp.focus(); inp.select();
  let done = false;
  const finish = async ok => {
    if(done) return; done = true;
    const v = inp.value.trim() || "画师";
    if(ok && v !== cur) await saveProfile({name:v});
    else renderProfile();
  };
  inp.addEventListener("keydown", e=>{
    if(e.key === "Enter"){ e.preventDefault(); finish(true); }
    else if(e.key === "Escape"){ e.preventDefault(); finish(false); }
  });
  inp.addEventListener("blur", ()=>finish(true));
}
function today0(){ const d = new Date(); d.setHours(0,0,0,0); return d; }
function dObj(s){ if(!s) return null; const p = s.split("-").map(Number); if(p.length<3) return null; return new Date(p[0],p[1]-1,p[2]); }
function diffDays(s){ const d = dObj(s); return d ? Math.round((d - today0())/86400000) : null; }
function fmtDue(s){ const d = dObj(s); return d ? (d.getMonth()+1) + "月" + d.getDate() + "日" : "未排期"; }
function iso(d){ return d.getFullYear() + "-" + String(d.getMonth()+1).padStart(2,"0") + "-" + String(d.getDate()).padStart(2,"0"); }
function dueInfo(o){
  const n = diffDays(o.due);
  if(o.status === "已完成") return {txt:"已交付",cls:""};
  if(n === null) return {txt:"待定",cls:""};
  if(n < 0) return {txt:"逾期 " + (-n) + " 天",cls:"late"};
  if(n === 0) return {txt:"今天交稿",cls:"today"};
  if(n === 1) return {txt:"明天交稿",cls:"today"};
  return {txt:"还剩 " + n + " 天",cls:""};
}
function color(o){ return TYPE_COLORS[o.type] || TYPE_COLORS["其他"]; }
function coverChar(o){ return (o.type || "稿").slice(0,1); }
function priTag(p){ return p === "普通" ? "" : '<span class="pri pri-' + esc(p) + '">' + esc(p) + "</span>"; }
function pill(s){ return '<span class="pill s-' + esc(s) + '">' + esc(s) + "</span>"; }

/* ---------- 统计 ---------- */
function metrics(){
  const all = S.orders;
  const open = all.filter(o=>o.status !== "已完成");
  const t = today0();
  const in7 = open.filter(o=>{ const n=diffDays(o.due); return n!==null && n>=0 && n<=7; }).length;
  const late = open.filter(o=>{ const n=diffDays(o.due); return n!==null && n<0; }).length;
  return {total:all.length,doing:all.filter(o=>o.status==="进行中").length,in7:in7,late:late,open:open.length};
}
function renderKPIs(){
  const m = metrics();
  const ico = (p) => '<svg width="15" height="15" viewBox="0 0 16 16" fill="none">' + p + "</svg>";
  const items = [
    {label:"稿件总数",num:m.total,sub:"已归档 " + (m.total-m.open) + " 条",cls:"",i:ico('<rect x="2.5" y="2.5" width="11" height="11" rx="2" stroke="currentColor" stroke-width="1.3"/><path d="M5.5 6h5M5.5 9h5M5.5 11.5h3" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>')},
    {label:"进行中",num:m.doing,sub:"正在手上的活儿",cls:"warn",i:ico('<circle cx="8" cy="8" r="5.3" stroke="currentColor" stroke-width="1.3"/><path d="M8 5v3.3l2.2 1.3" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>')},
    {label:"7 天内待交",num:m.in7,sub:"提前留出收尾时间",cls:"",i:ico('<rect x="2" y="3" width="12" height="10.5" rx="1.6" stroke="currentColor" stroke-width="1.3"/><path d="M2 6.2h12M5.5 2v2.2M10.5 2v2.2" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>')},
    {label:"已逾期",num:m.late,sub:m.late ? "建议优先处理" : "节奏保持得不错",cls:m.late?"bad":"",i:ico('<path d="M8 2.4l5.6 10H2.4z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M8 6.2v3M8 11.2v.1" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>')}
  ];
  $("kpis").innerHTML = items.map((k,i) =>
    '<div class="kpi"><div class="kpi-top"><span>' + k.label + '</span><span class="kpi-ico">' + k.i + '</span></div>' +
    '<div class="kpi-num ' + k.cls + '">' + (lastNums ? lastNums[i] : k.num) + '</div><div class="kpi-sub">' + k.sub + "</div></div>"
  ).join("");
  animateNums(items.map(k=>k.num));
}
function renderSide(){
  $("navCount").textContent = S.orders.length;
  $("historyCount").textContent = S.orders.filter(o=>o.status==="已完成").length;
  $("sideStats").innerHTML = STATUSES.map(s=>{
    const n = S.orders.filter(o=>o.status===s).length;
    const w = S.orders.length ? Math.round(n/S.orders.length*100) : 0;
    return '<div><div class="ss-row"><span class="ss-dot" style="background:' + STATUS_COLORS[s] + '"></span>' + s +
      '<span class="ss-num">' + n + '</span></div><div class="ss-bar"><i style="width:' + w + '%;background:' + STATUS_COLORS[s] + '"></i></div></div>';
  }).join("");
}
function renderHeader(){
  const d = new Date();
  $("todayLabel").textContent = d.getFullYear() + " / " + String(d.getMonth()+1).padStart(2,"0") + " / " + String(d.getDate()).padStart(2,"0") + "　" + WEEK[d.getDay()];
  const m = metrics();
  $("pageTitle").textContent = VIEW_META[S.view].title;
  $("pageDesc").textContent = VIEW_META[S.view].desc + " · 共 " + m.total + " 条排单";
  document.querySelectorAll("#nav .nav-item").forEach(b=>b.classList.toggle("active", b.dataset.view===S.view));
  $("hint").innerHTML = S.sample && S.orders.length
    ? '<div class="hint-bar">当前为示例数据，可直接编辑或删除。<button data-act="clear">一键清空，开始自己的排单</button></div>' : "";
}

/* ---------- 筛选 ---------- */
function filtered(){
  let arr = S.orders.slice();
  const q = S.q.trim().toLowerCase();
  if(q) arr = arr.filter(o=>[o.title,o.client,o.platform,o.type,o.note,o.status].join(" ").toLowerCase().includes(q));
  if(S.view !== "board" && S.status !== "全部") arr = arr.filter(o=>o.status===S.status);
  if(S.day) arr = arr.filter(o=>S.day === "overdue" ? (o.status!=="已完成" && diffDays(o.due)!==null && diffDays(o.due)<0) : o.due===S.day);
  arr.sort(byDue);
  return arr;
}
function historyRows(){
  return filtered().filter(o=>o.status==="已完成").sort((a,b)=>
    String(b.completedAt||b.updatedAt||"").localeCompare(String(a.completedAt||a.updatedAt||"")));
}
function byDue(a,b){
  /* 未完成的稿子始终排在已完成之前，避免旧稿占住排单视线 */
  const ad = a.status==="已完成" ? 1 : 0, bd = b.status==="已完成" ? 1 : 0;
  if(ad !== bd) return ad - bd;
  const x = a.due || "9999-12-31", y = b.due || "9999-12-31";
  return x.localeCompare(y) || ({"加急":3,"紧急":2,"普通":1}[b.priority]||0)-({"加急":3,"紧急":2,"普通":1}[a.priority]||0);
}
function renderFilters(){
  const chips = (S.view === "board" || S.view === "history") ? "" : ["全部"].concat(STATUSES).map(s=>{
    const n = s==="全部" ? S.orders.length : S.orders.filter(o=>o.status===s).length;
    return '<button class="chip ' + (S.status===s?"on":"") + '" data-act="status" data-v="' + esc(s) + '">' + esc(s) + '<span class="n">' + n + "</span></button>";
  }).join("");
  $("filters").innerHTML = chips +
    '<span class="spacer"></span><span class="result-count">显示 ' +
      (S.view==="history" ? historyRows().length : filtered().length) + " / " + S.orders.length + " 条</span>";
}

/* ---------- 视图 ---------- */
/* 平台在列表里用小徽标，在看板 / 排期 / 历史里并入一行元信息 */
function platHTML(o){ return o.platform ? '<span class="dot"></span><span class="plat">' + esc(o.platform) + "</span>" : ""; }
function platText(o){ return o.platform ? " · " + esc(o.platform) : ""; }
function listCard(o){
  const d = dueInfo(o), c = color(o);
  return '<article class="order-card ' + (o.status==="已完成"?"done":"") + '" data-id="' + o.id + '">' +
    '<div class="cover" style="background:linear-gradient(145deg,' + c + ',' + c + 'cc)">' + esc(coverChar(o)) + "</div>" +
    '<div><div class="oc-title">' + esc(o.title) + priTag(o.priority) + "</div>" +
      '<div class="oc-meta"><span>' + esc(o.client || "未填客户") + '</span><span class="dot"></span><span>' + esc(o.type) + '</span>' +
      platHTML(o) +
      (o.note ? '<span class="dot"></span><span>' + esc(o.note.slice(0,40)) + "</span>" : "") + "</div>" +
      '<div class="oc-progress"><div class="bar"><i style="width:' + Number(o.progress||0) + '%"></i></div><span>' + Number(o.progress||0) + "%</span></div></div>" +
    '<div class="oc-due"><div class="due-date">' + fmtDue(o.due) + '</div><div class="due-hint ' + d.cls + '">' + d.txt + "</div></div>" +
    '<div class="oc-status">' + pill(o.status) + "</div>" +
    '<div class="oc-ops">' +
      '<button class="op" data-act="advance" data-id="' + o.id + '" title="推进到下一状态">→</button>' +
      '<button class="op" data-act="edit" data-id="' + o.id + '" title="编辑">✎</button>' +
      '<button class="op del" data-act="delete" data-id="' + o.id + '" title="删除">×</button>' +
    "</div></article>";
}
function renderList(arr){
  if(!S.orders.length) return emptyHTML(true);
  if(!arr.length) return emptyHTML(false);
  return '<div class="list">' + arr.map(listCard).join("") + "</div>";
}
function boardCard(o){
  const n = diffDays(o.due), c = color(o);
  const due = o.status==="已完成" ? "已交付" : n===null ? "未排期" : n<0 ? "逾期 " + (-n) + " 天" : fmtDue(o.due);
  return '<div class="kb-card" draggable="true" data-id="' + o.id + '">' +
    '<div class="kb-title">' + esc(o.title) + "</div>" +
    '<div class="kb-meta">' + esc(o.client || "未填客户") + " · " + esc(o.type) + platText(o) + "</div>" +
    '<div class="kb-bar"><i style="width:' + Number(o.progress||0) + '%;background:' + c + '"></i></div>' +
    '<div class="kb-foot"><span class="kb-due ' + (n!==null&&n<0&&o.status!=="已完成"?"late":"") + '">' + due + "</span>" + priTag(o.priority) + "</div></div>";
}
function renderBoard(arr){
  if(!S.orders.length) return emptyHTML(true);
  return '<div class="board">' + STATUSES.map(s=>{
    const rows = arr.filter(o=>o.status===s);
    return '<div class="kb-col" data-status="' + esc(s) + '"><div class="kb-head">' +
      '<span class="ss-dot" style="background:' + STATUS_COLORS[s] + '"></span>' + esc(s) +
      '<span class="cnt">' + rows.length + "</span></div>" +
      '<div class="kb-list">' + (rows.length ? rows.map(boardCard).join("") : '<div class="kb-empty">拖到这里</div>') + "</div></div>";
  }).join("") + "</div>";
}
function renderTimeline(arr){
  if(!S.orders.length) return emptyHTML(true);
  const t = today0();
  let days = '<button class="day overdue ' + (S.day==="overdue"?"on":"") + '" data-act="day" data-v="overdue"><div class="dw">逾期</div><div class="dd">!</div><div class="dn">' +
    S.orders.filter(o=>o.status!=="已完成" && diffDays(o.due)!==null && diffDays(o.due)<0).length + "</div></button>";
  for(let i=0;i<14;i++){
    const d = new Date(t.getTime()+i*86400000), key = iso(d);
    const n = S.orders.filter(o=>o.due===key).length;
    days += '<button class="day ' + (i===0?"today ":"") + (n?"has ":"") + (S.day===key?"on":"") + '" data-act="day" data-v="' + key + '">' +
      '<div class="dw">' + (i===0?"今天":WEEK[d.getDay()]) + '</div><div class="dd">' + d.getDate() + '</div><div class="dn">' + n + "</div></button>";
  }
  const groups = [
    {key:"overdue",name:"已逾期",test:o=>o.status!=="已完成" && diffDays(o.due)!==null && diffDays(o.due)<0,color:"#C4402F"},
    {key:"today",name:"今天交稿",test:o=>o.due===iso(t),color:"#D25632"},
    {key:"week",name:"未来 7 天",test:o=>{const n=diffDays(o.due);return n!==null&&n>0&&n<=7;},color:"#BE8B33"},
    {key:"later",name:"更远排期",test:o=>{const n=diffDays(o.due);return n!==null&&n>7;},color:"#4E7B60"},
    {key:"none",name:"未设交稿日",test:o=>!o.due,color:"#9A958C"}
  ];
  let body = "";
  groups.forEach(g=>{
    const rows = arr.filter(g.test);
    if(!rows.length) return;
    body += '<div class="group"><div class="group-head"><span class="ss-dot" style="background:' + g.color + '"></span><b>' + g.name +
      '</b><span class="line"></span><span class="num">' + rows.length + " 条</span></div>" +
      rows.map(o=>'<div class="tl-row"><span class="stripe" style="background:' + color(o) + '"></span>' +
        '<div><div class="t">' + esc(o.title) + priTag(o.priority) + '</div><div class="m">' +
        esc(o.client || "未填客户") + " · " + esc(o.type) + platText(o) + " · " + fmtDue(o.due) + "</div></div>" +
        '<div class="right">' + pill(o.status) + '<button class="op" data-act="edit" data-id="' + o.id + '" title="编辑">✎</button></div></div>').join("") + "</div>";
  });
  if(!body) body = '<div class="empty" style="padding:38px"><h3>没有匹配的排期</h3><p>试试清除筛选条件，或新建一条稿件。</p></div>';
  return '<div class="timeline"><div class="tl-head"><h3>未来两周交稿分布</h3><span>点击日期可单独查看 · 再点一次取消</span></div><div class="days">' + days + "</div></div>" + body;
}
function monthKey(o){
  const t = String(o.completedAt || o.updatedAt || o.createdAt || "");
  return /^\d{4}-\d{2}/.test(t) ? t.slice(0,7) : "未知时间";
}
function historyRow(o){
  const t = v => esc(v || "—");
  return '<div class="hist-row" data-id="' + esc(o.id) + '">' +
    '<span class="stripe" style="background:' + color(o) + '"></span>' +
    '<div class="hr-main"><div class="hr-title">' + esc(o.title) + priTag(o.priority) + "</div>" +
      '<div class="hr-meta">' + esc(o.client || "未填客户") + " · " + esc(o.type) + platText(o) + " · 交稿 " + fmtDue(o.due) + "</div>" +
      '<div class="hr-note">备注：' + (o.note ? esc(o.note) : "无备注") + "</div></div>" +
    '<div class="hr-times"><div><span>创建</span>' + t(o.createdAt) + "</div>" +
      '<div><span>修改</span>' + t(o.updatedAt) + "</div>" +
      '<div><span>完成</span>' + t(o.completedAt) + "</div></div>" +
    '<div class="hr-right"><button class="op" data-act="edit" data-id="' + esc(o.id) + '" title="编辑">✎</button></div></div>';
}
function renderHistory(){
  if(!S.orders.length) return emptyHTML(true);
  const rows = historyRows();
  const months = new Set(rows.map(monthKey));
  let html = '<div class="hist-toolbar"><div class="ht-txt">共 <b>' + rows.length +
    '</b> 条历史订单 · 跨 <b>' + months.size + '</b> 个月<br>每条都保留创建时间、修改时间、完成时间、交稿日期与备注，可随时导出带走</div>' +
    '<div class="ht-btns"><button class="btn" data-act="export-history-csv">导出这批历史单 CSV</button>' +
    '<button class="btn solid" data-act="backup">备份与迁移</button></div></div>';
  if(!rows.length) return html + '<div class="empty" style="padding:34px"><h3>还没有已完成的历史单</h3><p>把稿件推进到「已完成」后，就会自动归档到这里并记下完成时间。</p></div>';
  const groups = {};
  rows.forEach(o=>{ const k = monthKey(o); (groups[k] = groups[k] || []).push(o); });
  Object.keys(groups).sort().reverse().forEach(k=>{
    const label = k === "未知时间" ? "时间未记录" : k.slice(0,4) + " 年 " + Number(k.slice(5,7)) + " 月";
    html += '<div class="hist-group"><div class="group-head"><span class="ss-dot" style="background:#4E7B60"></span><b>' + label +
      '</b><span class="line"></span><span class="num">' + groups[k].length + " 条</span></div>" +
      groups[k].map(historyRow).join("") + "</div>";
  });
  return html;
}
function emptyHTML(noData){
  const svg = '<svg width="60" height="60" viewBox="0 0 64 64" fill="none"><rect x="14" y="8" width="34" height="46" rx="4" stroke="currentColor" stroke-width="1.6"/><path d="M22 21h18M22 29h18M22 37h11" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/><circle cx="44" cy="46" r="11" fill="#F5F4F1" stroke="currentColor" stroke-width="1.6"/><path d="M44 40v12M38 46h12" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
  return '<div class="empty">' + svg + (noData
    ? '<h3>还没有排单</h3><p>新建第一条稿件，或先载入一组示例数据看看效果。</p><button class="btn primary" data-act="new">+ 新建稿件</button><button class="btn ghost" data-act="sample">载入示例数据</button>'
    : '<h3>没有找到匹配的稿件</h3><p>换个关键词，或把筛选条件重置一下。</p><button class="btn" data-act="reset-filter">清除筛选</button>') + "</div>";
}
function render(quiet){
  renderHeader(); renderKPIs(); renderSide(); renderFilters(); renderProfile();
  const arr = filtered();
  const c = $("content");
  c.innerHTML = S.view==="board" ? renderBoard(arr)
    : S.view==="timeline" ? renderTimeline(arr)
    : S.view==="history" ? renderHistory() : renderList(arr);
  c.classList.toggle("quiet", !!quiet);
  c.style.animation = "none"; void c.offsetWidth; c.style.animation = "";
  stagger();
}

/* ---------- 数据操作 ---------- */
async function refresh(){
  const d = await api("/orders");
  S.orders = d.orders; S.sample = !!d.meta.sample;
  S.profile = d.meta.profile || S.profile;
  render();
}
async function update(id, patch){
  try{ const d = await api("/orders/" + encodeURIComponent(id), {method:"PUT",body:JSON.stringify(patch)});
    S.orders = d.orders; S.sample = !!d.meta.sample; render(); toast("已更新"); }
  catch(e){ toast("保存失败：" + e.message); }
}
async function action(path, body, msg){
  try{ const d = await api(path,{method:"POST",body:JSON.stringify(body||{})});
    S.orders = d.orders; S.sample = !!d.meta.sample; render(); if(msg) toast(msg); }
  catch(e){ toast("操作失败：" + e.message); }
}
function openModal(o){
  S.editing = o ? o.id : null;
  $("modalTitle").textContent = o ? "编辑稿件" : "新建稿件";
  $("f-title").value = o ? o.title : "";
  $("f-client").value = o ? o.client : "";
  $("f-platform").value = o ? (o.platform || "") : "";
  $("f-type").value = o ? o.type : TYPES[0];
  $("f-due").value = o ? o.due : "";
  $("f-priority").value = o ? o.priority : "普通";
  $("f-status").value = o ? o.status : "待开始";
  $("f-progress").value = o ? o.progress : 0;
  $("f-note").value = o ? o.note : "";
  $("progressVal").textContent = $("f-progress").value + "%";
  $("modalFootHint").textContent = o ? "修改后立即保存到本机" : "数据自动保存到本机";
  const layer = $("modalLayer");
  layer.classList.remove("closing");
  layer.classList.add("open");
  setTimeout(()=>$("f-title").focus(),80);
}
function closeModal(){ closeLayer("modalLayer", ()=>{ S.editing = null; }); }
function askConfirm(title, text, fn){
  $("confirmTitle").textContent = title; $("confirmText").textContent = text;
  S.pendingConfirm = fn;
  const layer = $("confirmLayer");
  layer.classList.remove("closing");
  layer.classList.add("open");
}
function closeConfirm(){ closeLayer("confirmLayer", ()=>{ S.pendingConfirm = null; }); }
function payload(){
  return {title:$("f-title").value.trim(),client:$("f-client").value.trim(),
    platform:$("f-platform").value.trim(),type:$("f-type").value,
    due:$("f-due").value,priority:$("f-priority").value,status:$("f-status").value,
    progress:Number($("f-progress").value),note:$("f-note").value.trim()};
}
function download(name, text, mime){
  const blob = new Blob([text],{type:mime});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name;
  document.body.appendChild(a); a.click(); a.remove(); setTimeout(()=>URL.revokeObjectURL(a.href),1500);
}
/* ---------- 导出：完整字段（含日期时间、备注） ---------- */
function csvCell(v){ return "\u0022" + String(v==null?"":v).replace(/\u0022/g,"\u0022\u0022") + "\u0022"; }
function exportOrdersCSV(rows, tag, label){
  const head = ["订单编号","稿件名称","客户/项目","平台","稿件类型","交稿日期","创建时间","最后修改时间","完成时间","优先级","状态","进度","备注"];
  const lines = rows.map(o=>[o.id,o.title,o.client,o.platform||"",o.type,o.due,o.createdAt,o.updatedAt,o.completedAt,
    o.priority,o.status,Number(o.progress||0)+"%",o.note].map(csvCell).join(","));
  download("画稿" + tag + "_" + iso(new Date()) + ".csv",
    "\uFEFF" + head.map(csvCell).join(",") + "\n" + lines.join("\n"), "text/csv;charset=utf-8");
  toast("已导出 " + rows.length + " 条" + label);
}
function exportCSV(){ exportOrdersCSV(S.orders, "排单表", "订单"); }
function exportHistoryCSV(){ exportOrdersCSV(historyRows(), "历史订单", "历史单（含日期时间与备注）"); }

/* ---------- 备份中心 ---------- */
function openBackup(){
  const l = $("backupLayer");
  l.classList.remove("closing");
  l.classList.add("open");
  refreshBackupInfo();
}
function closeBackup(){ closeLayer("backupLayer"); }
function fmtSize(n){ return n > 1048576 ? (n/1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n/1024)) + " KB"; }
function renderBackupInfo(d){
  S.backup = d || {};
  $("bkSummary").innerHTML = "本机共 <b>" + (d.count||0) + "</b> 条稿件，其中历史单 <b>" + (d.historyCount||0) + "</b> 条";
  $("bkLast").textContent = d.lastBackupAt ? "上次备份 " + d.lastBackupAt : "尚未备份过";
  const list = d.snapshots || [];
  $("bkSnapshots").innerHTML = list.length
    ? list.map(s=>'<div class="bk-snap"><div><div class="sn-time">' + esc(s.time || s.file) + '</div>' +
        '<div class="sn-meta">' + s.count + " 条订单 · 历史单 " + (s.historyCount||0) + " 条 · " + fmtSize(s.size||0) +
        " · " + esc(s.reason||"") + "</div></div>" +
        '<div class="sn-ops"><button data-act="snapshot-download" data-v="' + esc(s.file) + '">下载</button>' +
        '<button data-act="snapshot-restore" data-v="' + esc(s.file) + '">恢复</button></div></div>').join("")
    : '<div class="bk-empty-snap">还没有快照。导出备份或点下方按钮，就会自动留存一份。</div>';
  stagger();
}
async function refreshBackupInfo(){
  try{ renderBackupInfo(await api("/backup")); }
  catch(e){ $("bkSummary").textContent = "读取备份信息失败"; }
}
async function exportBackup(){
  try{
    const d = await api("/backup/export",{method:"POST",body:"{}"});
    const stamp = String(d.backup.exportedAt||"").replace(/[-: ]/g,"").slice(0,14);
    download("稿序完整备份_" + stamp + ".json", JSON.stringify(d.backup,null,2), "application/json");
    renderBackupInfo({count:d.backup.count,historyCount:d.backup.historyCount,
      lastBackupAt:d.lastBackupAt,snapshots:d.snapshots,dataFile:S.backup.dataFile});
    toast("已导出 " + d.backup.count + " 条订单，并自动留存快照");
  }catch(e){ toast("导出失败：" + e.message); }
}
async function createSnapshot(){
  try{
    const d = await api("/backup/snapshot",{method:"POST",body:"{}"});
    renderBackupInfo(Object.assign({}, S.backup, {snapshots:d.snapshots}));
    toast("快照已创建：" + d.snapshot.file);
  }catch(e){ toast("创建失败：" + e.message); }
}
function restoreSnapshot(file){
  askConfirm("恢复这份快照？","「" + file + "」会覆盖当前排单；恢复前会先把现有数据自动存成一份快照。", async()=>{
    try{
      await api("/backup/restore",{method:"POST",body:JSON.stringify({file:file})});
      await refresh(); toast("快照已恢复"); await refreshBackupInfo();
    }catch(e){ toast("恢复失败：" + e.message); }
  });
}
function downloadSnapshot(file){
  const a = document.createElement("a");
  a.href = "/api/backup/file?name=" + encodeURIComponent(file);
  a.download = file; document.body.appendChild(a); a.click(); a.remove();
  toast("快照已下载");
}

/* ---------- 事件 ---------- */
document.addEventListener("click", async e=>{
  const nav = e.target.closest("[data-view]");
  if(nav){ setView(nav.dataset.view); return; }
  const el = e.target.closest("[data-act]");
  if(!el){ if(!e.target.closest(".menu-wrap")) $("moreMenu").classList.remove("open"); return; }
  const act = el.dataset.act, id = el.dataset.id, v = el.dataset.v;
  if(act==="new"){ $("moreMenu").classList.remove("open"); openModal(null); }
  else if(act==="edit"){ const o=S.orders.find(x=>x.id===id); if(o) openModal(o); }
  else if(act==="close-modal"){ closeModal(); }
  else if(act==="save"){
    if(!$("form").reportValidity()) return;
    const p = payload();
    if(S.editing) await update(S.editing, p);
    else await action("/orders", p, "已加入排单");
    closeModal();
  }
  else if(act==="advance"){
    const o=S.orders.find(x=>x.id===id); if(!o) return;
    const next = STATUSES[(STATUSES.indexOf(o.status)+1)%STATUSES.length];
    await update(id, {status:next, progress: next==="已完成" ? 100 : o.progress});
  }
  else if(act==="delete"){
    const o=S.orders.find(x=>x.id===id); if(!o) return;
    askConfirm("删除这条稿件？","「" + o.title + "」将从排单中移除，此操作无法撤销。", async()=>{
      try{ const d = await api("/orders/" + encodeURIComponent(id),{method:"DELETE"});
        S.orders=d.orders; S.sample=!!d.meta.sample; render(); toast("已删除"); }
      catch(err){ toast("删除失败：" + err.message); }
    });
  }
  else if(act==="more"){ $("moreMenu").classList.toggle("open"); }
  else if(act==="avatar"){ $("avatarFile").click(); }
  else if(act==="rename"){ editProfileName(); }
  else if(act==="status"){ S.status = v; S.day=null; render(); }
  else if(act==="day"){ S.day = (S.day===v ? null : v); render(); }
  else if(act==="reset-filter"){ S.q=""; S.status="全部"; S.day=null; $("search").value=""; render(); }
  else if(act==="export-csv" || act==="export-all-csv"){ $("moreMenu").classList.remove("open"); exportCSV(); }
  else if(act==="export-history-csv"){ $("moreMenu").classList.remove("open"); exportHistoryCSV(); }
  else if(act==="backup"){ $("moreMenu").classList.remove("open"); openBackup(); }
  else if(act==="close-backup"){ closeBackup(); }
  else if(act==="backup-export"){ await exportBackup(); }
  else if(act==="backup-import"){ $("backupFile").click(); }
  else if(act==="backup-snapshot"){ await createSnapshot(); }
  else if(act==="snapshot-download"){ downloadSnapshot(v); }
  else if(act==="snapshot-restore"){ restoreSnapshot(v); }
  else if(act==="sample"){
    $("moreMenu").classList.remove("open");
    askConfirm("载入示例数据？","这会覆盖当前的全部排单，建议先导出一份备份。", ()=>action("/orders/sample",{},"已载入示例数据"));
  }
  else if(act==="clear"){
    $("moreMenu").classList.remove("open");
    askConfirm("清空全部数据？","将删除本机 data.json 中的 " + S.orders.length + " 条排单，且无法恢复。", ()=>action("/orders/clear",{},"已清空"));
  }
  else if(act==="confirm-cancel"){ closeConfirm(); }
  else if(act==="confirm-ok"){ const fn=S.pendingConfirm; closeConfirm(); if(fn) fn(); }
  else if(act==="quit"){
    $("moreMenu").classList.remove("open");
    toast("正在退出，数据已保存");
    try{ await fetch("/api/shutdown",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}); }catch(err){}
    setTimeout(()=>{
      try{ window.close(); }catch(err){}
      try{ document.body.innerHTML = '<div style="height:100vh;display:grid;place-items:center;color:#8B867E;background:#F5F4F1;font:14px sans-serif">应用已退出，可以关闭此窗口</div>'; }catch(err){}
    }, 450);
  }
});
document.addEventListener("change", e=>{
  const el = e.target;
  if(el.id==="f-progress"){ $("progressVal").textContent = el.value + "%"; }
  else if(el.id==="f-status" && el.value==="已完成"){ $("f-progress").value=100; $("progressVal").textContent="100%"; }
});
$("search").addEventListener("input", e=>{ S.q=e.target.value; render(true); });
$("form").addEventListener("submit", e=>{ e.preventDefault(); document.querySelector('[data-act="save"]').click(); });
$("f-progress").addEventListener("input", e=>{ $("progressVal").textContent = e.target.value + "%"; });
$("backupFile").addEventListener("change", async e=>{
  const f = e.target.files[0]; if(!f) return;
  try{
    const parsed = JSON.parse(await f.text());
    let rows = null, bak = {};
    if(Array.isArray(parsed)){ rows = parsed; bak = {orders:rows}; }
    else if(parsed && typeof parsed === "object"){
      bak = (parsed.backup && typeof parsed.backup === "object") ? parsed.backup : parsed;
      rows = Array.isArray(bak.orders) ? bak.orders : null;
    }
    if(!Array.isArray(rows)) throw new Error("不是有效的备份文件");
    const mode = (document.querySelector('input[name="bkMode"]:checked')||{}).value || "replace";
    const label = mode === "replace" ? "覆盖导入" : "合并导入";
    $("bkFileHint").textContent = "已选择：" + f.name + " · " + rows.length + " 条订单" +
      (bak.exportedAt ? " · 导出于 " + bak.exportedAt : "");
    askConfirm("确认" + label + "？", "备份文件含 " + rows.length + " 条订单" +
      (bak.exportedAt ? "，导出于 " + bak.exportedAt : "") + "。导入前会自动把当前数据存成快照，随时可恢复。", async()=>{
      try{
        const d = await api("/backup/import",{method:"POST",body:JSON.stringify({backup:bak,mode:mode})});
        await refresh();
        const st = d.stats || {};
        toast(mode === "replace" ? "已还原 " + (st.total||0) + " 条订单（含原始时间与备注）"
          : "合并完成：新增 " + (st.added||0) + " / 更新 " + (st.updated||0) + " / 跳过 " + (st.skipped||0));
        await refreshBackupInfo();
      }catch(err){ toast("导入失败：" + err.message); }
    });
  }catch(err){ toast("导入失败：" + err.message); }
  e.target.value = "";
});
document.querySelectorAll('input[name="bkMode"]').forEach(r=>r.addEventListener("change", ()=>{
  document.querySelectorAll(".bk-radio").forEach(l=>l.classList.toggle("on", l.querySelector("input").checked));
}));
$("avatarFile").addEventListener("change", async e=>{
  const f = e.target.files[0]; if(!f) return;
  try{
    const url = await new Promise((res,rej)=>{ const r = new FileReader(); r.onload = ()=>res(r.result); r.onerror = rej; r.readAsDataURL(f); });
    const img = await new Promise((res,rej)=>{ const im = new Image(); im.onload = ()=>res(im); im.onerror = rej; im.src = url; });
    const size = 128, cv = document.createElement("canvas");
    cv.width = cv.height = size;
    const ctx = cv.getContext("2d"), side = Math.min(img.width, img.height);
    ctx.drawImage(img, (img.width-side)/2, (img.height-side)/2, side, side, 0, 0, size, size);
    await saveProfile({avatar: cv.toDataURL("image/jpeg", .86)});
  }catch(err){ toast("头像读取失败，换张图片试试"); }
  e.target.value = "";
});
document.addEventListener("keydown", e=>{
  if(e.key==="Escape"){
    if($("confirmLayer").classList.contains("open")) closeConfirm();
    else { closeModal(); closeBackup(); $("moreMenu").classList.remove("open"); }
  }
  if(e.key==="/" && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)){ e.preventDefault(); $("search").focus(); }
});
["modalLayer","confirmLayer","backupLayer"].forEach(id=>$(id).addEventListener("click", e=>{
  if(e.target.id===id) id==="modalLayer" ? closeModal() : id==="backupLayer" ? closeBackup() : closeConfirm();
}));

/* 拖拽改状态 */
document.addEventListener("dragstart", e=>{
  const c = e.target.closest(".kb-card");
  if(!c) return;
  dragId = c.dataset.id; c.classList.add("dragging");
  e.dataTransfer.effectAllowed="move"; e.dataTransfer.setData("text/plain",dragId);
});
document.addEventListener("dragend", ()=>{
  dragId=null;
  document.querySelectorAll(".dragging").forEach(n=>n.classList.remove("dragging"));
  document.querySelectorAll(".kb-col.over").forEach(n=>n.classList.remove("over"));
});
document.addEventListener("dragover", e=>{
  const col = e.target.closest(".kb-col");
  if(!col) return;
  e.preventDefault(); e.dataTransfer.dropEffect="move";
  document.querySelectorAll(".kb-col.over").forEach(n=>{ if(n!==col) n.classList.remove("over"); });
  col.classList.add("over");
});
document.addEventListener("drop", async e=>{
  const col = e.target.closest(".kb-col");
  if(!col || !dragId) return;
  e.preventDefault();
  const id = dragId, status = col.dataset.status;
  dragId = null; col.classList.remove("over");
  const o = S.orders.find(x=>x.id===id);
  if(o && o.status!==status) await update(id,{status:status,progress:status==="已完成"?100:o.progress});
});

$("f-type").innerHTML = TYPES.map(t=>'<option value="' + t + '">' + t + "</option>").join("");
$("f-priority").innerHTML = PRIORITIES.map(t=>'<option value="' + t + '">' + t + "</option>").join("");
$("f-status").innerHTML = STATUSES.map(t=>'<option value="' + t + '">' + t + "</option>").join("");
refresh().catch(()=>toast("读取数据失败，请重启应用"));
/* 心跳：无控制台的 exe 借此判断应用窗口是否还开着 */
setInterval(()=>{ fetch("/api/ping").catch(()=>{}); }, 4000);
})();

/* ============================================================
   V2 · 交互光感层：柔光跟随 / 3D 微倾斜 / 涟漪 / 标题编排
   纯附加监听，采用事件委托以适配动态重渲染
   ============================================================ */
(function(){
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var root = document.documentElement;

  /* 1. 双色柔光跟随指针：lerp 平滑，静止后自动停帧 */
  if(!reduce){
    var tx = innerWidth * .32, ty = innerHeight * .12, cx = tx, cy = ty, raf = 0;
    function drift(){
      cx += (tx - cx) * .09; cy += (ty - cy) * .09;
      root.style.setProperty("--gx", cx.toFixed(1) + "px");
      root.style.setProperty("--gy", cy.toFixed(1) + "px");
      raf = (Math.abs(tx-cx) > .5 || Math.abs(ty-cy) > .5) ? requestAnimationFrame(drift) : 0;
    }
    document.addEventListener("pointermove", function(e){
      tx = e.clientX; ty = e.clientY;
      if(!raf) raf = requestAnimationFrame(drift);
    }, {passive:true});
  }

  /* 2. 卡片 3D 微倾斜 + 指针光泽 */
  var TILT = ".order-card, .kpi, .kb-card";
  document.addEventListener("pointermove", function(e){
    if(reduce || !e.target.closest) return;
    var el = e.target.closest(TILT);
    if(!el || el.classList.contains("dragging")) return;
    var r = el.getBoundingClientRect();
    if(!r.width || !r.height) return;
    var px = (e.clientX - r.left) / r.width, py = (e.clientY - r.top) / r.height;
    el.style.setProperty("--px", (px*100).toFixed(1) + "%");
    el.style.setProperty("--py", (py*100).toFixed(1) + "%");
    var rx = (0.5 - py) * 3.0, ry = (px - 0.5) * 3.4;
    el.style.transform = "perspective(900px) rotateX(" + rx.toFixed(2) +
      "deg) rotateY(" + ry.toFixed(2) + "deg) translateY(-3px)";
    el.setAttribute("data-tilt","1");
  }, {passive:true});
  document.addEventListener("pointerout", function(e){
    if(!e.target.closest) return;
    var el = e.target.closest(TILT);
    if(!el || !el.hasAttribute("data-tilt")) return;
    if(e.relatedTarget && el.contains(e.relatedTarget)) return;
    el.removeAttribute("data-tilt");
    el.style.transform = "";
  }, {passive:true});

  /* 3. 点击涟漪 */
  document.addEventListener("pointerdown", function(e){
    if(reduce || !e.target.closest) return;
    var b = e.target.closest(".btn, .bk-btn, .chip");
    if(!b) return;
    var r = b.getBoundingClientRect(), s = Math.max(r.width, r.height) * 1.1;
    var sp = document.createElement("span");
    sp.className = "ripple";
    sp.style.width = sp.style.height = s + "px";
    sp.style.left = (e.clientX - r.left - s/2) + "px";
    sp.style.top  = (e.clientY - r.top  - s/2) + "px";
    b.appendChild(sp);
    setTimeout(function(){ if(sp.parentNode) sp.remove(); }, 640);
  }, {passive:true});

  /* 4. 视图切换时标题做一次消散揭示（值未变化则跳过） */
  if(!reduce && window.MutationObserver){
    var title = document.getElementById("pageTitle");
    if(title){
      var lastTitle = title.textContent;
      new MutationObserver(function(){
        if(title.textContent === lastTitle) return;
        lastTitle = title.textContent;
        title.classList.remove("title-swap");
        void title.offsetWidth;
        title.classList.add("title-swap");
      }).observe(title, {childList:true, characterData:true, subtree:true});
    }
  }

  /* 5. 动画兜底：极端情况下（后台标签页 / 渲染被节流）入场动画可能停在第一帧。
        动画总时长上限约 1.4s，之后若元素仍半透明则强制落到最终态；
        每次重渲染后重新排程，覆盖视图切换产生的新元素。 */
  if(!reduce){
    var SEL = ".sidebar,.main,.content,h1,.kpi,.filters>.chip,.days>.day,.timeline," +
              ".list>.order-card,.kb-col,.kb-list>.kb-card,.group>.tl-row," +
              ".hist-group>.hist-row,.bk-sec,.bk-status,.hist-toolbar," +
              ".side-stats>div,.empty,.result-count,.hint-bar,.group-head,.kb-empty";
    function settle(){
      document.querySelectorAll(SEL).forEach(function(el){
        if(el.classList.contains("done") || el.classList.contains("dragging")) return;
        if(el.closest(".backdrop")) return;
        if(parseFloat(getComputedStyle(el).opacity) < .98){
          el.style.animation = "none";
          el.style.opacity = "1";
          el.style.filter = "none";
          el.style.clipPath = "none";
        }
      });
    }
    var settleTimer = 0;
    function scheduleSettle(){
      clearTimeout(settleTimer);
      settleTimer = setTimeout(settle, 1800);
    }
    scheduleSettle();
    if(window.MutationObserver){
      ["content","kpis","hint"].forEach(function(id){
        var node = document.getElementById(id);
        if(node) new MutationObserver(scheduleSettle).observe(node, {childList:true});
      });
    }
  }
})();

/* ============================================================
   V3 · 彩虹细线悬停：按钮轮廓内侧一圈细线，缓慢流动
   独立于按钮自身伪元素，因此不干扰涟漪、选中标记与既有动效
   ============================================================ */
(function(){
  var halo = document.getElementById("rbHalo");
  if(!halo || !window.requestAnimationFrame) return;
  var SEL = "button, .chip, .bk-radio, .avatar, .profile-name";
  var target = null, running = false, mx = 50, my = 50;
  var lastX = 0, lastY = 0, hasPointer = false;
  function pick(el){
    if(!el || !el.closest) return null;
    var b = el.closest(SEL);
    if(!b || b.disabled) return null;
    var layer = b.closest(".backdrop");
    if(layer && !layer.classList.contains("open")) return null;
    var menu = b.closest(".dropdown");
    if(menu && !menu.classList.contains("open")) return null;
    var r = b.getBoundingClientRect();
    if(r.width < 8 || r.height < 8) return null;
    return b;
  }
  function place(){
    if(!target){ halo.classList.remove("on"); running = false; return; }
    if(!target.isConnected){
      // 视图重绘会替换按钮节点，用最后的指针位置重新吸附，避免细线闪退
      var next = (hasPointer && document.elementFromPoint)
        ? pick(document.elementFromPoint(lastX, lastY)) : null;
      if(!next){ target = null; halo.classList.remove("on"); running = false; return; }
      target = next;
      var nr = target.getBoundingClientRect();
      mx = Math.max(0, Math.min(100, (lastX - nr.left) / nr.width * 100));
      my = Math.max(0, Math.min(100, (lastY - nr.top) / nr.height * 100));
    }
    var r = target.getBoundingClientRect();
    if(r.width < 8 || r.height < 8 || r.bottom < -20 || r.top > innerHeight + 20){
      halo.classList.remove("on");
    }else{
      var pad = 0;
      halo.style.left = (r.left - pad).toFixed(1) + "px";
      halo.style.top = (r.top - pad).toFixed(1) + "px";
      halo.style.width = (r.width + pad * 2).toFixed(1) + "px";
      halo.style.height = (r.height + pad * 2).toFixed(1) + "px";
      var br = parseFloat(getComputedStyle(target).borderRadius) || 10;
      halo.style.borderRadius = (br + pad) + "px";
      halo.style.setProperty("--rb-x", mx.toFixed(1) + "%");
      halo.style.setProperty("--rb-y", my.toFixed(1) + "%");
      halo.classList.add("on");
    }
    requestAnimationFrame(place);
  }
  document.addEventListener("pointermove", function(e){
    lastX = e.clientX; lastY = e.clientY; hasPointer = true;
    var b = pick(e.target);
    if(!b){ if(target){ target = null; halo.classList.remove("on"); } return; }
    var r = b.getBoundingClientRect();
    mx = Math.max(0, Math.min(100, (e.clientX - r.left) / r.width * 100));
    my = Math.max(0, Math.min(100, (e.clientY - r.top) / r.height * 100));
    if(b !== target){
      target = b;
      if(!running){ running = true; requestAnimationFrame(place); }
    }
  }, {passive:true});
  document.addEventListener("pointerdown", function(){
    target = null; halo.classList.remove("on");
  }, {passive:true});
  document.addEventListener("pointerleave", function(){
    target = null; halo.classList.remove("on");
  }, {passive:true});
  window.addEventListener("blur", function(){ target = null; halo.classList.remove("on"); });
})();
</script>
</body>
</html>
'''


# ---------------------------------------------------------------- HTTP 层

class Handler(BaseHTTPRequestHandler):
    server_version = "DraftFlow/1.0"

    def log_message(self, fmt, *args):
        pass  # 保持终端安静

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        if isinstance(payload, str):
            body = payload.encode("utf-8")
        elif isinstance(payload, (bytes, bytearray)):
            body = bytes(payload)
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5 * 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(n) if n else b"{}"
        data = json.loads(raw or b"{}")
        if not isinstance(data, dict):
            raise ValueError("请求体必须是对象")
        return data

    def _ok(self, data):
        self._send(200, {"orders": data["orders"], "meta": data["meta"]})

    def do_GET(self):
        global LAST_PING
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, HTML, "text/html; charset=utf-8")
        elif path == "/api/orders":
            self._ok(load_data())
        elif path == "/api/profile":
            self._send(200, {"profile": load_data()["meta"]["profile"]})
        elif path == "/api/backup":
            self._send(200, backup_summary())
        elif path == "/api/backup/file":
            name = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name", [""])[0]
            path_on_disk = snapshot_path(name)
            if not path_on_disk:
                self._send(404, {"error": "快照不存在"})
                return
            with open(path_on_disk, "r", encoding="utf-8") as f:
                raw = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw.encode("utf-8"))))
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(raw.encode("utf-8"))
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        elif path == "/api/ping":
            LAST_PING = time.time()
            self._send(200, {"ok": True, "frozen": FROZEN})
        elif path == "/favicon.ico":
            try:
                with open(os.path.join(BUNDLE_DIR, "icon.ico"), "rb") as f:
                    self._send(200, f.read(), "image/x-icon")
            except OSError:
                self._send(204, b"", "image/x-icon")
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            body = self._json_body()
            if path == "/api/shutdown":
                # 数据每次操作都已落盘，直接结束进程即可
                self._send(200, {"ok": True})
                timer = threading.Timer(0.4, lambda: os._exit(0))
                timer.daemon = True
                timer.start()
                return
            if path == "/api/profile":
                prof = body.get("profile") if isinstance(body.get("profile"), dict) else body
                data = load_data()
                _apply_profile(data["meta"], prof)
                save_data(data)
                self._send(200, {"profile": data["meta"]["profile"]})
                return
            if path == "/api/backup/export":
                data = load_data()
                data["meta"]["lastBackupAt"] = now_str()
                save_data(data)
                bak = make_backup("一键导出")
                snap = create_snapshot("导出备份时自动留存")
                self._send(200, {"backup": bak, "lastBackupAt": bak["exportedAt"],
                                 "snapshot": snap, "snapshots": list_snapshots()})
                return
            if path == "/api/backup/snapshot":
                snap = create_snapshot("手动快照")
                self._send(200, {"snapshot": snap, "snapshots": list_snapshots()})
                return
            if path == "/api/backup/restore":
                src = snapshot_path(body.get("file"))
                if not src:
                    raise ValueError("快照不存在")
                with open(src, "r", encoding="utf-8") as f:
                    bak = json.load(f)
                rows = bak.get("orders")
                if not isinstance(rows, list):
                    raise ValueError("快照内容损坏")
                create_snapshot("恢复快照前自动留存")
                def restore_fn(d):
                    d["orders"] = [clean(r, preserve_time=True) for r in rows
                                   if isinstance(r, dict)][:5000]
                    _apply_profile(d["meta"], bak.get("profile"))
                self._ok(mutate(restore_fn))
                return
            if path == "/api/backup/import":
                bak = body.get("backup")
                if not isinstance(bak, dict):
                    raise ValueError("备份格式不正确")
                rows = bak.get("orders")
                if not isinstance(rows, list):
                    raise ValueError("备份里找不到订单列表")
                mode = body.get("mode", "replace")
                if mode not in ("replace", "merge"):
                    raise ValueError("导入模式不正确")
                dedup = {}
                for r in rows[:5000]:
                    if isinstance(r, dict):
                        item = clean(r, preserve_time=True)
                        dedup[item["id"]] = item
                incoming = list(dedup.values())
                create_snapshot("导入前自动留存")
                stats = {"added": 0, "updated": 0, "skipped": 0,
                         "total": len(incoming), "mode": mode}
                def import_fn(d):
                    if mode == "replace":
                        d["orders"] = incoming
                        stats["added"] = len(incoming)
                    else:
                        index = {o.get("id"): i for i, o in enumerate(d["orders"])}
                        for o in incoming:
                            i = index.get(o["id"])
                            if i is None:
                                d["orders"].append(o)
                                index[o["id"]] = len(d["orders"]) - 1
                                stats["added"] += 1
                            elif str(o.get("updatedAt") or "") >= str(d["orders"][i].get("updatedAt") or ""):
                                d["orders"][i] = o
                                stats["updated"] += 1
                            else:
                                stats["skipped"] += 1
                    _apply_profile(d["meta"], bak.get("profile"))
                data = mutate(import_fn)
                self._send(200, {"orders": data["orders"], "meta": data["meta"], "stats": stats})
                return
            if path == "/api/orders":
                def fn(d):
                    d["orders"].insert(0, clean(body))
                self._ok(mutate(fn))
            elif path == "/api/orders/import":
                rows = body.get("orders")
                if not isinstance(rows, list):
                    raise ValueError("orders 必须是数组")
                create_snapshot("导入前自动留存")
                def fn(d):
                    d["orders"] = [clean(r, preserve_time=True) for r in rows
                                   if isinstance(r, dict)][:2000]
                    legacy_meta = body.get("meta")
                    if isinstance(legacy_meta, dict):
                        _apply_profile(d["meta"], legacy_meta.get("profile"))
                self._ok(mutate(fn))
            elif path == "/api/orders/sample":
                create_snapshot("载入示例数据前自动留存")
                def fn(d):
                    d["orders"] = sample_orders()
                data = mutate(fn)
                data["meta"]["sample"] = True
                save_data(data)
                self._ok(data)
            elif path == "/api/orders/clear":
                create_snapshot("清空前自动留存")
                def fn(d):
                    d["orders"] = []
                data = mutate(fn)
                data["meta"]["sample"] = False
                save_data(data)
                self._ok(data)
            else:
                self._send(404, {"error": "not found"})
        except (ValueError, json.JSONDecodeError, TypeError) as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:
            self._send(500, {"error": str(exc)})

    def do_PUT(self):
        path = self.path.split("?", 1)[0]
        prefix = "/api/orders/"
        try:
            if not path.startswith(prefix):
                self._send(404, {"error": "not found"})
                return
            oid = path[len(prefix):]
            body = self._json_body()
            found = [False]

            def fn(d):
                for i, item in enumerate(d["orders"]):
                    if item.get("id") == oid:
                        d["orders"][i] = clean(body, item)
                        found[0] = True
                        break

            data = mutate(fn)
            if not found[0]:
                self._send(404, {"error": "稿件不存在"})
            else:
                self._ok(data)
        except (ValueError, json.JSONDecodeError, TypeError) as exc:
            self._send(400, {"error": str(exc)})

    def do_DELETE(self):
        path = self.path.split("?", 1)[0]
        prefix = "/api/orders/"
        if not path.startswith(prefix):
            self._send(404, {"error": "not found"})
            return
        oid = path[len(prefix):]

        def fn(d):
            d["orders"] = [x for x in d["orders"] if x.get("id") != oid]

        self._ok(mutate(fn))


# ---------------------------------------------------------------- 启动

def open_app_window(url):
    """用 Edge/Chrome 的 --app 模式打开无地址栏窗口，返回 (是否窗口模式, 进程对象)。

    独立 user-data-dir 让浏览器成为可监视的独立进程：关闭窗口后后台服务也能自动退出。
    """
    candidates = []
    if sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for base in [r for r in roots if r]:
            candidates += [
                os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
            ]
    elif sys.platform == "darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    else:
        candidates += [shutil.which(x) for x in ("google-chrome", "chromium", "chromium-browser")]
    profile = os.path.join(tempfile.gettempdir(), "DraftFlow_app_profile")
    for exe in candidates:
        if exe and os.path.exists(exe):
            try:
                proc = subprocess.Popen(
                    [exe, "--app=" + url, "--window-size=1380,940",
                     "--user-data-dir=" + profile, "--no-first-run",
                     "--no-default-browser-check", "--disable-features=TranslateUI"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                return True, proc
            except OSError:
                continue
    webbrowser.open(url)
    return False, None


def main():
    # --windowed 打包后没有控制台，补上空输出流避免 print / argparse 报错
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    parser = argparse.ArgumentParser(description="稿序 · 画稿排单工具")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开应用窗口")
    parser.add_argument("--port", type=int, default=0, help="端口，默认自动分配")
    args = parser.parse_args()

    load_data()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    port = server.server_address[1]
    url = "http://127.0.0.1:%d/" % port

    print()
    print("  ┌──────────────────────────────────────────────┐")
    print("  │   稿序  ·  画稿排单工具                      │")
    print("  ├──────────────────────────────────────────────┤")
    print("  │   地址   " + url)
    print("  │   数据   " + DATA_FILE)
    print("  │   退出   在此窗口按 Ctrl + C                 │")
    print("  └──────────────────────────────────────────────┘")
    print()

    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    browser_proc = None
    if not args.no_browser:
        win, proc = open_app_window(url)
        if win:
            browser_proc = proc
            print("  已打开独立应用窗口；关闭窗口或点击左下角「退出应用」即可结束。")
        else:
            print("  已在默认浏览器中打开，点击左下角「退出应用」结束。")

    # 打包成 exe 后没有控制台，窗口关闭后让后台服务自动结束
    if FROZEN and browser_proc is not None:
        def watch_browser():
            time.sleep(6)
            while True:
                time.sleep(1)
                if browser_proc.poll() is not None and time.time() - LAST_PING > 12:
                    os._exit(0)

        threading.Thread(target=watch_browser, daemon=True).start()

    try:
        while True:
            time.sleep(0.4)
    except KeyboardInterrupt:
        print("\n  正在关闭，数据已保存在 data.json。再见！\n")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
