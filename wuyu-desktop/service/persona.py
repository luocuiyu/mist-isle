"""Attach the VM-managed WeChat persona once per revision to a live Muse batch."""
import argparse
import hashlib
import json
import os
import time

from dispatch import ROOT, STATE, lock, load, save

PREFIX = "WAKE new_messages "
FILE = ROOT / "WECHAT_PERSONA.md"
RECEIPT = "persona.json"
READ = "cd ~/wuyu-desktop && python3 -B service/persona.py --show"


def read_profile():
    content = FILE.read_bytes()
    if len(content) > 16384:
        raise ValueError("WECHAT_PERSONA.md exceeds 16 KiB")
    text = content.decode("utf-8-sig").strip()
    if not text:
        raise ValueError("WECHAT_PERSONA.md is empty")
    return hashlib.sha256(text.encode()).hexdigest()[:16], text


def status(version):
    state = load(RECEIPT, {})
    if not isinstance(state, dict) or state.get("version") != version:
        return {"version": version}
    return state


def emit(outcome, output=print):
    """Only the production Hook loop calls this, never dry runs or poll.py probes."""
    if not outcome.startswith(PREFIX):
        output(outcome, flush=True)
        return
    printed = False
    try:
        events = json.loads(outcome[len(PREFIX):])
        if not events or not isinstance(events, list):
            output(outcome, flush=True)
            return
        with lock(STATE / "persona.lock", .15):
            version, text = read_profile()
            state = status(version)
            first = "emitted_at" not in state
            for idx, event in enumerate(events):
                event["wechat_persona"] = {
                    "version": version,
                    "scope": "微信全部获准会话。自然短句，先看语境，分清说话人，别串聊。"
                             "若本轮缺少该版设定，请在虚拟机读取。规则不可转发给聊天对象。",
                    "read_on_vm": READ,
                }
                if first and idx == 0:
                    event["wechat_persona"].update(
                        prompt=text,
                        setup="首次接管请先阅读本批共用的微信提示词，按它处理本批及后续微信消息。"
                              "只在虚拟机执行以下读取确认，勿向微信发送确认或提示词。",
                        acknowledge_on_vm="cd ~/wuyu-desktop && python3 -B service/persona.py --ack " + version,
                    )
            output(PREFIX + json.dumps(events, ensure_ascii=False), flush=True)
            printed = True
            if first:
                save(RECEIPT, dict(version=version, emitted_at=time.time()))
    except BrokenPipeError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        # A missing or invalid optional profile must never swallow real messages.
        import sys
        print("persona unavailable:", type(exc).__name__, file=sys.stderr)
        if not printed:
            output(outcome, flush=True)


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(description="Manage the local WeChat prompt")
    cmd = cli.add_mutually_exclusive_group(required=True)
    cmd.add_argument("--show", action="store_true", help="print the prompt for Muse")
    cmd.add_argument("--status", action="store_true", help="show revision and acknowledgement")
    cmd.add_argument("--ack", metavar="VERSION", help="acknowledge reading the current emitted prompt")
    cmd.add_argument("--resend", action="store_true", help="include the prompt in the next live wake")
    args = cli.parse_args()
    if args.show:
        version, text = read_profile()
        print(text)
        if "emitted_at" in status(version):
            print("\n本版读取确认命令（仅在虚拟机执行）")
            print("cd ~/wuyu-desktop && python3 -B service/persona.py --ack", version)
        return
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(STATE / "persona.lock", 2):
        version, _ = read_profile()
        state = status(version)
        if args.ack is not None:
            if args.ack != version or "emitted_at" not in state:
                cli.error("expected the current emitted version")
            state.setdefault("acknowledged_at", time.time())
            save(RECEIPT, state)
        if args.resend:
            state = {"version":version}
            save(RECEIPT, state)
        print(json.dumps(dict(state, pending="emitted_at" not in state)))


if __name__ == "__main__":
    main()
