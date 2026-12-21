"""Client for the in-Resolve ColorMatch Bridge (see ``bridge_host``).

``connect()`` returns a proxy for the ``resolve`` object whose method calls are forwarded
to the bridge script running inside Resolve, so ``workflow`` works unchanged on Resolve
free, which has no external-scripting preference.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import threading
from pathlib import Path
from typing import Any

from . import bridge_host

SCRIPT_NAME = "ColorMatch Bridge.py"
_TIMEOUT_S = 180.0  # stills export / DRX apply can be slow on big projects


class BridgeError(Exception):
    """The bridge answered with an error, or the connection broke."""


class _Channel:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._reader = sock.makefile("r", encoding="utf-8", newline="\n")
        self._lock = threading.Lock()
        self._released: list[int] = []
        self.closed = False

    def request(self, payload: dict) -> Any:
        with self._lock:
            if self.closed:
                raise BridgeError("ColorMatch Bridge connection is closed.")
            if self._released:
                payload["rel"], self._released = self._released, []
            try:
                self._sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                line = self._reader.readline()
            except OSError as exc:
                self.close()
                raise BridgeError(f"Lost the ColorMatch Bridge: {exc}") from exc
            if not line:
                self.close()
                raise BridgeError("ColorMatch Bridge closed the connection.")
        reply = json.loads(line)
        if not reply.get("ok"):
            raise BridgeError(reply.get("e", "bridge error"))
        return reply.get("r")

    def release(self, handle: int) -> None:
        self._released.append(handle)  # sent with the next request

    def close(self) -> None:
        self.closed = True
        for closer in (self._reader.close, self._sock.close):
            try:
                closer()
            except OSError:
                pass


class Remote:
    """Proxy for one API object living inside Resolve."""

    __slots__ = ("_ch", "_h", "__weakref__")

    def __init__(self, channel: _Channel, handle: int) -> None:
        self._ch, self._h = channel, handle

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args):
            encoded = bridge_host.encode(list(args), _handle_of)
            result = self._ch.request({"op": "call", "h": self._h, "m": name, "a": encoded})
            return bridge_host.decode(result, lambda n: Remote(self._ch, n))

        call.__name__ = name
        return call

    def __repr__(self) -> str:
        return f"<Resolve object #{self._h} via ColorMatch Bridge>"

    def __del__(self) -> None:
        try:
            if self._h != 0 and not self._ch.closed:
                self._ch.release(self._h)
        except Exception:
            pass


def _handle_of(obj: Any) -> int:
    if isinstance(obj, Remote):
        return obj._h
    raise TypeError(f"can't send {type(obj).__name__} to Resolve over the bridge")


def connect(state_file: str | None = None, timeout: float = _TIMEOUT_S) -> Remote | None:
    """Proxy for ``resolve`` via a running bridge, or None if none is reachable."""
    try:
        with open(state_file or bridge_host.state_path(), encoding="utf-8") as f:
            info = json.load(f)
        sock = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=3.0)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    sock.settimeout(timeout)
    channel = _Channel(sock)
    try:
        sock.sendall((json.dumps({"token": info["token"]}) + "\n").encode("utf-8"))
        line = channel._reader.readline()
        if not line or not json.loads(line).get("ok"):
            channel.close()
            return None
    except (OSError, ValueError):
        channel.close()
        return None
    root = Remote(channel, 0)
    try:  # a bridge left behind by a crashed Resolve answers, but its handle is dead
        if not root.GetVersionString():
            raise BridgeError("dead")
    except BridgeError:
        channel.close()
        return None
    return root


def scripts_dir() -> Path:
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    return Path(appdata, "Blackmagic Design", "DaVinci Resolve", "Support", "Fusion",
                "Scripts", "Utility")


def install_script(target_dir: Path | None = None) -> Path:
    """Copy the bridge into Resolve's per-user Scripts/Utility menu folder."""
    target_dir = target_dir or scripts_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / SCRIPT_NAME
    shutil.copyfile(bridge_host.__file__, target)
    return target
