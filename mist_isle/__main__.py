"""Linux entry point."""

import argparse
import asyncio
import json
import logging
import os
import signal

from . import __version__, settings


async def serve():
    from .core import Bridge
    from .server import ControlServer

    data = settings.load()
    if data["wechat"] or data["qq"]:
        from .control import unit_active

        if any(unit_active(u) for u in ("fishbridge.service", "qiqi.service")):
            logging.error("旧版消息服务正在运行，已取消启动")
            return
    bridge = Bridge(settings.engine(data))
    server = ControlServer(bridge, port=settings.PORT, token=data["control"])
    bridge.start()
    loop = asyncio.get_running_loop()
    server.start(loop)
    done = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, done.set)
    try:
        await done.wait()
    finally:
        server.stop()
        await bridge.stop()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="mist-isle")
    parser.add_argument("--version", action="version", version="Mist Isle " + __version__)
    parser.add_argument(
        "action",
        nargs="?",
        default="gui",
        choices=["gui", "qq-login", "serve", "status", "probe", "check-update", "init"],
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.action in ("serve", "probe"):
        os.environ["GDK_BACKEND"] = "x11"
    if args.action == "serve":
        asyncio.run(serve())
    elif args.action in ("gui", "qq-login"):
        from .window import run

        run(args.action == "qq-login")
    elif args.action == "probe":
        from .adapters.desktop import conversations

        conversations()
        print("WeChat desktop accessible")
    elif args.action == "status":
        from .control import health

        print(json.dumps(health(settings.load()) or {"ok": False}))
    elif args.action == "init":
        settings.load()
        print(settings.HOME)
    else:
        from .update import check

        print(json.dumps(check()))


if __name__ == "__main__":
    main()
