"""Schedule turns serially per member and concurrently across members."""
import logging
import os
import threading
from collections import deque

from .agents import TurnCancellation


class Sessions:
    def __init__(self, service, run_turn):
        self.service = service
        self.run_turn = run_turn
        self._lock = threading.Lock()
        self._workers = {}
        self._closing = False

    def status(self, member_id):
        with self._lock:
            worker = self._workers.get(member_id)
            if not worker or (worker.turn is None and not worker.jobs):
                return {}
            return {"state": "running" if worker.turn else "queued",
                    "queued": len(worker.jobs), "activity": worker.activity}

    def submit(self, member_id, prompt, trigger_id):
        with self._lock:
            if self._closing:
                raise ValueError("工作群服务正在退出")
            worker = self._workers.get(member_id)
            if not worker:
                worker = self._workers[member_id] = Worker(self, member_id)
                worker.start()
            worker.jobs.append((prompt, trigger_id))
        self.service.push_member(member_id)

    def stop(self, member_id):
        with self._lock:
            worker = self._workers.get(member_id)
            turn = worker and worker.request_stop()
        if turn:
            turn.terminate()
        if worker:
            self.service.push_member(member_id)

    def close(self):
        with self._lock:
            self._closing = True
            workers = list(self._workers.values())
            turns = [worker.request_stop() for worker in workers]
        for turn in turns:
            if turn:
                turn.terminate()
        for worker in workers:
            worker.join()


class Worker(threading.Thread):
    def __init__(self, sessions, member_id):
        super().__init__(daemon=True)
        self.sessions = sessions
        self.service = sessions.service
        self.member_id = member_id
        self.jobs = deque()
        self.turn = None
        self.activity = ""

    def request_stop(self):
        """Clear pending work and mark the current turn while holding the scheduler lock."""
        self.jobs.clear()
        if self.turn:
            self.turn.cancelled.set()
        return self.turn

    def set_activity(self, activity):
        with self.sessions._lock:
            self.activity = activity
        self.service.push_member(self.member_id)

    def run(self):
        while True:
            with self.sessions._lock:
                if not self.jobs:
                    try:
                        self.service.push_member(self.member_id, status={})
                    finally:
                        del self.sessions._workers[self.member_id]
                    return
                prompt, trigger_id = self.jobs.popleft()
                self.turn = TurnCancellation()
                self.activity = "启动中…"
            try:
                self.service.push_member(self.member_id)
                self.run_one(prompt, trigger_id)
            except Exception:
                logging.exception("Unhandled turn failure for member %s", self.member_id)
            finally:
                with self.sessions._lock:
                    self.turn = None
                    self.activity = ""

    def run_one(self, prompt, trigger_id):
        member = self.service.get_member(self.member_id)
        group = member and self.service.get_group(member["group_id"])
        if not group:
            return

        def save_session(session_id):
            if session_id and not member["session_id"]:
                self.service.save_session(self.member_id, session_id)
                member["session_id"] = session_id

        def post(sender, kind, body):
            self.service.post_message(group["id"], sender, kind, body, trigger_id)

        try:
            agent = self.service.get_agents().get(member["agent"])
            if not agent:
                raise RuntimeError("本机找不到 %s，请重新扫描" % member["agent"])
            os.makedirs(group["cwd"], exist_ok=True)
            text, error = self.sessions.run_turn(agent, member, group, prompt, self.set_activity, save_session, self.turn)
        except Exception as exc:
            if self.turn.cancelled.is_set():
                post("system", "system", "已停止 %s" % member["name"])
            else:
                post("system", "system", "%s 运行失败：%s" % (member["name"], exc))
            return
        if self.turn.cancelled.is_set():
            post("system", "system", "已停止 %s" % member["name"])
            return
        if error:
            post("system", "system", "%s 出错：%s" % (member["name"], error))
        if text or not error:
            post(member["name"], "agent", text or "（没有文字输出）")
