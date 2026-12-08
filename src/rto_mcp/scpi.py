import socket
import threading
import time


class ScpiError(Exception):
    pass


class ScpiConnection:
    def __init__(self, host: str, port: int = 5025, timeout: float = 10.0, init_cmds: tuple[str, ...] = ()):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.init_cmds = init_cmds
        self._sock: socket.socket | None = None
        self._buf = b""
        self.lock = threading.RLock()

    def connect(self) -> None:
        self.close()
        self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._buf = b""
        for c in self.init_cmds:
            self._sock.sendall((c + "\n").encode("ascii"))

    def go_local(self) -> None:
        """Return the instrument to local (front panel) control and drop the connection."""
        with self.lock:
            if self._sock is not None:
                try:
                    self._sock.sendall(b"&GTL\n")
                except OSError:
                    pass
            self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._buf = b""

    def _ensure(self) -> socket.socket:
        if self._sock is None:
            self.connect()
        return self._sock

    def _send(self, cmd: str) -> None:
        sock = self._ensure()
        try:
            sock.sendall((cmd + "\n").encode("ascii"))
        except OSError:
            self.connect()
            self._sock.sendall((cmd + "\n").encode("ascii"))

    def _recv_more(self, timeout: float) -> None:
        self._sock.settimeout(timeout)
        data = self._sock.recv(1 << 20)
        if not data:
            raise ConnectionError("Connection closed by instrument")
        self._buf += data

    def _read_line(self, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buf:
            self._recv_more(max(0.05, deadline - time.monotonic()))
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    def _read_exact(self, n: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self._buf) < n:
            self._recv_more(max(0.05, deadline - time.monotonic()))
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def _read_large(self, n: int, idle_timeout: float) -> bytearray:
        """Read n bytes into a preallocated buffer; timeout applies to inactivity, not total time."""
        out = bytearray(n)
        view = memoryview(out)
        k = min(len(self._buf), n)
        view[:k] = self._buf[:k]
        self._buf = self._buf[k:]
        self._sock.settimeout(idle_timeout)
        while k < n:
            got = self._sock.recv_into(view[k:], min(n - k, 4 << 20))
            if not got:
                raise ConnectionError("Connection closed by instrument")
            k += got
        return out

    def _recover_after_timeout(self, cmd: str) -> None:
        self.connect()
        errs = self._errors_raw()
        detail = "; ".join(errs) if errs else "no error reported (command may be slow or waiting)"
        raise ScpiError(f"Timeout on '{cmd}': {detail}")

    def _errors_raw(self) -> list[str]:
        self._send("SYST:ERR:ALL?")
        raw = self._read_line(self.timeout).decode(errors="replace").strip()
        if raw.startswith("0,"):
            return []
        return [raw]

    def write(self, cmd: str, check: bool = True) -> None:
        with self.lock:
            self._send(cmd)
            if check:
                errs = self._errors_raw()
                if errs:
                    raise ScpiError(f"'{cmd}' -> {'; '.join(errs)}")

    def query(self, cmd: str, timeout: float | None = None) -> str:
        with self.lock:
            self._send(cmd)
            try:
                line = self._read_line(timeout or self.timeout)
            except (TimeoutError, socket.timeout):
                self._recover_after_timeout(cmd)
            return line.decode(errors="replace").strip()

    def query_block(self, cmd: str, timeout: float | None = None) -> bytes:
        to = timeout or max(self.timeout, 60.0)
        with self.lock:
            self._send(cmd)
            try:
                head = self._read_exact(1, to)
                if head != b"#":
                    rest = self._read_line(to)
                    raise ScpiError(f"Expected binary block from '{cmd}', got: {(head + rest)[:200]!r}")
                nd = int(self._read_exact(1, to))
                if nd == 0:
                    data = self._read_line(to)
                    return data
                n = int(self._read_exact(nd, to))
                data = self._read_large(n, to) if n > (1 << 20) else self._read_exact(n, to)
                if self._buf.startswith(b"\n"):
                    self._buf = self._buf[1:]
                else:
                    try:
                        self._read_line(0.2)
                    except (TimeoutError, socket.timeout):
                        pass
                return data
            except (TimeoutError, socket.timeout):
                self._recover_after_timeout(cmd)

    def errors(self) -> list[str]:
        with self.lock:
            return self._errors_raw()
