#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""稿序 · 画稿排单工具 —— 带步骤指引的标准安装程序。

纯 Python 标准库：启动本地 HTTP 服务，用 Edge/Chrome 的 --app 无地址栏窗口
展示安装向导（欢迎 → 选择位置 → 安装 → 完成），按指引完成安装、创建快捷方式，
并在 HKCU 写入标准卸载登记项，可从「设置 → 应用」正常卸载；再次运行可升级。
安装器副本会放进安装目录作为卸载程序。订单数据始终保留。

运行：  python installer.py
卸载：  DraftFlowSetup.exe --uninstall（静默，供系统应用列表调用）
调试：  python installer.py --no-browser --port 8808
打包：  python build_setup.py
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import winreg
except ImportError:
    winreg = None

APP_NAME = "稿序 · 画稿排单工具"
APP_VERSION = "2026.11.5"
APP_PUBLISHER = "稿序"
REG_KEY_NAME = os.environ.get("DRAFTFLOW_REG_KEY", "DraftFlow")
REG_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + REG_KEY_NAME
UNINSTALLER_NAME = "uninstall.exe"
FROZEN = getattr(sys, "frozen", False)
MEIPASS = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
BASE = os.path.dirname(os.path.abspath(__file__))
PAYLOAD = os.path.join(MEIPASS, "DraftFlow.exe")
if not os.path.isfile(PAYLOAD):
    PAYLOAD = os.path.join(BASE, "dist", "DraftFlow.exe")
ICON_PNG = os.path.join(MEIPASS, "icon.png")
if not os.path.isfile(ICON_PNG):
    ICON_PNG = os.path.join(BASE, "icon.png")
ICON_ICO = os.path.join(MEIPASS, "icon.ico")
if not os.path.isfile(ICON_ICO):
    ICON_ICO = os.path.join(BASE, "icon.ico")

HOME = os.path.expanduser("~")
DEFAULT_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or HOME, "DraftFlow")
STATE_DIR = os.path.join(os.environ.get("APPDATA") or HOME, "DraftFlow")
STATE_FILE = os.path.join(STATE_DIR, "install.json")
LAST_PING = time.time()
BROWSER_OPENED = False
PORT = 0

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


# ---------------------------------------------------------------- Windows 辅助

def _powershell(script, timeout=40):
    """用 -EncodedCommand 传 UTF-16LE，中文路径不会乱码；无控制台窗口。"""
    try:
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", enc]
        kw = {"capture_output": True, "timeout": timeout}
        if NO_WINDOW:
            kw["creationflags"] = NO_WINDOW
        r = subprocess.run(cmd, **kw)
        out = r.stdout.decode("utf-8", "ignore").strip()
        err = r.stderr.decode("utf-8", "ignore").strip()
        return r.returncode == 0, out, err
    except Exception as exc:
        return False, "", str(exc)


def _q(s):
    return "'" + str(s).replace("'", "''") + "'"


def desktop_dir():
    ok, out, _ = _powershell("$w=New-Object -ComObject WScript.Shell; $w.SpecialFolders('Desktop')")
    if ok and out.strip():
        p = out.strip().splitlines()[-1].strip()
        if os.path.isdir(p):
            return p
    return os.path.join(HOME, "Desktop")


def start_menu_dir():
    return os.path.join(os.environ.get("APPDATA") or HOME,
                        "Microsoft", "Windows", "Start Menu", "Programs")


def make_shortcut(lnk, target, desc):
    """优先创建真正的 .lnk；系统限制时回退为 .cmd 启动器。"""
    script = (
        "$w = New-Object -ComObject WScript.Shell; "
        "$s = $w.CreateShortcut(%s); "
        "$s.TargetPath = %s; "
        "$s.WorkingDirectory = %s; "
        "$s.IconLocation = %s; "
        "$s.Description = %s; "
        "$s.Save(); 'OK'"
    ) % (_q(lnk), _q(target), _q(os.path.dirname(target)),
         _q(target + ",0"), _q(desc))
    ok, _, err = _powershell(script)
    if ok and os.path.isfile(lnk):
        return {"path": lnk, "type": "lnk", "ok": True}
    fallback = lnk[:-4] + ".cmd" if lnk.lower().endswith(".lnk") else lnk + ".cmd"
    try:
        with open(fallback, "w", encoding="utf-8-sig") as f:
            f.write("@echo off\r\nchcp 65001 >nul\r\nstart \"\" \"%s\"\r\n" % target)
        return {"path": fallback, "type": "cmd", "ok": True,
                "note": "系统未允许创建快捷方式，已改用启动脚本"}
    except OSError as exc:
        return {"path": lnk, "type": "failed", "ok": False, "note": str(err or exc)}


def browse_folder():
    script = ("$s = New-Object -ComObject Shell.Application; "
              "$f = $s.BrowseForFolder(0, '选择安装文件夹', 0x10, ''); "
              "if ($f) { $f.Self.Path }")
    ok, out, _ = _powershell(script, timeout=180)
    path = out.strip().splitlines()[-1].strip() if ok and out.strip() else ""
    return path if path and os.path.isdir(path) else ""


# ---------------------------------------------------------------- 安装状态

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("folder") else None
    except (OSError, ValueError):
        return None


def save_state(data):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data or {}, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# ---------------------------------------------------------------- 系统卸载登记

def _uninstall_values(folder, uninstaller, exe, cmd=None):
    cmd = cmd or ('"%s" --uninstall' % uninstaller)
    size = os.path.getsize(exe) if os.path.isfile(exe) else 0
    if os.path.isfile(uninstaller):
        size += os.path.getsize(uninstaller)
    return {
        "sz": {
            "DisplayName": APP_NAME,
            "DisplayVersion": APP_VERSION,
            "Publisher": APP_PUBLISHER,
            "DisplayIcon": exe + ",0",
            "InstallLocation": folder,
            "UninstallString": cmd,
            "QuietUninstallString": cmd,
            "InstallDate": time.strftime("%Y%m%d"),
        },
        "dword": {
            "NoModify": 1,
            "NoRepair": 1,
            "EstimatedSize": max(1, size // 1024),
        },
    }


def register_uninstall(folder, uninstaller, exe, cmd=None):
    """写 HKCU 标准卸载项，让「设置 → 应用」能列出并卸载本程序。无需管理员。"""
    v = _uninstall_values(folder, uninstaller, exe, cmd)
    last = "winreg 不可用"
    if winreg:
        try:
            key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_WRITE)
            try:
                for name, val in v["sz"].items():
                    winreg.SetValueEx(key, name, 0, winreg.REG_SZ, val)
                for name, val in v["dword"].items():
                    winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, val)
            finally:
                winreg.CloseKey(key)
            return True, "winreg"
        except OSError as exc:
            last = str(exc)
    lines = ["$p=%s" % _q("HKCU:\\" + REG_PATH),
             "New-Item -Path $p -Force | Out-Null"]
    for name, val in v["sz"].items():
        lines.append("New-ItemProperty -Path $p -Name %s -Value %s -PropertyType String -Force | Out-Null"
                     % (_q(name), _q(val)))
    for name, val in v["dword"].items():
        lines.append("New-ItemProperty -Path $p -Name %s -Value %d -PropertyType DWord -Force | Out-Null"
                     % (_q(name), val))
    lines.append("'OK'")
    ok, out, err = _powershell("; ".join(lines))
    return (ok and "OK" in out), ("powershell" if ok else (err or last))


def unregister_uninstall():
    ok = False
    if winreg:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, REG_PATH)
            ok = True
        except FileNotFoundError:
            ok = True
        except OSError:
            ok = False
    if not ok:
        _powershell("Remove-Item -Path %s -Recurse -Force -ErrorAction SilentlyContinue; 'OK'"
                    % _q("HKCU:\\" + REG_PATH))
    return ok


def is_registered():
    if not winreg:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH) as k:
            return bool(winreg.QueryValueEx(k, "DisplayName")[0])
    except OSError:
        return False


def _delayed_delete_self():
    """卸载器由系统启动时不能删除自身，交给 PowerShell 延迟清理。"""
    if not FROZEN:
        return
    path = os.path.abspath(sys.executable)
    script = ("Start-Sleep -Milliseconds 1200; "
              "Remove-Item -LiteralPath %s -Force -ErrorAction SilentlyContinue" % _q(path))
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                         creationflags=NO_WINDOW, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def silent_uninstall():
    """--uninstall：供「设置 → 应用 → 卸载」调用，静默清理后自删除。"""
    try:
        result = do_uninstall(silent=True)
    except Exception as exc:
        result = {"ok": False, "error": str(exc)}
    _delayed_delete_self()
    return result


# ---------------------------------------------------------------- 安装 / 卸载

def validate_dir(folder):
    folder = os.path.normpath(os.path.abspath((folder or "").strip().strip('"')))
    drive, tail = os.path.splitdrive(folder)
    if not drive or not tail or tail in ("\\", "/"):
        raise ValueError("不能安装到磁盘根目录，请选择一个文件夹")
    if len(folder) > 200:
        raise ValueError("路径太长，请换一个短一些的文件夹")
    low = folder.lower().rstrip("\\")
    windir = (os.environ.get("WINDIR") or "C:\\Windows").lower().rstrip("\\")
    pf = (os.environ.get("PROGRAMFILES") or "C:\\Program Files").lower().rstrip("\\")
    if low in (windir, pf, HOME.lower().rstrip("\\")):
        raise ValueError("这是系统/用户根目录，请在其中新建一个文件夹")
    if low.startswith(windir + "\\") or low.startswith(pf + "\\"):
        raise ValueError("系统目录需要管理员权限，请换一个位置")
    return folder


def do_install(opts):
    if not os.path.isfile(PAYLOAD):
        raise RuntimeError("安装程序内未找到 DraftFlow.exe，安装包可能已损坏")
    folder = validate_dir(opts.get("dir"))
    os.makedirs(folder, exist_ok=True)
    exe = os.path.join(folder, "DraftFlow.exe")
    shutil.copy2(PAYLOAD, exe)

    # 把安装器自身放进安装目录，作为系统「卸载」按钮调用的程序
    if FROZEN:
        uninstaller = os.path.join(folder, UNINSTALLER_NAME)
        shutil.copy2(os.path.abspath(sys.executable), uninstaller)
        uninstall_cmd = '"%s" --uninstall' % uninstaller
    else:
        uninstaller = os.path.abspath(__file__)
        uninstall_cmd = '"%s" "%s" --uninstall' % (sys.executable, uninstaller)

    note = os.path.join(folder, "版本信息.txt")
    with open(note, "w", encoding="utf-8") as f:
        f.write("%s\n版本：%s\n安装时间：%s\n安装位置：%s\n\n"
                "本程序已登记到 Windows 应用列表，卸载方式任选其一：\n"
                "  1) 设置 → 应用 → 安装的应用 → 稿序 · 画稿排单工具 → 卸载\n"
                "  2) 重新运行「DraftFlow 安装程序.exe」选择卸载\n"
                "  3) 运行本文件夹的 uninstall.exe\n"
                "订单数据保存在本文件夹的 data.json 与 backups/ 中，卸载不会删除。\n"
                % (APP_NAME, APP_VERSION, time.strftime("%Y-%m-%d %H:%M:%S"), folder))

    shortcuts = []
    if opts.get("desktop", True):
        shortcuts.append(make_shortcut(os.path.join(desktop_dir(), "稿序 画稿排单.lnk"),
                                       exe, "打开稿序 · 画稿排单工具"))
    if opts.get("startMenu", True):
        shortcuts.append(make_shortcut(os.path.join(start_menu_dir(), "稿序 画稿排单.lnk"),
                                       exe, "打开稿序 · 画稿排单工具"))

    registered, reg_note = register_uninstall(folder, uninstaller, exe, uninstall_cmd)
    record = {"folder": folder, "version": APP_VERSION,
              "installedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
              "shortcuts": [s["path"] for s in shortcuts],
              "uninstaller": uninstaller, "uninstallCmd": uninstall_cmd,
              "registered": registered}
    save_state(record)
    return {"ok": True, "folder": folder, "exe": exe, "shortcuts": shortcuts,
            "registered": registered, "regNote": reg_note,
            "keptData": os.path.isfile(os.path.join(folder, "data.json"))}


def do_uninstall(silent=False):
    state = load_state()
    if not state:
        raise ValueError("没有找到安装记录，可能已经卸载")
    folder = state.get("folder", "")
    removed = []
    names = ["DraftFlow.exe", "版本信息.txt"]
    # 静默模式由 Windows 设置启动，卸载器就是自身，留给延迟删除
    if not silent:
        names.append(UNINSTALLER_NAME)
    for name in names:
        p = os.path.join(folder, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
                removed.append(name)
            except OSError:
                pass
    for p in state.get("shortcuts", []):
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    unregistered = unregister_uninstall()
    save_state({})
    return {"ok": True, "folder": folder, "removed": removed,
            "unregistered": unregistered,
            "keptData": os.path.isfile(os.path.join(folder, "data.json"))}


def launch_app(folder=""):
    state = load_state() or {}
    target = os.path.join(folder or state.get("folder", ""), "DraftFlow.exe")
    if not os.path.isfile(target):
        raise ValueError("没有找到已安装的 DraftFlow.exe")
    subprocess.Popen([target], cwd=os.path.dirname(target))
    return {"ok": True}


def open_folder(folder=""):
    state = load_state() or {}
    target = folder or state.get("folder", "")
    if os.path.isdir(target):
        subprocess.Popen(["explorer", target])
    return {"ok": True}


# ---------------------------------------------------------------- 安装向导页面

PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>安装向导 · 稿序 画稿排单工具</title>
<style>
:root{--ink:#1c1b19;--ink2:#6d6c66;--line:#eae9e5;--soft:#f7f7f5;--bg:#ffffff}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--ink);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
  display:flex;align-items:center;justify-content:center;padding:24px}
.wrap{width:100%;max-width:720px;background:#fff;border:1px solid var(--line);border-radius:18px;
  box-shadow:0 24px 70px -30px rgba(20,18,16,.22);overflow:hidden}
header{display:flex;align-items:center;gap:16px;padding:24px 30px 18px;border-bottom:1px solid var(--line)}
header img{width:56px;height:56px;border-radius:14px}
header h1{margin:0;font-size:19px;font-weight:650;letter-spacing:.2px}
header p{margin:2px 0 0;color:var(--ink2);font-size:12.5px}
.ver{margin-left:auto;color:var(--ink2);font-size:11.5px;border:1px solid var(--line);
  border-radius:20px;padding:3px 10px;white-space:nowrap}
.steps{display:flex;gap:0;padding:18px 30px 6px}
.step{flex:1;display:flex;align-items:center;gap:8px;color:#a3a29c;font-size:12px;white-space:nowrap}
.step i{width:20px;height:20px;border-radius:50%;background:var(--soft);border:1px solid var(--line);
  display:flex;align-items:center;justify-content:center;font-size:10.5px;font-style:normal;transition:.3s}
.step.on{color:var(--ink);font-weight:600}
.step.on i{background:var(--ink);border-color:var(--ink);color:#fff}
.step.done i{background:#eef4ee;border-color:#cfe3cf;color:#3f7a4f}
.step:not(:last-child):after{content:"";flex:1;height:1px;background:var(--line);margin:0 12px}
main{padding:12px 30px 24px;min-height:250px}
section{display:none;animation:in .3s ease both}
section.on{display:block}
@keyframes in{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
h2{margin:2px 0 10px;font-size:17px;font-weight:650}
p.s{margin:0 0 16px;color:var(--ink2);font-size:13px}
.box{background:var(--soft);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:12px 0;font-size:12.5px;color:var(--ink2)}
.box b{color:var(--ink);font-weight:600}
label.f{display:block;font-size:12.5px;font-weight:600;margin:18px 0 7px}
.row{display:flex;gap:8px}
input[type=text]{flex:1;padding:10px 12px;border:1px solid var(--line);border-radius:9px;
  font:13px/1.4 inherit;color:var(--ink);background:#fff;outline:none;transition:border .2s}
input[type=text]:focus{border-color:#b9b8b2}
button{font:13px inherit;cursor:pointer;border-radius:9px;padding:9px 16px;transition:.2s;border:1px solid var(--line);background:#fff;color:var(--ink)}
button:hover{border-color:#c8c7c1;background:var(--soft)}
button.primary{background:var(--ink);border-color:var(--ink);color:#fff;padding:9px 22px}
button.primary:hover{background:#33312d}
button.primary:disabled{opacity:.45;cursor:default}
button.link{border:0;background:none;color:var(--ink2);padding:4px 0;text-decoration:underline;font-size:12px}
.chk{display:flex;align-items:center;gap:9px;margin:10px 0;font-size:13px;cursor:pointer}
.chk input{width:15px;height:15px;accent-color:var(--ink)}
.bar{height:6px;background:var(--soft);border-radius:6px;overflow:hidden;margin:18px 0 14px}
.bar i{display:block;height:100%;width:0;background:var(--ink);border-radius:6px;transition:width .45s ease}
.log{list-style:none;margin:0;padding:0;font-size:12.5px;color:var(--ink2)}
.log li{padding:5px 0 5px 18px;position:relative;animation:in .25s ease both}
.log li:before{content:"";position:absolute;left:2px;top:12px;width:6px;height:6px;border-radius:50%;background:#9bcf9b}
.log li.err:before{background:#e08a7a}
.done{display:flex;align-items:center;gap:12px;margin:6px 0 16px}
.done i{width:34px;height:34px;border-radius:50%;background:#eef4ee;color:#3f7a4f;
  display:flex;align-items:center;justify-content:center;font-style:normal;font-size:17px}
.kv{display:flex;gap:10px;font-size:12.5px;padding:7px 0;border-bottom:1px solid var(--line)}
.kv span:first-child{color:var(--ink2);width:82px;flex:none}
.kv span:last-child{word-break:break-all}
.warn{color:#a8632f;font-size:12.5px}
footer{display:flex;align-items:center;gap:10px;padding:16px 30px 22px;border-top:1px solid var(--line)}
footer .spacer{flex:1}
.hint{font-size:11.5px;color:#a3a29c}
@media(prefers-reduced-motion:reduce){*{animation-duration:.01ms!important;transition-duration:.01ms!important}}
</style></head><body>
<div class="wrap">
  <header>
    <img src="/icon.png" alt="">
    <div><h1>稿序 · 画稿排单工具</h1><p>安装向导 · 按步骤完成即可开始使用</p></div>
    <span class="ver" id="ver">v</span>
  </header>
  <div class="steps" id="steps">
    <div class="step on" data-s="1"><i>1</i>欢迎</div>
    <div class="step" data-s="2"><i>2</i>安装位置</div>
    <div class="step" data-s="3"><i>3</i>正在安装</div>
    <div class="step" data-s="4"><i>4</i>完成</div>
  </div>
  <main>
    <section class="on" data-p="1">
      <h2>欢迎使用稿序</h2>
      <p class="s">一个本地运行的画稿排单工具：管理约稿平台、交稿日期、进度与备注，数据只保存在你自己的电脑上。</p>
      <div class="box" id="installBox" style="display:none"></div>
      <div class="box">
        <b>两个版本，按需取用</b><br>
        · <b>安装版</b>（本程序）：标准安装，会登记到系统应用列表，可在「设置 → 应用」里正常卸载，并创建桌面 / 开始菜单快捷方式。<br>
        · <b>绿色版</b>：绿色版文件夹里的 <b>DraftFlow.exe</b> 双击即用，不写注册表、不建快捷方式，整个文件夹拷走就能换电脑。
      </div>
      <div style="margin-top:14px;display:none" id="uninstallArea">
        <button class="link" id="btnUninstall">卸载已安装的版本</button>
        <span id="uninstallTip" class="hint"></span>
      </div>
    </section>
    <section data-p="2">
      <h2>选择安装位置</h2>
      <p class="s">默认放在用户数据目录，无需管理员权限；安装后会登记到系统应用列表，可正常卸载。已有订单数据不会被删除。</p>
      <label class="f" for="dir">安装文件夹</label>
      <div class="row"><input type="text" id="dir" spellcheck="false"><button id="btnBrowse">浏览…</button></div>
      <label class="chk"><input type="checkbox" id="desktop" checked> 创建桌面快捷方式</label>
      <label class="chk"><input type="checkbox" id="startMenu" checked> 创建开始菜单快捷方式</label>
      <div class="box" style="margin-top:14px">安装后可在 <b>Windows 设置 → 应用 → 安装的应用</b> 中正常卸载，也可重新运行本程序 <b>升级 / 卸载</b>；卸载会保留 data.json 订单数据。</div>
    </section>
    <section data-p="3">
      <h2 id="progTitle">正在安装…</h2>
      <p class="s" id="progSub">正在复制程序文件并创建快捷方式，请稍候。</p>
      <div class="bar"><i id="barFill"></i></div>
      <ul class="log" id="log"></ul>
    </section>
    <section data-p="4">
      <div class="done"><i>✓</i><div><h2 id="doneTitle" style="margin:0">安装完成</h2>
        <p class="s" id="doneSub" style="margin:2px 0 0">现在可以开始排单了。</p></div></div>
      <div id="doneInfo"></div>
      <label class="chk" id="launchChk" style="margin-top:16px"><input type="checkbox" id="launch" checked> 完成后立即启动稿序</label>
    </section>
  </main>
  <footer>
    <span class="hint" id="footHint">标准安装 · 可在系统设置中卸载</span>
    <div class="spacer"></div>
    <button id="back" style="display:none">上一步</button>
    <button class="primary" id="next">下一步</button>
  </footer>
</div>
<script>
(function(){
  var S={step:1,info:null,mode:"install",busy:false,logs:[]};
  function $(id){return document.getElementById(id)}
  function api(path,data){
    if(data===undefined) return fetch(path).then(function(r){return r.json()});
    return fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify(data||{})}).then(function(r){return r.json()});
  }
  function fmt(n){return (n/1024/1024).toFixed(1)+" MB"}
  function render(){
    document.querySelectorAll("section").forEach(function(el){
      el.classList.toggle("on",Number(el.dataset.p)===S.step);
    });
    document.querySelectorAll(".step").forEach(function(el){
      var n=Number(el.dataset.s);
      el.classList.toggle("on",n===S.step);
      el.classList.toggle("done",n<S.step);
    });
    $("back").style.display=S.step===2?"":"none";
    var t=["下一步","开始安装","请稍候","完成"];
    $("next").textContent=t[S.step-1];
    $("next").disabled=S.busy||S.step===3;
    $("footHint").textContent=S.mode==="uninstall"?"卸载不会删除订单数据":"标准安装 · 可在系统设置中卸载";
  }
  function log(text,bad){
    S.logs.push({text:text,bad:!!bad});
    var li=document.createElement("li");
    li.textContent=text;if(bad)li.className="err";
    $("log").appendChild(li);
  }
  function setBar(v){$("barFill").style.width=v+"%"}
  function info(data){
    S.info=data;
    $("ver").textContent="v"+data.version;
    $("dir").value=data.defaultDir;
    if(data.installed){
      $("installBox").style.display="";
      $("installBox").innerHTML="<b>检测到已安装版本 "+esc(data.installed.version)+"</b><br>"+
        esc(data.installed.folder)+"<br>点「下一步」可覆盖升级，或点下方链接卸载。";
      $("uninstallArea").style.display="";
    }
  }
  function esc(s){var d=document.createElement("div");
    d.textContent=String(s==null?"":s);return d.innerHTML;}
  function kv(k,v){return '<div class="kv"><span>'+esc(k)+"</span><span>"+esc(v)+"</span></div>"}
  function startInstall(){
    var dir=$("dir").value.trim();
    if(!dir){alert("请填写安装文件夹");return}
    S.step=3;S.busy=true;S.logs=[];$("log").innerHTML="";render();
    log("安装位置：" + dir);setBar(18);
    api("/api/install",{dir:dir,desktop:$("desktop").checked,startMenu:$("startMenu").checked})
      .then(function(r){
        if(!r.ok) throw new Error(r.error||"安装失败");
        setBar(76);
        log("已复制 DraftFlow.exe（" + fmt(r.payloadSize||0) + "）");
        log("已写入版本信息.txt");
        (r.shortcuts||[]).forEach(function(s){
          log((s.ok?"已创建":"未能创建") + "快捷方式：" + s.path + (s.note?(" · "+s.note):""),!s.ok);
        });
        if(r.keptData)log("已保留原有 data.json 订单数据");
        if(r.registered)log("已登记到系统应用列表，可在 设置 → 应用 中卸载");
        else log("系统登记未完成：" + (r.regNote||"未知原因") + "（仍可用本安装程序卸载）",true);
        setBar(100);
        setTimeout(function(){showDone(r)},420);
      })
      .catch(function(e){
        log("安装失败：" + e.message,true);setBar(100);
        $("progTitle").textContent="安装未完成";
        $("progSub").textContent="可以返回上一步修改位置后重试。";
        S.busy=false;$("next").disabled=false;$("next").textContent="重试";
        $("back").style.display="";
      });
  }
  function showDone(r){
    S.mode="done";S.step=4;S.busy=false;
    $("doneTitle").textContent="安装完成";
    $("doneSub").textContent="现在可以从桌面或开始菜单打开稿序。";
    var html=kv("安装位置",r.folder)+kv("主程序",r.exe);
    (r.shortcuts||[]).forEach(function(s){
      html+=kv(s.ok?"快捷方式":"快捷方式",(s.ok?"已创建 ":"创建失败 ")+s.path+(s.note?" · "+s.note:""));
    });
    if(r.keptData)html+=kv("订单数据","已保留原 data.json");
    html+=kv("系统卸载",r.registered?"已登记 · 设置 → 应用 中可卸载":"未登记 · 可用本安装程序卸载");
    $("doneInfo").innerHTML=html;
    render();
  }
  function doUninstall(){
    if(!confirm("确定卸载吗？程序文件、快捷方式与系统应用列表登记都会被移除，data.json 订单数据会保留。"))return;
    api("/api/uninstall",{}).then(function(r){
      if(!r.ok){alert(r.error||"卸载失败");return}
      S.mode="uninstall";S.step=4;S.busy=false;
      $("doneTitle").textContent="卸载完成";
      $("doneSub").textContent="程序文件与快捷方式已移除。";
      $("doneInfo").innerHTML=kv("原安装位置",r.folder)+
        kv("订单数据",r.keptData?"已保留，可在原文件夹找到 data.json":"无")+
        '<div class="box" style="margin-top:12px">已从系统应用列表移除。原安装文件夹若仍有数据文件，可手动删除或保留备份。</div>';
      $("launchChk").style.display="none";
      $("launch").checked=false;
      render();
    }).catch(function(e){alert("卸载失败："+e.message)});
  }
  $("next").addEventListener("click",function(){
    if(S.mode==="done"||S.mode==="uninstall"){
      if($("launch").checked){api("/api/launch",{}).catch(function(){})}
      setTimeout(function(){api("/api/quit",{}).catch(function(){})},260);
      $("next").disabled=true;$("next").textContent="正在关闭…";
      return;
    }
    if(S.step===3){startInstall();return}
    if(S.step===1){S.step=2;render();return}
    if(S.step===2){startInstall();return}
  });
  $("back").addEventListener("click",function(){
    if(S.step===2){S.step=1;render()}
    else if(S.step===3&&!S.busy){S.step=2;render()}
  });
  $("btnBrowse").addEventListener("click",function(){
    $("btnBrowse").disabled=true;$("btnBrowse").textContent="选择中…";
    api("/api/browse",{}).then(function(r){
      if(r.path)$("dir").value=r.path;
      else if(r.error)alert(r.error);
    }).catch(function(){}).then(function(){
      $("btnBrowse").disabled=false;$("btnBrowse").textContent="浏览…";
    });
  });
  $("btnUninstall").addEventListener("click",doUninstall);
  api("/api/info").then(info).catch(function(){});
  setInterval(function(){fetch("/api/ping").catch(function(){})},4000);
  render();
})();
</script></body></html>
"""


# ---------------------------------------------------------------- HTTP 层

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        if isinstance(obj, (dict, list)):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        elif isinstance(obj, str):
            body = obj.encode("utf-8")
        else:
            body = bytes(obj)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        global LAST_PING
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/icon.png":
            try:
                with open(ICON_PNG, "rb") as f:
                    self._send(200, f.read(), "image/png")
            except OSError:
                self._send(404, b"", "image/png")
        elif path == "/favicon.ico":
            try:
                with open(ICON_ICO, "rb") as f:
                    self._send(200, f.read(), "image/x-icon")
            except OSError:
                self._send(204, b"", "image/x-icon")
        elif path == "/api/ping":
            LAST_PING = time.time()
            self._send(200, {"ok": True, "frozen": FROZEN})
        elif path == "/api/info":
            self._send(200, {
                "app": APP_NAME, "version": APP_VERSION,
                "defaultDir": DEFAULT_DIR,
                "payloadSize": os.path.getsize(PAYLOAD) if os.path.isfile(PAYLOAD) else 0,
                "installed": load_state(),
                "registered": is_registered(),
            })
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        global LAST_PING
        LAST_PING = time.time()
        path = self.path.split("?", 1)[0]
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except (ValueError, UnicodeDecodeError):
            body = {}
        try:
            if path == "/api/install":
                result = do_install(body)
                result["payloadSize"] = os.path.getsize(PAYLOAD)
                self._send(200, result)
            elif path == "/api/uninstall":
                self._send(200, do_uninstall())
            elif path == "/api/browse":
                p = browse_folder()
                self._send(200, {"path": p} if p else
                           {"path": "", "error": "未选择文件夹，可直接在上方框内输入路径"})
            elif path == "/api/launch":
                self._send(200, launch_app())
            elif path == "/api/open-folder":
                self._send(200, open_folder(body.get("dir", "")))
            elif path == "/api/quit":
                self._send(200, {"ok": True})
                threading.Timer(0.4, lambda: os._exit(0)).start()
            else:
                self._send(404, {"error": "not found"})
        except Exception as exc:
            self._send(200, {"ok": False, "error": str(exc)})


def find_browser():
    roots = [os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("PROGRAMFILES", ""),
             os.environ.get("LOCALAPPDATA", "")]
    for root in roots:
        if not root:
            continue
        for rel in (("Microsoft", "Edge", "Application", "msedge.exe"),
                    ("Google", "Chrome", "Application", "chrome.exe")):
            p = os.path.join(root, *rel)
            if os.path.isfile(p):
                return p
    return None


def open_window(url):
    global BROWSER_OPENED
    exe = find_browser()
    if exe:
        profile = os.path.join(tempfile.gettempdir(), "DraftFlowSetupProfile")
        try:
            subprocess.Popen([exe, "--app=" + url, "--window-size=960,720",
                              "--user-data-dir=" + profile, "--no-first-run",
                              "--no-default-browser-check"])
            BROWSER_OPENED = True
            return
        except OSError:
            pass
    import webbrowser
    try:
        webbrowser.open(url)
        BROWSER_OPENED = True
    except Exception:
        pass


def watchdog():
    while True:
        time.sleep(2)
        limit = 20 if BROWSER_OPENED else 180
        if time.time() - LAST_PING > limit:
            os._exit(0)


def main():
    global PORT
    if FROZEN:
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w")
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--uninstall", action="store_true")
    args, _ = ap.parse_known_args()

    if args.uninstall:
        result = silent_uninstall()
        print(json.dumps(result, ensure_ascii=False))
        try:
            sys.stdout.flush()
        except (AttributeError, ValueError):
            pass
        os._exit(0)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    PORT = server.server_address[1]
    url = "http://127.0.0.1:%d/" % PORT
    print("安装向导：" + url)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    if not args.no_browser:
        open_window(url)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
