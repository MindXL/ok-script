"""Client for the optional macOS agent. The agent runs in an existing Aqua session."""
from dataclasses import asdict
import os
import socket

from ok.child_session import protocol
from ok.child_session.client import AgentClient, CALL_TIMEOUT
from ok.child_session.protocol import AgentError
from ok.device.window_target.selection import WindowMatchHints


def _peer_uid(sock):
    # Darwin exposes getpeereid in libc but not in Python's socket module.
    import ctypes

    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if ctypes.CDLL(None).getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise AgentError("cannot verify child agent owner")
    return uid.value


class MacOSAgentClient(AgentClient):
    # A disconnected command may already have posted an event. Never replay it.
    attempts = 1
    strict_input = True
    windows_session = False

    def __init__(self, config, target):
        path = config.get("socket_path")
        uid = config.get("agent_uid")
        if not path or not os.path.isabs(path) or type(uid) is not int or uid <= 0:
            raise ValueError("child_session needs an absolute socket_path and positive agent_uid")
        hints = WindowMatchHints.from_mapping(target)
        if not (hints.bundle_identifiers or hints.application_names) or hints.allowed_layers != (0,):
            raise ValueError("Child Session requires a configured application and layer zero")
        super().__init__(os.path.dirname(path))
        self.path = path
        self.uid = uid
        self.target = asdict(hints)
        self.capabilities = frozenset()

    def _connect(self, timeout=CALL_TIMEOUT):
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock = sock
        try:
            sock.settimeout(timeout)
            sock.connect(self.path)
            if _peer_uid(sock) != self.uid or self.uid == os.getuid():
                raise AgentError("unexpected child agent owner")
            self._reader = sock.makefile("rb")
            protocol.send_message(sock, dict(self.target, cmd="hello", version=protocol.PROTOCOL_VERSION))
            reply, _ = protocol.read_message(self._reader, allow_payload=False)
            capabilities = reply.get("capabilities", [])
            if (reply.get("ok") is not True or reply.get("platform") != "darwin" or "error" in reply
                    or not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities)):
                raise AgentError(reply.get("error") or "invalid child agent handshake")
            self._hello = reply
            self.capabilities = frozenset(capabilities)
            self.connection_id = object()
        except Exception:
            self.close()
            raise

    def close(self):
        with self._lock:
            super().close()
            self.capabilities = frozenset()

    def start_stream(self, first_frame_timeout=3.0, *, on_invalidated=None, cancelled=None):
        # The inherited stream client would open a separate Windows TCP connection.
        raise AgentError("macOS child agent does not support frame streaming")

    def _authorize(self, cmd, params):
        if cmd == "quit_game" and cmd not in self.capabilities:
            raise AgentError("macOS child agent does not support quit_game")
        super()._authorize(cmd, params)

    def quit_game(self):
        """Only request a graceful quit of the bound target, never kill a local fallback."""
        with self._lock:
            if self._sock is None or "quit_game" not in self.capabilities:
                return False
            reply = self.try_call("quit_game") or {}
            return reply.get("ok") is True and reply.get("unknown", False) is False

    def frame(self):
        reply, payload = self.request("frame")
        w, h = reply.get("w"), reply.get("h")
        if (type(w) is not int or type(h) is not int or not 0 < w <= 8192 or not 0 < h <= 8192
                or len(payload) != w * h * 3):
            self.close()
            raise AgentError("invalid child frame dimensions or length")
        import numpy as np
        return np.frombuffer(payload, np.uint8).reshape(h, w, 3).copy()
