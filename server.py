"""手机看电脑屏幕，并支持移动光标、左键 / 右键、滚轮、文字输入与退格；Windows 电脑端，零前端构建。"""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import math
import re
import secrets
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import mss
from PIL import Image

KEY_FILENAME = "访问密钥.txt"
KEY_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
COOKIE_NAME = "screen_tap_key"
MAX_BODY = 8192
MAX_TEXT_LEN = 1000
INPUT_PATHS = ("/move", "/left", "/right", "/wheel", "/type", "/key")

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
KEY_CODES = {"backspace": VK_BACK, "enter": VK_RETURN, "tab": VK_TAB}


def _resource_dir() -> Path:
    """源码运行时在项目目录；PyInstaller 单文件运行时在解包临时目录。"""
    bundled = getattr(sys, "_MEIPASS", None)
    return Path(bundled) if bundled else Path(__file__).resolve().parent


def _app_dir() -> Path:
    """密钥文件所在目录：打包后是 exe 所在目录，源码运行时是项目目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _resource_dir()
INDEX_HTML = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")


# ---------- 访问密钥文件 ----------


def key_file_path() -> Path:
    return _app_dir() / KEY_FILENAME


def is_valid_key(value: str) -> bool:
    return bool(KEY_PATTERN.fullmatch(value))


def ensure_access_key(path: Path, input_fn=input, output_fn=print) -> str:
    """读取同目录密钥文件；没有或内容无效时提示填写并保存，删除文件即可重新设置。"""
    if path.is_file():
        try:
            saved = path.read_text(encoding="utf-8-sig").strip()
        except OSError as exc:
            raise SystemExit(f"无法读取密钥文件 {path}：{exc}")
        if is_valid_key(saved):
            output_fn(f"已读取访问密钥文件：{path}")
            return saved
        output_fn(f"密钥文件内容为空或格式无效：{path}")

    output_fn("未找到可用密钥，请先设置访问密钥（仅字母、数字、_ - .，长度 1~64）。")
    output_fn(f"密钥会保存到：{path}")
    output_fn("以后启动会自动读取；手动删除该文件后再次运行即可重新设置。")
    while True:
        try:
            value = input_fn("请输入访问密钥: ").strip()
        except (EOFError, KeyboardInterrupt):
            output_fn("")
            raise SystemExit("未设置访问密钥，已退出。")
        if not is_valid_key(value):
            output_fn("格式不正确：只能包含字母、数字、_ - .，长度 1~64，请重新输入。")
            continue
        try:
            path.write_text(value + "\n", encoding="utf-8")
        except OSError as exc:
            raise SystemExit(f"无法保存密钥文件 {path}：{exc}")
        output_fn(f"密钥已保存：{path}")
        return value


# ---------- Windows 鼠标 / 键盘注入（光标、点击、滚轮、文字输入、退格/回车/Tab） ----------


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUTUNION)]


def enable_dpi_awareness() -> None:
    """让屏幕采集和鼠标坐标都使用物理像素，避免 125%/150% 缩放下点偏。"""
    if sys.platform != "win32":
        return
    try:
        result = ctypes.windll.shcore.SetProcessDpiAwareness(2)
        if result == 0:
            return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("电脑端目前仅支持 Windows")


def move_cursor(x: int, y: int) -> None:
    """把鼠标光标移动到物理屏幕坐标 (x, y)，不点击。"""
    _require_windows()
    if not ctypes.windll.user32.SetCursorPos(int(x), int(y)):
        raise OSError("鼠标定位失败（电脑可能已锁屏）")


def _press_mouse(down_flag: int, up_flag: int) -> None:
    _require_windows()
    user32 = ctypes.windll.user32
    user32.mouse_event(down_flag, 0, 0, 0, 0)
    time.sleep(0.01)
    user32.mouse_event(up_flag, 0, 0, 0, 0)


def left_click() -> None:
    """在鼠标当前位置发送一次左键按下 + 抬起。"""
    _press_mouse(MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)


def right_click() -> None:
    """在鼠标当前位置发送一次右键按下 + 抬起。"""
    _press_mouse(MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP)


def wheel_scroll(delta: int) -> None:
    """在鼠标当前位置滚动滚轮；+120 向上，-120 向下。"""
    _require_windows()
    ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(delta), 0)


def _keyboard_input(vk: int, scan: int, flags: int) -> INPUT:
    item = INPUT()
    item.type = INPUT_KEYBOARD
    item.ki = _KEYBDINPUT(int(vk), int(scan), int(flags), 0, 0)
    return item


def _vk_tap(vk: int) -> list[INPUT]:
    return [_keyboard_input(vk, 0, 0), _keyboard_input(vk, 0, KEYEVENTF_KEYUP)]


def _send_keyboard(inputs: list[INPUT]) -> None:
    """一次性提交整批键盘事件，避免多个线程之间把文字和按键穿插乱序。"""
    _require_windows()
    if not inputs:
        return
    user32 = ctypes.windll.user32
    user32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = ctypes.c_uint
    array = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise OSError("键盘输入失败（电脑可能已锁屏、权限不足，或目标窗口不接受模拟输入）")


def _build_text_inputs(text: str) -> list[INPUT]:
    """把任意字符串转成 Unicode 按键序列；换行/制表符转成回车/Tab，中文和 emoji 用 UTF-16 码元。"""
    inputs: list[INPUT] = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            inputs.extend(_vk_tap(VK_RETURN))
        elif ch == "\t":
            inputs.extend(_vk_tap(VK_TAB))
        else:
            raw = ch.encode("utf-16-le")
            for i in range(0, len(raw), 2):
                unit = int.from_bytes(raw[i : i + 2], "little")
                inputs.append(_keyboard_input(0, unit, KEYEVENTF_UNICODE))
                inputs.append(_keyboard_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
    return inputs


def type_text(text: str) -> None:
    """向当前焦点窗口输入文字（不经过输入法，支持中文与 emoji）。"""
    _send_keyboard(_build_text_inputs(text))


def press_key(name: str) -> None:
    """按一次控制键：backspace 退格，enter 回车，tab 制表符。"""
    vk = KEY_CODES.get(name)
    if vk is None:
        raise ValueError(f"不支持的按键: {name}")
    _send_keyboard(_vk_tap(vk))


def validate_unit(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数字")
    number = float(value)
    if not math.isfinite(number) or not (0.0 <= number <= 1.0):
        raise ValueError(f"{name} 必须在 0 到 1 之间")
    return number


def validate_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("text 必须是字符串")
    if not value:
        raise ValueError("text 不能为空")
    if len(value) > MAX_TEXT_LEN:
        raise ValueError(f"text 长度不能超过 {MAX_TEXT_LEN} 个字符")
    if any((ord(ch) < 0x20 and ch not in "\t\n\r") or ord(ch) == 0x7F for ch in value):
        raise ValueError("text 不能包含控制字符")
    return value


# ---------- 屏幕采集 ----------


class ScreenHub:
    """单线程采集主屏，多个手机连接共享最新一帧 JPEG。"""

    def __init__(self, max_width: int = 1280, quality: int = 65, fps: float = 10.0):
        self.quality = quality
        self.fps = fps

        with mss.MSS() as sct:
            if len(sct.monitors) < 2:
                raise RuntimeError("没有检测到可采集的显示器")
            self.monitor = dict(sct.monitors[1])  # monitors[1] 是主显示器

        width = self.monitor["width"]
        height = self.monitor["height"]
        scale = min(1.0, max_width / width)
        self.out_width = max(2, round(width * scale))
        self.out_height = max(2, round(height * scale))

        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self._seq = 0
        self._clients = 0
        self._running = True
        self._thread = threading.Thread(
            target=self._capture_loop, name="screen-capture", daemon=True
        )
        self._thread.start()

    def to_native(self, nx: float, ny: float) -> tuple[int, int]:
        """把 0~1 归一化坐标换算成主显示器的物理像素坐标。"""
        x = self.monitor["left"] + round(nx * (self.monitor["width"] - 1))
        y = self.monitor["top"] + round(ny * (self.monitor["height"] - 1))
        return int(x), int(y)

    def watch(self) -> None:
        with self._cond:
            if self._clients == 0:
                self._frame = None
            self._clients += 1
            self._cond.notify_all()

    def unwatch(self) -> None:
        with self._cond:
            self._clients = max(0, self._clients - 1)
            if self._clients == 0:
                self._frame = None

    def wait_frame(self, last_seq: int, timeout: float) -> tuple[bytes | None, int]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._running and self._clients > 0:
                if self._frame is not None and self._seq != last_seq:
                    return self._frame, self._seq
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
        return None, last_seq

    def close(self) -> None:
        with self._cond:
            self._running = False
            self._cond.notify_all()

    def _capture_loop(self) -> None:
        interval = 1.0 / self.fps
        last_error = ""
        try:
            with mss.MSS() as sct:
                while True:
                    with self._cond:
                        while self._running and self._clients == 0:
                            self._cond.wait(timeout=1.0)
                        if not self._running:
                            return

                    started = time.monotonic()
                    try:
                        shot = sct.grab(self.monitor)
                        image = Image.frombytes("RGB", shot.size, shot.rgb)
                        if shot.size != (self.out_width, self.out_height):
                            image = image.resize(
                                (self.out_width, self.out_height),
                                Image.Resampling.BILINEAR,
                            )
                        buffer = io.BytesIO()
                        image.save(buffer, format="JPEG", quality=self.quality, subsampling=2)
                        frame = buffer.getvalue()
                        with self._cond:
                            self._frame = frame
                            self._seq += 1
                            self._cond.notify_all()
                        last_error = ""
                    except Exception as exc:  # 锁屏切换等瞬时失败不应结束采集线程
                        message = f"{type(exc).__name__}: {exc}"
                        if message != last_error:
                            print(f"[屏幕采集失败] {message}", file=sys.stderr)
                            last_error = message
                        time.sleep(0.5)

                    elapsed = time.monotonic() - started
                    if elapsed < interval:
                        time.sleep(interval - elapsed)
        except Exception as exc:
            print(f"[屏幕采集线程退出] {type(exc).__name__}: {exc}", file=sys.stderr)
            with self._cond:
                self._running = False
                self._cond.notify_all()


class App:
    def __init__(
        self,
        hub: ScreenHub,
        token: str,
        move_fn=move_cursor,
        left_click_fn=left_click,
        right_click_fn=right_click,
        wheel_fn=wheel_scroll,
        type_fn=type_text,
        key_fn=press_key,
    ):
        self.hub = hub
        self.token = token
        self.move_fn = move_fn
        self.left_click_fn = left_click_fn
        self.right_click_fn = right_click_fn
        self.wheel_fn = wheel_fn
        self.type_fn = type_fn
        self.key_fn = key_fn


# ---------- HTTP 服务 ----------


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], app: App):
        self.app = app
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "ScreenTap/1.1"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: object) -> None:
        # 默认逐请求日志太吵；只保留下面自定义的单行访问日志。
        pass

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # 不打印查询串和请求体，避免访问密钥出现在日志里；路径本身保留，方便排查。
        path = urlsplit(getattr(self, "path", "")).path or "/"
        stamp = time.strftime("%H:%M:%S")
        print(
            f"[{stamp}] {self.client_address[0]} {getattr(self, 'command', '-')} {path} -> {code}",
            flush=True,
        )

    # ---------- 访问校验 ----------

    def _has_valid_cookie(self) -> bool:
        if not self.app.token:
            return True
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return False
        morsel = cookie.get(COOKIE_NAME)
        return bool(morsel and secrets.compare_digest(morsel.value, self.app.token))

    def _require_auth(self) -> bool:
        if self._has_valid_cookie():
            return True
        self._send_text(HTTPStatus.FORBIDDEN, "访问密钥无效或缺失，请打开电脑端打印的完整地址。")
        return False

    # ---------- 响应工具 ----------

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in extra_headers or []:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_text(self, status: int, message: str) -> None:
        page = (
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>无法访问</title>"
            "<body style='margin:0;display:grid;place-items:center;min-height:100vh;"
            "background:#0b0f17;color:#e5edf8;font:15px/1.7 system-ui,sans-serif;padding:24px;"
            "text-align:center'><div>"
            f"{message}"
            "</div></body></html>"
        )
        self._send_bytes(status, page.encode("utf-8"), "text/html; charset=utf-8")

    def _send_json(
        self,
        status: int,
        payload: dict,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    # ---------- GET ----------

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path

        if path in ("/", "/index.html"):
            self._handle_index(parts.query)
        elif path == "/stream":
            self._handle_stream()
        elif path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path in INPUT_PATHS:
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "error": "请使用 POST"},
                [("Allow", "POST")],
            )
        else:
            # 单页服务：手机浏览器偶尔会补出额外路径，非接口 GET 一律回到监控页，不再报 404。
            self._handle_index(parts.query)

    def _handle_index(self, query: str) -> None:
        token = self.app.token
        if token and not self._has_valid_cookie():
            supplied = parse_qs(query).get("k", [""])[0]
            if not supplied or not secrets.compare_digest(supplied, token):
                self._send_text(
                    HTTPStatus.FORBIDDEN,
                    "访问密钥无效或缺失，请打开电脑端打印的完整地址。",
                )
                return
            cookie = f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return

        self._send_bytes(
            HTTPStatus.OK,
            INDEX_HTML.encode("utf-8"),
            "text/html; charset=utf-8",
        )

    def _handle_stream(self) -> None:
        if not self._require_auth():
            return

        hub = self.app.hub
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.close_connection = True
        try:
            self.connection.settimeout(15)
        except OSError:
            pass

        last_seq = 0
        hub.watch()
        try:
            while True:
                frame, seq = hub.wait_frame(last_seq, timeout=15.0)
                if frame is None:
                    break
                last_seq = seq
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                )
                self.wfile.write(header)
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
        except OSError:
            pass
        finally:
            hub.unwatch()

    # ---------- POST ----------

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path not in INPUT_PATHS:
            self.close_connection = True  # 请求体未读取，不复用这条连接
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
            return
        self._handle_input(path)

    def _handle_input(self, path: str) -> None:
        if not self._has_valid_cookie():
            self.close_connection = True
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "访问密钥已失效，请重新打开电脑端打印的链接"},
            )
            return

        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "请求体大小不合法"})
            return

        raw = self.rfile.read(length) if length else b""
        payload: dict = {}

        if path in ("/move", "/wheel", "/type", "/key"):
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"ok": False, "error": "需要 JSON"})
                return
            try:
                loaded = json.loads(raw.decode("utf-8")) if raw else None
                if not isinstance(loaded, dict):
                    raise ValueError("请求体必须是 JSON 对象")
                payload = loaded
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return

        try:
            if path == "/move":
                nx = validate_unit(payload.get("x"), "x")
                ny = validate_unit(payload.get("y"), "y")
                point = self.app.hub.to_native(nx, ny)
            elif path == "/wheel":
                direction = payload.get("direction")
                if direction not in ("up", "down"):
                    raise ValueError("direction 只能是 up 或 down")
            elif path == "/type":
                text = validate_text(payload.get("text"))
            elif path == "/key":
                key_name = payload.get("key")
                if key_name not in KEY_CODES:
                    raise ValueError("key 只能是 backspace、enter 或 tab")
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        try:
            if path == "/move":
                self.app.move_fn(point[0], point[1])
            elif path == "/left":
                self.app.left_click_fn()
            elif path == "/right":
                self.app.right_click_fn()
            elif path == "/wheel":
                self.app.wheel_fn(WHEEL_DELTA if direction == "up" else -WHEEL_DELTA)
            elif path == "/type":
                self.app.type_fn(text)
            else:
                self.app.key_fn(key_name)
        except Exception as exc:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": f"操作失败: {exc}"},
            )
            return

        self._send_json(HTTPStatus.OK, {"ok": True})


# ---------- 启动辅助 ----------


def local_ipv4_addresses() -> list[str]:
    """列出本机可能的局域网 IPv4 地址，供手机访问。"""
    addresses: list[str] = []

    def add(ip: str) -> None:
        if ip and not ip.startswith(("127.", "169.254.")) and ip not in addresses:
            addresses.append(ip)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))  # UDP connect 不发包，只查默认路由网卡
            add(sock.getsockname()[0])
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except OSError:
        pass

    return addresses


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="手机查看电脑屏幕，并控制光标、左键、右键、滚轮、文字输入和退格")
    parser.add_argument("--port", type=int, default=18765, help="监听端口（默认 18765）")
    parser.add_argument("--fps", type=float, default=10.0, help="画面帧率，1~30（默认 10）")
    parser.add_argument(
        "--width", type=int, default=1280, help="传输画面最大宽度（默认 1280，越小越省流量）"
    )
    parser.add_argument("--quality", type=int, default=65, help="JPEG 质量，10~90（默认 65）")
    parser.add_argument(
        "--no-auth",
        action="store_true",
        help="关闭访问密钥（同一局域网内任何人都能查看和操作，不建议在公共 Wi-Fi 使用）",
    )
    args = parser.parse_args()
    if not (1 <= args.port <= 65535):
        parser.error("--port 必须在 1~65535 之间")
    if not (1.0 <= args.fps <= 30.0):
        parser.error("--fps 必须在 1~30 之间")
    if not (320 <= args.width <= 7680):
        parser.error("--width 必须在 320~7680 之间")
    if not (10 <= args.quality <= 90):
        parser.error("--quality 必须在 10~90 之间")
    return args


def main() -> None:
    args = parse_args()
    token = "" if args.no_auth else ensure_access_key(key_file_path())
    enable_dpi_awareness()

    try:
        hub = ScreenHub(max_width=args.width, quality=args.quality, fps=args.fps)
    except Exception as exc:
        raise SystemExit(f"无法初始化屏幕采集：{type(exc).__name__}: {exc}")

    app = App(hub=hub, token=token)
    try:
        server = MonitorServer(("0.0.0.0", args.port), app)
    except OSError as exc:
        hub.close()
        raise SystemExit(f"无法监听端口 {args.port}：{exc}（可加 --port 18766 换端口）")

    ips = local_ipv4_addresses()
    suffix = f"?k={quote(token, safe='')}" if token else ""
    print("=" * 62)
    print(" 手机监控电脑（移动光标 + 左键 / 右键 / 滚轮 + 文字输入 / 退格）")
    print(f" 主屏 {hub.monitor['width']}×{hub.monitor['height']} → 传输 {hub.out_width}×{hub.out_height} @ {args.fps:g} FPS")
    print(" 手机和电脑连接同一个 Wi-Fi / 局域网后，在手机浏览器打开：")
    if ips:
        for ip in ips:
            print(f"   http://{ip}:{args.port}/{suffix}")
    else:
        print(f"   http://<电脑局域网IP>:{args.port}/{suffix}")
        print("   （未自动找到局域网 IP，可在电脑上运行 ipconfig 查看 IPv4 地址）")
    if token:
        print(f" 已读取/保存密钥文件：{key_file_path()}")
        print(" 以后启动会自动读取；手动删除该文件后重启即可重新设置密钥。")
    else:
        print(" 已关闭访问密钥：同一局域网内任何人都能查看和操作。")
    print(" 首次启动若弹出 Windows 防火墙提示，请勾选“专用网络”并允许。")
    print(" 按 Ctrl+C 停止。")
    print("=" * 62, flush=True)

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        hub.close()
        server.server_close()


if __name__ == "__main__":
    main()
