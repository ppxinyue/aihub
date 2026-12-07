#!/bin/bash
# AI 状态音效：ai-sound.sh <done|waiting|error> [agent]
# 被 Claude Code / Codex / aihub 群聊 的 hook 调用。立即返回，不阻塞调用方。
# 换音效：改下面三个路径（任何 afplay 能播的文件都行）。
# 临时静音：export AI_SOUND=off，或 touch ~/home/aihub/hooks/mute
SOUND_DONE="/System/Library/Sounds/Glass.aiff"
SOUND_WAITING="/System/Library/Sounds/Ping.aiff"
SOUND_ERROR="/System/Library/Sounds/Basso.aiff"
VOLUME="1"

kind="${1:-done}"
agent="${2:-unknown}"
dir="$(cd "$(dirname "$0")" && pwd)"

# 触发记录（只留最近 200 行），排查「为什么没响」时看这里
log="$dir/sound.log"
echo "$(date '+%F %T') $agent $kind" >> "$log" 2>/dev/null
if [ "$(wc -l < "$log" 2>/dev/null || echo 0)" -gt 400 ]; then tail -n 200 "$log" > "$log.tmp" && mv "$log.tmp" "$log"; fi

[ "$AI_SOUND" = "off" ] && exit 0
[ -e "$dir/mute" ] && exit 0

case "$kind" in
  done)    file="$SOUND_DONE" ;;
  waiting) file="$SOUND_WAITING" ;;
  error)   file="$SOUND_ERROR" ;;
  *) exit 0 ;;
esac
[ -f "$file" ] || exit 0

# 同一种音效 2 秒内只响一次（多个 hook 同时触发时去重）
stamp="${TMPDIR:-/tmp}/ai-sound-$kind.stamp"
now=$(date +%s)
last=$(cat "$stamp" 2>/dev/null || echo 0)
[ $((now - last)) -lt 2 ] && exit 0
echo "$now" > "$stamp"

nohup /usr/bin/afplay -v "$VOLUME" "$file" >/dev/null 2>&1 &
exit 0
