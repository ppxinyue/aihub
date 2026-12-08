#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""aihub chat — 多 agent 工作群。

一个只做「消息转发」的中心：在群里 @agent，消息被转发到该 agent 自己的
无界面会话（claude -p / codex app-server / dsh headless / agy -p），输出再转发回群里。
会话保存在各 agent 自己的会话库中，可以回到原 app 里继续。
只用 Python 标准库；数据与 aihub 共用代码目录下的 data/hub.db。
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
import uuid
import threading
import webbrowser

from aihub_runtime.agents import kill_tree, read_json, scan_agents
from aihub_runtime.chat_service import ChatService
from aihub_runtime.http import Server
from aihub_runtime.paths import BASE, DATA_DIR, RUN_DIR, WINDOWS

PID_FILE = os.path.join(RUN_DIR, "chat.json")
START_ID_ENV = "AIHUB_CHAT_START_ID"


def running_service():
    """如果已经有一个 aihub chat 在跑（且真的有响应），返回 {"pid", "url"}，否则 None。"""
    info = read_json(PID_FILE)
    if not isinstance(info, dict) or not info.get("url"):
        return None
    try:
        import urllib.request
        with urllib.request.urlopen(info["url"] + "api/state", timeout=3) as r:
            return info if r.status == 200 else None
    except Exception:
        return None


def start_detached(args):
    """在后台启动服务（不占着终端），等它就绪后打印网址。"""
    info = running_service()
    if info:
        print("aihub 工作群已经在运行：%s" % info["url"])
    else:
        os.makedirs(RUN_DIR, exist_ok=True)
        log_path = os.path.join(DATA_DIR, "chat.log")
        flags = {"creationflags": 0x00000008 | subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)} \
            if WINDOWS else {"start_new_session": True}  # 0x8 = DETACHED_PROCESS
        start_id = uuid.uuid4().hex
        env = dict(os.environ, **{START_ID_ENV: start_id})
        with open(log_path, "ab") as log:
            child = subprocess.Popen(
                [sys.executable, "-u", os.path.realpath(__file__), "--no-open", "--port", str(args.port)],
                cwd=BASE, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **flags
            )
        for _ in range(120):
            time.sleep(0.5)
            info = read_json(PID_FILE)
            # Windows Python launchers can create an interpreter with a different PID.
            if isinstance(info, dict) and info.get("start_id") == start_id:
                live = running_service()
                if live and live.get("start_id") == start_id:
                    info = live
                    break
            if child.poll() is not None:
                print("后台启动失败（退出码 %s），日志见 %s" % (child.returncode, log_path), file=sys.stderr)
                return 1
        else:
            kill_tree(child, force=True)
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            print("启动后 60 秒内没有响应，日志见 %s" % log_path, file=sys.stderr)
            return 1
        print("aihub 工作群已在后台启动：%s\n停止：aihub chat --stop" % info["url"])
    if not args.no_open:
        webbrowser.open(info["url"])
    return 0


def remove_pid_file(pid):
    current = read_json(PID_FILE)
    if isinstance(current, dict) and current.get("pid") == pid:
        try:
            os.remove(PID_FILE)
        except FileNotFoundError:
            pass


def stop_service():
    info = running_service()
    if not info:
        print("没有发现由 aihub chat 启动、正在运行的服务")
        return 1
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(info["pid"])], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True)
        else:
            os.kill(int(info["pid"]), signal.SIGTERM)
        remove_pid_file(info["pid"])
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print("停止失败：%s" % e, file=sys.stderr)
        return 1
    print("已停止 %s（正在干活的群成员也会一起停下）" % info["url"])
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="aihub chat", description="多 agent 工作群（本地网页）")
    p.add_argument("--detach", action="store_true", help="在后台运行，不占着终端（日志在 data/chat.log）")
    p.add_argument("--stop", action="store_true", help="停止正在运行的服务")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.add_argument("--scan", action="store_true", help="只扫描并列出本机 agent 后退出")
    args = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # Windows 控制台的编码不一定能显示所有字符，别因此崩掉
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    if args.stop:
        return stop_service()
    if args.detach:
        return start_detached(args)
    agents = scan_agents()
    if args.scan:
        for a in agents.values():
            print("%s（@%s，别名 %s）\n  程序：%s\n  默认模型：%s\n  模型：%s\n" % (
                a["label"], a["id"], "、".join("@" + x for x in a["aliases"]) or "无", a["bin"],
                a["default"] or "（agent 自己的默认）", "、".join(m["id"] for m in a["models"]) or "（未发现）"))
        return 0
    service = ChatService(discovered=agents)
    server = None
    for port in range(args.port, args.port + 10):
        try:
            server = Server(("127.0.0.1", port), service)
            break
        except OSError:
            continue
    if not server:
        service.close()
        print("端口 %d-%d 都被占用了" % (args.port, args.port + 9), file=sys.stderr)
        return 1
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(PID_FILE, "w", encoding="utf-8") as f:
            info = {"pid": os.getpid(), "url": url}
            start_id = os.environ.pop(START_ID_ENV, None)
            if start_id:
                info["start_id"] = start_id
            json.dump(info, f)
    except OSError:
        pass
    print("aihub 工作群已启动：%s\n发现 agent：%s\n按 Ctrl+C 退出" % (url, "、".join(agents) or "无"))
    if not args.no_open:
        threading.Timer(0.4, webbrowser.open, (url,)).start()
    def on_term(*_):  # aihub chat --stop / kill：和 Ctrl+C 一样收尾，把正在跑的 agent 进程也停掉
        raise KeyboardInterrupt
    previous_handler = None
    try:
        previous_handler = signal.signal(signal.SIGTERM, on_term)
    except (ValueError, OSError):
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        try:
            server.server_close()
        finally:
            service.close()
            remove_pid_file(os.getpid())
            if previous_handler is not None:
                signal.signal(signal.SIGTERM, previous_handler)
    return 0


if __name__ == "__main__":
    sys.exit(main())
