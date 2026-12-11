"""Attachment storage and prompt formatting for workgroups."""
import mimetypes
import os
import re
import uuid
from datetime import datetime

UPLOAD_DIR = ".aihub-uploads"  # 群里上传的图片/文件存到「群工作目录/这个子目录」，这样沙箱里的 agent 也读得到
MAX_UPLOAD = 200 * 1024 * 1024
INLINE_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp"}  # 只有这些会在页面里直接显示


def uploads_dir(group):
    return os.path.join(group["cwd"], UPLOAD_DIR)


def fmt_size(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024.0


def attachment_info(group, stored):
    """按存盘文件名取附件信息；文件名不合法或文件不存在返回 None。"""
    if (not isinstance(stored, str) or not stored or stored.startswith(".")
            or stored != os.path.basename(stored) or "\\" in stored):
        return None
    path = os.path.join(uploads_dir(group), stored)
    if not os.path.isfile(path):
        return None
    parts = stored.split("-", 3)  # 日期-时间-随机-原文件名
    name = parts[3] if len(parts) == 4 else stored
    ext = os.path.splitext(name)[1].lower()
    return {"file": stored, "name": name, "size": os.path.getsize(path), "image": ext in INLINE_IMAGES,
            "mime": INLINE_IMAGES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"}


def save_upload(group, name, stream, length):
    """把上传的内容流式写进群工作目录下的 UPLOAD_DIR，返回附件信息。"""
    name = os.path.basename((name or "").replace("\\", "/"))
    name = re.sub(r"[\x00-\x1f\x7f/\\:]+", "_", name).strip().lstrip(".")[-120:] or "file"
    d = uploads_dir(group)
    os.makedirs(d, exist_ok=True)
    ignore = os.path.join(d, ".gitignore")
    if not os.path.exists(ignore):  # 工作目录是 git 仓库时不让上传的文件混进提交
        with open(ignore, "w", encoding="utf-8") as f:
            f.write("*\n")
    stored = "%s-%s-%s" % (datetime.now().strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4], name)
    tmp, left = os.path.join(d, "." + stored + ".part"), length
    try:
        with open(tmp, "wb") as f:
            while left > 0:
                chunk = stream.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            raise ValueError("上传中断，文件不完整")
        os.replace(tmp, os.path.join(d, stored))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return attachment_info(group, stored)


def attachment_lines(group, atts):
    return "\n".join("- %s（%s，%s）：%s" % (a["name"], a["mime"], fmt_size(a["size"]),
                                           os.path.join(uploads_dir(group), a["file"])) for a in atts)


def quote_lines(text, limit=20000):
    if len(text) > limit:
        text = text[:limit] + "\n…（过长，已截断）"
    return "\n".join("> " + line for line in text.splitlines())


def build_prompt(group, member, msg, quoted, all_members, hop=0, max_hops=6):
    parts = []
    if not member["session_id"]:
        others = [m["name"] for m in all_members if m["id"] != member["id"]]
        parts.append(
            "你被拉进了一个多 agent 工作群「%s」，你在群里的名字是 %s。"
            "用户或群内其他成员会在群里 @%s 给你派活，或者回复你的消息继续对话。"
            "你这一轮的最终回复会被原样转发回群里，群里看不到你的中间过程，所以最终回复要自包含、说清结果。"
            "如需请群内其他已有成员继续处理或评审，可在最终回复正文中直接 @成员名（会自动转发给对方；若只是提及名字而不希望触发对方，请用反引号包裹如 `@成员名`）。"
            "工作目录：%s。%s"
            % (group["name"], member["name"], member["name"], group["cwd"],
               "群里的其他成员：%s。" % "、".join(others) if others else ""))
    if quoted:
        if quoted["sender"] == member["name"]:
            excerpt = " ".join(quoted["body"].split())
            parts.append("（%s 在回复你之前的消息 #%d：「%s」）"
                         % (msg["sender"], quoted["id"], excerpt[:200] + ("…" if len(excerpt) > 200 else "")))
        else:
            text = "[%s 引用了 %s 的消息 #%d]\n%s" % (msg["sender"], quoted["sender"], quoted["id"],
                                                 quote_lines(quoted["body"]))
            if quoted.get("attachments"):
                text += "\n被引用消息的附件（本机路径）：\n" + attachment_lines(group, quoted["attachments"])
            parts.append(text)
    if msg.get("kind") == "agent" and hop > 0:
        parts.append(
            "（这是群成员 %s @你触发的协作接力，当前第 %d/%d 轮；如果问题已解决或等待用户拍板，请直接给出结论，不要再 @其他成员）"
            % (msg["sender"], hop, max_hops)
        )
    text = "[群消息 #%d · 来自 %s · 你是 %s]\n%s" % (msg["id"], msg["sender"], member["name"], msg["body"])
    if msg.get("attachments"):
        text = text.rstrip("\n") + ("\n\n这条消息带了 %d 个附件，已保存在本机，请按路径直接读取（图片就用看图/读文件工具打开）：\n%s"
                                    % (len(msg["attachments"]), attachment_lines(group, msg["attachments"])))
    parts.append(text)
    return "\n\n".join(parts)
