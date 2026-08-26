import argparse
import os
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from rippletest.defaults import (
    SERVE_DEFAULT_DIR,
    SERVE_DEFAULT_HOST,
    SERVE_DEFAULT_PORT,
)
from rippletest.io import write_bytes_file
from rippletest.remote.constants import HTTP_PREFIX, MAX_MAP_BYTES

MAX_UPLOAD_BYTES = MAX_MAP_BYTES
_REQUEST_TIMEOUT_SEC = 30
_MAX_CONCURRENT_REQUESTS = 32


def _request_path(request_path: str) -> str | None:
    if not isinstance(request_path, str):
        return None
    try:
        path = urlsplit(request_path).path
        return unquote(path)
    except (TypeError, ValueError):
        return None


# 只接受 /maps/<单文件名>:URL 解码后禁止空名、'.'/'..'、斜杠、反斜杠
# 和 NUL,防止 HTTP 路径穿越读/写到 root 之外。
def _resolve(root: str, request_path: str) -> str | None:
    path = _request_path(request_path)
    if path is None or not path.startswith(HTTP_PREFIX):
        return None
    relative = path[len(HTTP_PREFIX):]
    if (not relative or relative in (".", "..")
            or "/" in relative or "\\" in relative or "\x00" in relative):
        return None
    return os.path.join(root, relative)


# ThreadingHTTPServer 每请求一线程;用信号量限制同时处理的请求数,
# 拿不到槽位直接关闭连接,防止慢客户端耗尽线程与内存。
class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._request_slots = threading.BoundedSemaphore(
            _MAX_CONCURRENT_REQUESTS)

    def process_request(self, request, client_address):
        if not self._request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


class _MapHandler(BaseHTTPRequestHandler):
    timeout = _REQUEST_TIMEOUT_SEC
    root_dir = ""

    def _respond(self, status: int, payload: bytes = b"") -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _upload_target(self) -> str | None:
        target = _resolve(self.root_dir, self.path)
        if target is None:
            self._respond(400, b"bad path\n")
            return None
        # PUT 必须带合法 Content-Length 且不超过 MAX_UPLOAD_BYTES,完整读取
        # 后再用 write_bytes_file 同目录临时文件+fsync+原子替换写入。
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._respond(411, b"content length required\n")
            return None
        try:
            length = int(raw_length)
        except ValueError:
            self._respond(400, b"invalid content length\n")
            return None
        if length < 0:
            self._respond(400, b"invalid content length\n")
            return None
        if length > MAX_UPLOAD_BYTES:
            self._respond(413, b"payload too large\n")
            return None
        body = self.rfile.read(length)
        if len(body) != length:
            self._respond(400, b"truncated upload\n")
            return None
        os.makedirs(self.root_dir, exist_ok=True)
        write_bytes_file(target, body, prefix=".ripple-put-", fsync=True)
        self._respond(201, b"stored\n")
        return target

    def do_GET(self) -> None:
        if _request_path(self.path) in ("/", "/health"):
            self._respond(200, b"ripple-server ok\n")
            return
        target = _resolve(self.root_dir, self.path)
        if target and os.path.isfile(target):
            # 先多读 1 字节以检测超限,避免读入超大文件耗尽内存。
            try:
                with open(target, "rb") as handle:
                    payload = handle.read(MAX_MAP_BYTES + 1)
            except OSError:
                self._respond(404, b"not found\n")
                return
            if len(payload) > MAX_MAP_BYTES:
                self._respond(413, b"map too large\n")
                return
            self._respond(200, payload)
            return
        self._respond(404, b"not found\n")

    def do_PUT(self) -> None:
        self._upload_target()

    def log_message(self, *args) -> None:
        return None


# 为每个 server 动态生成子类注入 root_dir,避免共享类属性在多个 server
# 实例间串用。
def make_handler(root: str) -> type[BaseHTTPRequestHandler]:
    return type(
        "BoundMapHandler",
        (_MapHandler,),
        {"root_dir": root},
    )


def serve(root: str, host: str, port: int) -> None:
    os.makedirs(root, exist_ok=True)
    listener = _BoundedThreadingHTTPServer((host, port), make_handler(root))
    print(f"[ripple-server] serving {os.path.abspath(root)} "
          f"on http://{host}:{port}")
    try:
        listener.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        listener.server_close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ripple-server",
        description="Shared store for ripple impact maps",
    )
    parser.add_argument(
        "--dir", default=SERVE_DEFAULT_DIR,
        help="directory to store maps in")
    parser.add_argument("--host", default=SERVE_DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=SERVE_DEFAULT_PORT)
    options = parser.parse_args(argv)
    serve(options.dir, options.host, options.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
