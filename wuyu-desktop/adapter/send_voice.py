#!/usr/bin/env python3
"""微信原生语音条发送（桌面微信 + 虚拟声卡喂录音）。

用法: python3 send_voice.py 会话名 音频文件
原理: pactl 建 null sink，默认 source 切到其 monitor，微信录音采虚拟声卡；
      点「发语音」开始录音，paplay 播放音频，播完立即点「发送语音」。
静音控制: 音频先裁首尾静音（ffmpeg silenceremove），录音前后等待压到最小，
      语音条时长与音频时长差目标 ≤1 秒。
环境: DISPLAY / XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS 需指向桌面会话。
"""
from contextlib import suppress
import os
import re
import subprocess
import sys
import time

SINK = "wuyu_voice"
_VOICE_LABEL = re.compile(
    r'(?:\[语音\]|语音)[ \t\u00a0\u3000]*([1-9][0-9]?)[ \t\u00a0\u3000]*'
    r'(?:秒|["″”](?:[ \t\u00a0\u3000]*秒)?)'
)


def parse_voice_duration(label):
    """Parse a complete WeChat preview or AT-SPI label, never a sender or sentence."""
    if not isinstance(label, str):
        return None
    match = _VOICE_LABEL.fullmatch(label.strip(" \t\u00a0\u3000"))
    if match:
        seconds = int(match[1])
        if seconds <= 60:
            return seconds
    return None


def run(cmd, timeout=30, check=True):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       env=dict(os.environ))
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} 失败: {(p.stderr or p.stdout).strip()}")
    return p.stdout.strip()


def find_button(names):
    """只遍历可见控件，跳过聊天记录和会话列表，拒绝同名按钮。"""
    import wxcal as ui
    Atspi, GLib = ui._atspi()
    found = []
    for node, role, name in ui._walk(ui._app(Atspi), Atspi, GLib):
        if role == "push button" and name in names:
            try:
                ext = node.get_extents(Atspi.CoordType.SCREEN)
                if ext.width > 0 and ext.height > 0 and node.get_state_set().contains(Atspi.StateType.SHOWING):
                    found.append((name, ext.x + ext.width // 2,
                                  ext.y + ext.height // 2, node))
            except Exception:
                pass
    return found[0] if len(found) == 1 else None


def click(x, y):
    run(["xdotool", "mousemove", str(x), str(y), "click", "1"], timeout=10)


def wait_button(names, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        btn = find_button(names)
        if btn:
            return btn
        time.sleep(0.15)
    return None


def prepare_wav(src, directory, timeout=12, *, mp3_only=False):
    """转 48k 单声道 wav 并裁首尾静音，返回 (wav路径, 时长秒)。

    有 ffmpeg 用 silenceremove；没有则 gst-launch 解码 + Python 按振幅裁剪。
    """
    wav = os.path.join(directory, "send.wav")
    import shutil
    if shutil.which("ffmpeg"):
        af = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
              "areverse,"
              "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
              "areverse")
        fmt = ["-f","mp3"] if mp3_only else []
        run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-protocol_whitelist", "file,pipe",
             *fmt, "-i", src, "-t", "56", "-af", af,
             "-ar", "48000", "-ac", "1", wav], timeout=timeout)
    else:
        raw = os.path.join(directory, "raw.wav")
        parser = ["mpegaudioparse", "!"] if mp3_only else []
        run(["gst-launch-1.0", "-q", "filesrc", f"location={src}", "!",
             *parser, "decodebin", "!", "audioconvert", "!", "audioresample", "!",
             "audio/x-raw,format=S16LE,rate=48000,channels=1", "!", "wavenc", "!",
             "filesink", f"location={raw}"], timeout=timeout)
        _trim_silence(raw, wav)
    import wave
    with wave.open(wav) as w:
        dur = w.getnframes() / w.getframerate()
    return wav, dur


def _trim_silence(src, dst, threshold=300, keep_ms=50):
    """按振幅裁掉 wav 首尾静音（16-bit PCM），各留 keep_ms。"""
    from array import array
    import wave
    with wave.open(src) as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1 or w.getnframes() > w.getframerate()*60:
            raise ValueError("invalid_audio")
        params, frames = w.getparams(), w.readframes(w.getnframes())
    samples = array("h", frames)
    if sys.byteorder == "big":
        samples.byteswap()
    first = next((i for i, s in enumerate(samples) if abs(s) > threshold), None)
    if first is None:
        raise ValueError("empty_audio")
    last = next((i for i in range(len(samples) - 1, -1, -1)
                 if abs(samples[i]) > threshold), len(samples) - 1)
    keep = int(params.framerate * keep_ms / 1000)
    first, last = max(0, first - keep), min(len(samples), last + keep)
    with wave.open(dst, "wb") as w:
        w.setparams(params)
        w.writeframes(frames[first*2:last*2])


def _active(ui, opened, name, a):
    title = opened["target"]["title"]
    title.clear_cache()
    if (not title.get_state_set().contains(a.StateType.SHOWING)
            or ui._norm(title.get_name()) != name
            or ui._xdotool("getactivewindow").stdout.strip() != str(opened["geometry"][0])):
        raise RuntimeError("voice_target_changed")


def _checked_click(ui, opened, name, a, btn):
    _active(ui, opened, name, a)
    node = btn[3]
    node.clear_cache()
    rect = node.get_extents(a.CoordType.SCREEN)
    if (node.get_name() != btn[0] or not node.get_state_set().contains(a.StateType.SHOWING)
            or not rect.x <= btn[1] < rect.x + rect.width
            or not rect.y <= btn[2] < rect.y + rect.height):
        raise RuntimeError("voice_button_changed")
    click(btn[1], btn[2])


def _tail(opened):
    view = opened["target"]["messages"]
    view.clear_cache()
    count = view.get_child_count()
    rows = []
    for i in range(max(count-3, 0), count):
        item = view.get_child_at_index(i)
        item.clear_cache()
        rows.append(item.get_name())
    view.clear_cache()
    if view.get_child_count() != count:
        return None  # A mixed snapshot must not count as an appended bubble.
    return count, rows


def _new_voice(before, after, dur):
    if not before or not after or not 0 < dur <= 55:
        return None
    count, rows = before
    new_count, tail = after
    if (count < 1 or new_count not in (count, count + 1)
            or len(rows) != min(3, count) or len(tail) != min(3, new_count)):
        return None
    # A virtualized view may shift by one without growing. Require two
    # retained bubbles and reject a mere label change in the last row.
    if new_count == count and (len(rows) < 3 or rows[:-1] == tail[:-1]):
        return None
    overlap = tail[:-1]
    if not any(overlap) or rows[-len(overlap):] != overlap:
        return None
    seconds = parse_voice_duration(tail[-1])
    return seconds if seconds is not None and dur - 1 < seconds <= dur + 1.5 else None


def send_prepared(name, wav, dur, guard, expires):
    """Only the desktop interaction belongs inside the exclusive UI section."""
    import wxcal as ui
    if not 0 < dur <= 55 or expires-time.time() < dur+4:
        return False, "insufficient_time"
    a, _ = ui._atspi()
    opened = ui.open_chat(name, require_clean_composer=True)
    btn = wait_button({"发语音"}, timeout=3)
    if not btn:
        return False, "voice_button_missing"
    orig_source = run(["pactl", "get-default-source"], timeout=3)
    if not orig_source:
        return False, "missing_audio_source"
    module_id = None
    play = None
    recording = False
    try:
        module_id = run(["pactl", "load-module", "module-null-sink",
                         f"sink_name={SINK}",
                         "sink_properties=device.description=WuyuVoice"], timeout=3)
        run(["pactl", "set-default-source", f"{SINK}.monitor"], timeout=3)
        if run(["pactl", "get-default-source"], timeout=3) != f"{SINK}.monitor":
            return False, "audio_route_changed"
        guard()
        if expires-time.time() < dur+2:
            return False, "insufficient_time"
        _checked_click(ui, opened, name, a, btn)
        recording = True
        # 录音随点击立即开始：短等界面响应后马上播放，头部静音最小；
        # 「发送语音」按钮在播放期间并行定位（AT-SPI 全树扫描慢，不能串行等）
        time.sleep(0.35)
        play = subprocess.Popen(["paplay", f"--device={SINK}", wav],
                                env=dict(os.environ))
        send_btn = wait_button({"发送语音"}, timeout=4)
        if play.wait(timeout=dur + 3) != 0:
            return False, "playback_failed"
        if not send_btn:
            return False, "录音界面未出现「发送语音」按钮"
        before = _tail(opened)
        if not before or not before[1]:
            return False, "voice_baseline_unavailable"
        guard(voice_click=True)
        if expires <= time.time():
            return False, "expired"
        _checked_click(ui, opened, name, a, send_btn)
        recording = False
        until = time.monotonic()+2.5
        while time.monotonic() < until:
            duration = _new_voice(before, _tail(opened), dur)
            _active(ui, opened, name, a)
            if duration:
                return True, f"sent voice {duration}s"
            time.sleep(.1)
        return False, "unconfirmed"
    finally:
        if play is not None and play.poll() is None:
            with suppress(Exception):
                play.kill()
                play.wait(timeout=1)
        if recording:
            with suppress(Exception):
                cancel = find_button({"取消"})
                if cancel:
                    _checked_click(ui, opened, name, a, cancel)
        with suppress(Exception):
            if run(["pactl", "get-default-source"], timeout=3) == f"{SINK}.monitor":
                run(["pactl", "set-default-source", orig_source], timeout=3)
        if module_id:
            with suppress(Exception):
                run(["pactl", "unload-module", module_id], timeout=3)


if __name__ == "__main__":
    if len(sys.argv)<3:
        sys.exit(2)
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"service"))
    from delivery import cli
    sys.exit(cli(sys.argv[1],sys.argv[2],sys.argv[3:],"voice"))
