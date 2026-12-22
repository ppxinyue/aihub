"""Loopback HTTP API and SSE transport for the workgroup UI."""
import json
import os
import queue
import re
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote

from .attachments import MAX_UPLOAD, attachment_info, fmt_size, save_upload, uploads_dir
from .paths import BASE, WINDOWS

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "aihub-chat"

    @property
    def service(self):
        return self.server.service

    def log_message(self, *a):
        pass

    def allowed(self, write):
        # 只接受来自本页面的请求：校验 Host（防 DNS 重绑定），写操作必须带自定义头（防其他网站跨站触发）
        port = self.server.server_address[1]
        if self.headers.get("Host") not in ("127.0.0.1:%d" % port, "localhost:%d" % port):
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port):
            return False
        return not write or self.headers.get("X-AIHub") == "1"

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def serve_file(self, gid, stored):
        group = self.service.get_group(gid)
        info = group and attachment_info(group, stored)
        if not info:
            return self.send_json({"error": "not found"}, 404)
        try:
            file = open(os.path.join(uploads_dir(group), stored), "rb")
        except FileNotFoundError:
            return self.send_json({"error": "not found"}, 404)
        with file:
            self.send_file(info, file)

    def send_file(self, info, file):
        self.send_response(200)
        if info["image"]:
            self.send_header("Content-Type", info["mime"])
        else:  # 其余类型一律当下载处理，不让浏览器在本页面的源下渲染上传的 HTML/SVG
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%s" % quote(info["name"]))
        self.send_header("Content-Length", str(info["size"]))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        left = info["size"]  # 只发 Content-Length 声明的字节数
        while left > 0:
            chunk = file.read(min(left, 1 << 20))
            if not chunk:
                break
            self.wfile.write(chunk)
            left -= len(chunk)
        if left:
            self.close_connection = True

    def handle_upload(self, gid):
        """POST /api/groups/<id>/upload?name=文件名，请求体就是文件内容。"""
        previous_close = self.close_connection
        self.close_connection = True  # 出错时请求体可能没读完，这条连接不再复用
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        group = self.service.get_group(gid)
        if not group:
            return self.send_json({"error": "群不存在"}, 404)
        if n <= 0:
            return self.send_json({"error": "文件是空的"}, 400)
        if n > MAX_UPLOAD:
            return self.send_json({"error": "文件太大（上限 %s）" % fmt_size(MAX_UPLOAD)}, 413)
        name = (parse_qs(self.path.partition("?")[2]).get("name") or [""])[0]
        try:
            info = save_upload(group, name, self.rfile, n)
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        except OSError as e:
            return self.send_json({"error": "保存失败：%s" % e}, 500)
        self.close_connection = previous_close
        self.send_json(info)

    def do_GET(self):
        if not self.allowed(False):
            return self.send_json({"error": "forbidden"}, 403)
        path = self.path.split("?", 1)[0]
        try:
            if path == "/":
                with open(os.path.join(BASE, "src", "chat.html"), "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            elif path == "/api/state":
                self.send_json({"agents": list(self.service.get_agents().values()),
                                "groups": self.service.group_summaries(),
                                "default_dir": self.service.groups_dir,
                                "first_run": self.service.is_first_run()})
            elif path == "/api/todos":
                self.send_json({"todos": self.service.list_todos()})
            elif path == "/api/todo-calendar":
                self.send_json(self.service.todo_calendar(parse_qs(self.path.partition("?")[2])))
            elif path == "/api/todo-history":
                self.send_json(self.service.todo_history(parse_qs(self.path.partition("?")[2])))
            elif path == "/api/agents/check":
                self.send_json({"agents": self.service.check_agents()})
            elif path == "/api/settings":
                self.send_json({"settings": self.service.get_settings()})
            elif path == "/api/history":
                self.send_json(self.service.search_history(parse_qs(self.path.partition("?")[2])))
            elif path == "/api/events":
                self.serve_events()
            else:
                m = re.match(r"^/api/groups/(\d+)$", path)
                f = re.match(r"^/api/groups/(\d+)/files/([^/]+)$", path)
                if m:
                    self.send_json(self.service.group_detail(int(m.group(1))))
                elif f:
                    self.serve_file(int(f.group(1)), unquote(f.group(2)))
                else:
                    self.send_json({"error": "not found"}, 404)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)

    def do_POST(self):
        if not self.allowed(True):
            self.close_connection = True
            return self.send_json({"error": "forbidden"}, 403)
        path = self.path.split("?", 1)[0]
        m = re.match(r"^/api/groups/(\d+)/upload$", path)
        if m:
            return self.handle_upload(int(m.group(1)))
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n < 0:
                raise ValueError("无效的 Content-Length")
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
            if not isinstance(body, dict):
                raise ValueError("请求体必须是 JSON 对象")
            if path == "/api/groups":
                return self.send_json(self.service.create_group(body.get("name"), body.get("cwd"), body.get("perm")))
            if path == "/api/rescan":
                return self.send_json({"agents": list(self.service.rescan().values())})
            if path == "/api/todos":
                return self.send_json(self.service.save_todo(None, body))
            if path == "/api/settings":
                return self.send_json({"settings": self.service.save_settings(body.get("settings", body))})
            m = re.match(r"^/api/agents/([a-z]+)/ping$", path)
            if m:
                return self.send_json(self.service.ping_agent(m.group(1)))
            m = re.match(r"^/api/agents/([a-z]+)/link$", path)
            if m:
                return self.send_json(self.service.link_agent(m.group(1)))
            m = re.match(r"^/api/todos/(\d+)/(update|delete)$", path)
            if m:
                tid = int(m.group(1))
                return self.send_json(self.service.save_todo(tid, body) if m.group(2) == "update" else self.service.delete_todo(tid))
            m = re.match(r"^/api/groups/(\d+)/(messages|update|delete)$", path)
            if m:
                gid, action = int(m.group(1)), m.group(2)
                if action == "messages":
                    return self.send_json(self.service.send_user_message(gid, body.get("body"), body.get("reply_to"),
                                                                 body.get("attachments")))
                if action == "update":
                    return self.send_json(self.service.update_group(gid, body))
                return self.send_json(self.service.delete_group(gid))
            m = re.match(r"^/api/members/(\d+)/rename$", path)
            if m:
                return self.send_json({"member": self.service.rename_member(int(m.group(1)), body.get("name"))})
            m = re.match(r"^/api/members/(\d+)/reset$", path)
            if m:
                return self.send_json(self.service.reset_member_session(int(m.group(1))))
            m = re.match(r"^/api/members/(\d+)/delete$", path)
            if m:
                return self.send_json(self.service.remove_member(int(m.group(1))))
            m = re.match(r"^/api/members/(\d+)/stop$", path)
            if m:
                self.service.sessions.stop(int(m.group(1)))
                return self.send_json({"ok": True})
            m = re.match(r"^/api/messages/(\d+)/recall$", path)
            if m:
                return self.send_json(self.service.recall_message(int(m.group(1))))
            self.send_json({"error": "not found"}, 404)
        except ValueError as e:
            self.close_connection = True
            self.send_json({"error": str(e)}, 400)

    def serve_events(self):
        self.close_connection = True
        with self.service.subscribe() as client:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b": ok\n\n")
                self.wfile.flush()
                while True:
                    try:
                        data = client.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    else:
                        if data is None:
                            return
                        self.wfile.write(("data: %s\n\n" % data).encode("utf-8"))
                    self.wfile.flush()
            except OSError:
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = not WINDOWS  # Windows 上此选项允许多个进程绑定同一端口

    def __init__(self, address, service):
        self.service = service
        self._requests = set()
        self._requests_lock = threading.Lock()
        super().__init__(address, Handler, bind_and_activate=False)
        try:
            self.server_bind()
            self.server_activate()
        except BaseException:
            super().server_close()
            raise

    def server_bind(self):
        # Skip HTTPServer's socket.getfqdn(host), which can block on macOS reverse DNS.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def process_request(self, request, address):
        with self._requests_lock:
            self._requests.add(request)
        super().process_request(request, address)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            with self._requests_lock:
                self._requests.discard(request)

    def server_close(self):
        self.service.disconnect_clients()
        with self._requests_lock:
            for request in self._requests:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()

    def handle_error(self, request, address):
        import sys
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, address)
