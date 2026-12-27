#!/usr/bin/env python3
"""微信原生语音条发送（桌面微信 + 虚拟声卡喂录音）。

用法: python3 send_voice.py 会话名 音频文件
原理: pactl 建 null sink，默认 source 切到其 monitor，微信录音采虚拟声卡；
      点「发语音」开始录音，paplay 播放音频，播完立即点「发送语音」。
静音控制: 音频先裁首尾静音（ffmpeg silenceremove），录音前后等待压到最小，
      语音条时长与音频时长差目标 ≤1 秒。
环境: DISPLAY / XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS 需指向桌面会话。
"""
import os
import re
import subprocess
import sys
import time

SINK = "wuyu_voice"


def run(cmd, timeout=30, check=True):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       env=dict(os.environ))
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} 失败: {(p.stderr or p.stdout).strip()}")
    return p.stdout.strip()


def find_button(names):
    """AT-SPI 找 push button，返回中心坐标 (x, y) 或 None。"""
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    desktop = Atspi.get_desktop(0)
    found = []

    def walk(node):
        try:
            name = node.get_name() or ""
            role = node.get_role_name()
        except Exception:
            return
        if role == "push button" and name in names:
            try:
                ext = node.get_extents(Atspi.CoordType.SCREEN)
                if ext.width > 0 and ext.height > 0:
                    found.append((name, ext.x + ext.width // 2,
                                  ext.y + ext.height // 2))
            except Exception:
                pass
        for i in range(node.get_child_count()):
            child = node.get_child_at_index(i)
            if child:
                walk(child)

    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app and (app.get_name() or "").lower() == "wechat":
            walk(app)
    if not found:
        return None
    # 同名多按钮时取最靠右下（输入区）
    found.sort(key=lambda t: (t[2], t[1]))
    return found[-1]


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


def prepare_wav(src):
    """转 48k 单声道 wav 并裁首尾静音，返回 (wav路径, 时长秒)。

    有 ffmpeg 用 silenceremove；没有则 gst-launch 解码 + Python 按振幅裁剪。
    """
    wav = "/tmp/wuyu_voice_send.wav"
    import shutil
    if shutil.which("ffmpeg"):
        af = ("silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
              "areverse,"
              "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05,"
              "areverse")
        run(["ffmpeg", "-y", "-v", "error", "-i", src, "-af", af,
             "-ar", "48000", "-ac", "1", wav], timeout=60)
    else:
        raw = "/tmp/wuyu_voice_raw.wav"
        run(["gst-launch-1.0", "-q", "filesrc", f"location={src}", "!",
             "decodebin", "!", "audioconvert", "!", "audioresample", "!",
             "audio/x-raw,rate=48000,channels=1", "!", "wavenc", "!",
             "filesink", f"location={raw}"], timeout=60)
        _trim_silence(raw, wav)
    import wave
    with wave.open(wav) as w:
        dur = w.getnframes() / w.getframerate()
    return wav, dur


def _trim_silence(src, dst, threshold=300, keep_ms=50):
    """按振幅裁掉 wav 首尾静音（16-bit PCM），各留 keep_ms。"""
    import struct
    import wave
    with wave.open(src) as w:
        params, frames = w.getparams(), w.readframes(w.getnframes())
    samples = struct.unpack(f"<{len(frames) // 2}h", frames)
    first = next((i for i, s in enumerate(samples) if abs(s) > threshold), 0)
    last = next((i for i in range(len(samples) - 1, -1, -1)
                 if abs(samples[i]) > threshold), len(samples) - 1)
    keep = int(params.framerate * keep_ms / 1000)
    first, last = max(0, first - keep), min(len(samples), last + keep)
    with wave.open(dst, "wb") as w:
        w.setparams(params)
        w.writeframes(struct.pack(f"<{last - first}h", *samples[first:last]))


def read_last_bubble(name):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import listener
    ok, msgs = listener.read_messages(name, limit=3)
    return msgs[-1] if ok and msgs else None


def send_voice(name, audio, guard=lambda: None):
    wav, dur = prepare_wav(audio)
    orig_source = run(["pactl", "get-default-source"])
    module_id = None
    recording = False
    try:
        module_id = run(["pactl", "load-module", "module-null-sink",
                         f"sink_name={SINK}",
                         "sink_properties=device.description=WuyuVoice"])
        run(["pactl", "set-default-source", f"{SINK}.monitor"])
        run(["wuyu-wxcal", "open", name], timeout=30)
        time.sleep(0.4)
        btn = wait_button({"发语音"})
        if not btn:
            return False, "找不到「发语音」按钮"
        guard()
        click(btn[1], btn[2])
        recording = True
        # 录音随点击立即开始：短等界面响应后马上播放，头部静音最小；
        # 「发送语音」按钮在播放期间并行定位（AT-SPI 全树扫描慢，不能串行等）
        time.sleep(0.35)
        play = subprocess.Popen(["paplay", f"--device={SINK}", wav],
                                env=dict(os.environ))
        send_btn = wait_button({"发送语音"}, timeout=max(5.0, dur))
        play.wait(timeout=dur + 30)
        if not send_btn:
            return False, "录音界面未出现「发送语音」按钮"
        # 播完立即发送，尾部静音 ≤0.3 秒
        guard()
        click(send_btn[1], send_btn[2])
        recording = False
        time.sleep(1.2)
        last = read_last_bubble(name)
        m = re.search(r"语音\s*(\d+)", last or "")
        if m:
            return True, f"sent voice {m.group(1)}s (audio {dur:.1f}s)"
        return False, f"未确认语音条发出，最后气泡：{last}"
    finally:
        if recording:
            cancel = find_button({"取消"})
            if cancel:
                click(cancel[1], cancel[2])
        if orig_source:
            subprocess.run(["pactl", "set-default-source", orig_source],
                           capture_output=True, env=dict(os.environ))
        if module_id:
            subprocess.run(["pactl", "unload-module", module_id],
                           capture_output=True, env=dict(os.environ))


if __name__ == "__main__":
    if len(sys.argv)<3:
        sys.exit(2)
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"service"))
    from delivery import cli
    sys.exit(cli(sys.argv[1],sys.argv[2],sys.argv[3:],"voice"))
