"""ColorMatch Bridge — runs INSIDE DaVinci Resolve (Workspace → Scripts → Utility).

DaVinci Resolve (free) has no "External scripting" preference: only scripts started from
inside Resolve can drive it. This script is started from Resolve's Scripts menu and lends
its ``resolve`` handle to the ColorMatch MCP server over a localhost socket.

* Listens on 127.0.0.1 only, on a random free port.
* Every connection must first send a random token. Port and token are in
  %LOCALAPPDATA%\\resolve_color_mcp\\bridge.json (this Windows user's profile).
* Requests are newline-delimited JSON: call method ``m`` on object handle ``h`` with args
  ``a``. Handle 0 is ``resolve``. Results come back as plain JSON, or as handles for API
  objects (timelines, clips, node graphs...).

Standard library only, so it runs under whatever Python Resolve finds. The MCP server
imports ``encode``/``decode`` from this same file, so both sides share one wire format.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import time

VERSION = 1
_PRIMITIVES = (type(None), bool, int, float, str)


def state_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "resolve_color_mcp", "bridge.json")


# ---------------------------------------------------------------- wire format
# JSON objects on the wire are always markers: {"__h": n} is an API-object handle and
# {"__d": [[k, v], ...]} is a dict (kept as pairs so int keys survive the round trip).

def encode(value, register):
    """Encode a Python value; ``register(obj) -> int`` turns API objects into handles."""
    if isinstance(value, _PRIMITIVES):
        return value
    if isinstance(value, (list, tuple)):
        return [encode(v, register) for v in value]
    if isinstance(value, dict):
        return {"__d": [[encode(k, register), encode(v, register)] for k, v in value.items()]}
    return {"__h": register(value)}


def decode(value, lookup):
    """Inverse of ``encode``; ``lookup(n)`` turns a handle back into an object/proxy."""
    if isinstance(value, list):
        return [decode(v, lookup) for v in value]
    if isinstance(value, dict):
        if "__h" in value:
            return lookup(value["__h"])
        return {_hashable(decode(k, lookup)): decode(v, lookup) for k, v in value["__d"]}
    return value


def _hashable(key):
    return tuple(key) if isinstance(key, list) else key


# ---------------------------------------------------------------- host side

class Session:
    """One client's view: a handle table rooted at ``resolve``."""

    def __init__(self, root):
        self._objects = {0: root}
        self._ids = {id(root): 0}
        self._next = 1

    def register(self, obj) -> int:
        key = id(obj)
        if key in self._ids:
            return self._ids[key]
        n = self._next
        self._next += 1
        self._objects[n] = obj
        self._ids[key] = n
        return n

    def lookup(self, n):
        try:
            return self._objects[n]
        except KeyError:
            raise ValueError("stale handle %r" % n) from None

    def release(self, handles) -> None:
        for n in handles:
            if n == 0:
                continue
            obj = self._objects.pop(n, None)
            if obj is not None:
                self._ids.pop(id(obj), None)

    def handle(self, request: dict) -> dict:
        self.release(request.get("rel") or ())
        op = request.get("op")
        if op == "ping":
            return {"ok": True, "r": VERSION}
        if op != "call":
            return {"ok": False, "e": "unknown op %r" % op}
        target = self.lookup(request["h"])
        method = request["m"]
        if not isinstance(method, str) or method.startswith("_"):
            return {"ok": False, "e": "bad method name %r" % method}
        args = decode(request.get("a") or [], self.lookup)
        result = getattr(target, method)(*args)
        return {"ok": True, "r": encode(result, self.register)}


def serve_connection(conn: socket.socket, root, token: str) -> None:
    conn.settimeout(None)
    reader = conn.makefile("r", encoding="utf-8", newline="\n")
    writer = conn.makefile("w", encoding="utf-8", newline="\n")
    try:
        hello = json.loads(reader.readline() or "{}")
        if not secrets.compare_digest(str(hello.get("token", "")), token):
            writer.write(json.dumps({"ok": False, "e": "bad token"}) + "\n")
            writer.flush()
            return
        writer.write(json.dumps({"ok": True, "r": VERSION}) + "\n")
        writer.flush()
        session = Session(root)
        for line in reader:
            try:
                reply = session.handle(json.loads(line))
            except Exception as exc:  # report to the client, keep serving
                reply = {"ok": False, "e": "%s: %s" % (type(exc).__name__, exc)}
            writer.write(json.dumps(reply) + "\n")
            writer.flush()
    except (OSError, ValueError):
        pass
    finally:
        for f in (reader, writer):
            try:
                f.close()
            except OSError:
                pass
        conn.close()


def _already_running(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            info = json.load(f)
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=1.0) as s:
            s.settimeout(3.0)
            reader = s.makefile("r", encoding="utf-8", newline="\n")
            s.sendall((json.dumps({"token": info["token"]}) + "\n").encode())
            if not json.loads(reader.readline() or "{}").get("ok"):
                return False
            # A bridge left over from a crashed Resolve still answers, but its handle is
            # dead: only count it if its Resolve still responds.
            s.sendall((json.dumps({"op": "call", "h": 0, "m": "GetVersionString",
                                   "a": []}) + "\n").encode())
            reply = json.loads(reader.readline() or "{}")
            return bool(reply.get("ok") and reply.get("r"))
    except Exception:
        return False


def serve_forever(root, path: str | None = None, ready=None, stop=None) -> None:
    """Accept clients one at a time until ``stop`` (a threading.Event) is set."""
    path = path or state_path()
    token = secrets.token_hex(16)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(1.0)
    port = listener.getsockname()[1]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"port": port, "token": token, "pid": os.getpid(),
                   "version": VERSION, "started": time.time()}, f)
    os.replace(tmp, path)
    if ready is not None:
        ready.set()
    try:
        while stop is None or not stop.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            serve_connection(conn, root, token)
    finally:
        listener.close()
        try:
            with open(path, encoding="utf-8") as f:
                mine = json.load(f).get("token") == token
            if mine:
                os.remove(path)
        except (OSError, ValueError):
            pass


def _find_resolve():
    app = globals().get("resolve")
    if app is not None:
        return app
    host = globals().get("app")
    if host is not None and hasattr(host, "GetResolve"):
        try:
            found = host.GetResolve()
            if found is not None:
                return found
        except Exception:
            pass
    bmd = globals().get("bmd")
    if bmd is not None:
        try:
            return bmd.scriptapp("Resolve")
        except Exception:
            pass
    try:
        import DaVinciResolveScript as dvr  # type: ignore[import-not-found]
        return dvr.scriptapp("Resolve")
    except Exception:
        return None


def _log(message: str) -> None:
    """Print to Resolve's Console and append to bridge.log next to bridge.json."""
    print("ColorMatch Bridge: " + message)
    try:
        path = os.path.join(os.path.dirname(state_path()), "bridge.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def main() -> None:
    _log("starting (Python %s, %s, globals: %s)" % (
        sys.version.split()[0], sys.executable,
        sorted(k for k in ("resolve", "app", "bmd", "fusion") if k in globals())))
    try:
        root = _find_resolve()
        if root is None:
            _log("could not get the Resolve scripting handle.")
            return
        if _already_running(state_path()):
            _log("already running.")
            return
        _log("running. Claude can now grade in this Resolve session; it stops when "
             "Resolve closes.")
        # Serve in the script's own thread, like other long-running Resolve scripts:
        # Resolve may tear down background threads once the script body returns.
        serve_forever(root)
    except Exception as exc:
        import traceback

        _log("crashed: %s\n%s" % (exc, traceback.format_exc()))
        raise


if __name__ == "__main__":
    main()
