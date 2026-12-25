"""Schedule turns serially per member and concurrently across members."""
import inspect
import logging
import os
import re
import threading
import time
from collections import deque

from .agents import TurnCancellation
from .paths import now

MAX_STREAM_CHARS = 60000
MAX_TRACE_ITEMS = 500
STREAM_PUSH_INTERVAL = 0.12
DEAD_SESSION_RE = re.compile(
    r"(?:start a new conversation|encrypted (?:reasoning items|history)|"
    r"requires its original account|(?:the\s+)?binding is missing|"
    r"upstream account bound to this conversation|"
    r"(?:session|conversation|thread)\s+(?:not found|expired|does not exist|is unavailable)|"
    r"no conversation found with session id)",
    re.IGNORECASE,
)


def is_dead_session_error(error):
    return bool(error and DEAD_SESSION_RE.search(str(error)))


class Sessions:
    def __init__(self, service, run_turn):
        self.service = service
        self.run_turn = run_turn
        try:
            self._supports_stream = "on_stream" in inspect.signature(run_turn).parameters
        except (TypeError, ValueError):
            self._supports_stream = False
        self._lock = threading.Lock()
        self._workers = {}
        self._closing = False

    def status(self, member_id):
        with self._lock:
            worker = self._workers.get(member_id)
            if not worker or (worker.turn is None and not worker.jobs):
                return {}
            return {
                "state": "running" if worker.turn else "queued",
                "queued": len(worker.jobs),
                "activity": worker.activity,
                "trigger_id": worker.trigger_id,
                "started_at": worker.started_at,
                "started_ts": worker.started_ts,
                "stream_text": worker.stream_text,
                "trace": list(worker.trace),
                "trace_total": worker.trace_total,
            }

    def submit(self, member_id, prompt, trigger_id, hop=0):
        with self._lock:
            if self._closing:
                raise ValueError("工作群服务正在退出")
            worker = self._workers.get(member_id)
            if not worker:
                worker = self._workers[member_id] = Worker(self, member_id)
                worker.start()
            worker.jobs.append((prompt, trigger_id, hop))
        self.service.push_member(member_id)

    def stop(self, member_id):
        with self._lock:
            worker = self._workers.get(member_id)
            turn = worker and worker.request_stop()
        if turn:
            turn.terminate()
        if worker:
            self.service.push_member(member_id)

    def cancel_trigger(self, trigger_id):
        """Cancel queued or currently running turns triggered by trigger_id."""
        to_terminate = []
        affected = []
        with self._lock:
            for mid, worker in list(self._workers.items()):
                removed = False
                if worker.jobs:
                    kept = deque(job for job in worker.jobs if job[1] != trigger_id)
                    if len(kept) != len(worker.jobs):
                        worker.jobs = kept
                        removed = True
                running_match = worker.turn is not None and worker.trigger_id == trigger_id
                if running_match:
                    worker.turn.silent = True
                    worker.turn.cancelled.set()
                    to_terminate.append(worker.turn)
                if removed or running_match:
                    affected.append(mid)
        for turn in to_terminate:
            turn.terminate()
        for mid in affected:
            self.service.push_member(mid)
        return affected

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
        self.trigger_id = None
        self.started_at = ""
        self.started_ts = None
        self.stream_text = ""
        self.trace = []
        self.trace_total = 0
        self._last_push = 0.0
        self._flush_timer = None

    def request_stop(self):
        """Clear pending work and mark the current turn while holding the scheduler lock."""
        self.jobs.clear()
        if self.turn:
            self.turn.cancelled.set()
        return self.turn

    def _cancel_flush(self):
        timer = self._flush_timer
        self._flush_timer = None
        if timer:
            timer.cancel()

    def _flush_stream(self):
        with self.sessions._lock:
            self._flush_timer = None
            if self.turn is None:
                return
            self._last_push = time.monotonic()
        self.service.push_member(self.member_id)

    def set_activity(self, activity):
        text = str(activity or "")
        with self.sessions._lock:
            self.activity = text
            if text and (not self.trace or self.trace[-1]["text"] != text):
                self.trace.append({"t": now()[11:19], "text": text})
                self.trace_total += 1
                if len(self.trace) > MAX_TRACE_ITEMS:
                    self.trace = self.trace[-MAX_TRACE_ITEMS:]
            self._cancel_flush()
            self._last_push = time.monotonic()
        self.service.push_member(self.member_id)

    def set_stream(self, text):
        clipped = str(text or "")
        if len(clipped) > MAX_STREAM_CHARS:
            clipped = "…（前文已折叠）\n\n" + clipped[-MAX_STREAM_CHARS:]
        push_now = False
        with self.sessions._lock:
            if clipped == self.stream_text:
                return
            self.stream_text = clipped
            elapsed = time.monotonic() - self._last_push
            if elapsed >= STREAM_PUSH_INTERVAL:
                self._cancel_flush()
                self._last_push = time.monotonic()
                push_now = True
            elif self._flush_timer is None:
                delay = max(0.02, STREAM_PUSH_INTERVAL - elapsed)
                timer = threading.Timer(delay, self._flush_stream)
                timer.daemon = True
                self._flush_timer = timer
                timer.start()
        if push_now:
            self.service.push_member(self.member_id)

    def run(self):
        while True:
            with self.sessions._lock:
                if not self.jobs:
                    self._cancel_flush()
                    try:
                        self.service.push_member(self.member_id, status={})
                    finally:
                        del self.sessions._workers[self.member_id]
                    return
                prompt, trigger_id, hop = self.jobs.popleft()
                self.turn = TurnCancellation()
                self.trigger_id = trigger_id
                self.started_at = now()
                self.started_ts = time.time()
                self.stream_text = ""
                self.activity = "启动中…"
                self.trace = [{"t": self.started_at[11:19], "text": "启动中…"}]
                self.trace_total = 1
                self._last_push = time.monotonic()
            try:
                self.service.push_member(self.member_id)
                self.run_one(prompt, trigger_id, hop)
            except Exception:
                logging.exception("Unhandled turn failure for member %s", self.member_id)
            finally:
                with self.sessions._lock:
                    self._cancel_flush()
                    self.turn = None
                    self.trigger_id = None
                    self.started_at = ""
                    self.started_ts = None
                    self.stream_text = ""
                    self.activity = ""
                    self.trace = []
                    self.trace_total = 0

    def run_one(self, prompt, trigger_id, hop=0):
        member = self.service.get_member(self.member_id)
        group = member and self.service.get_group(member["group_id"])
        if not group:
            return

        def save_session(session_id):
            if session_id and not member["session_id"]:
                self.service.save_session(self.member_id, session_id)
                member["session_id"] = session_id

        def post(sender, kind, body, meta=None):
            self.service.post_message(group["id"], sender, kind, body, trigger_id, meta=meta)

        def post_stopped():
            if self.turn.silent:
                return
            with self.sessions._lock:
                partial = (self.stream_text or "").strip()
                trace = list(self.trace)
                trace_total = self.trace_total
                activity = self.activity
                started_at = self.started_at
                started_ts = self.started_ts
            real_trace = [s for s in trace if s.get("text") and s.get("text") != "启动中…"]
            if partial or real_trace:
                meta = {
                    "stopped": True,
                    "started_at": started_at,
                    "stopped_at": now(),
                    "elapsed": round(max(0.0, time.time() - started_ts), 1) if started_ts else None,
                    "activity": activity,
                    "trace": trace,
                    "trace_total": trace_total,
                }
                post(member["name"], "agent", partial, meta=meta)
            else:
                post("system", "system", "已停止 %s" % member["name"])

        def invoke_turn(cur_member, cur_prompt):
            if self.sessions._supports_stream:
                return self.sessions.run_turn(
                    agent, cur_member, group, cur_prompt, self.set_activity, save_session, self.turn,
                    on_stream=self.set_stream,
                )
            return self.sessions.run_turn(agent, cur_member, group, cur_prompt, self.set_activity, save_session, self.turn)

        try:
            agent = self.service.get_agents().get(member["agent"])
            if not agent:
                raise RuntimeError("本机找不到 %s，请重新扫描" % member["agent"])
            os.makedirs(group["cwd"], exist_ok=True)
            had_session = bool(member["session_id"])
            text, error = invoke_turn(member, prompt)
            if (
                not self.turn.cancelled.is_set()
                and had_session
                and error
                and not (text or "").strip()
                and is_dead_session_error(error)
            ):
                self.service.clear_session(self.member_id)
                member = dict(member, session_id=None)
                post(
                    "system",
                    "system",
                    "%s 的旧会话已失效，已自动重置为新会话并带近期上下文重试" % member["name"],
                )
                self.set_activity("旧会话失效，已自动开新会话重试…")
                retry_prompt = self.service.build_recovery_prompt(group, member, trigger_id, hop=hop) or prompt
                text, error = invoke_turn(member, retry_prompt)
        except Exception as exc:
            if self.turn.cancelled.is_set():
                post_stopped()
            else:
                post("system", "system", "%s 运行失败：%s" % (member["name"], exc))
            return
        if self.turn.cancelled.is_set():
            post_stopped()
            return
        if error:
            post("system", "system", "%s 出错：%s" % (member["name"], error))
        if text or not error:
            self.service.post_agent_reply(group["id"], member, text or "（没有文字输出）", trigger_id, hop=hop)
