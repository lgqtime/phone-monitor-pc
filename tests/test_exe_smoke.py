"""打包产物冒烟测试：启动 dist/手机监控电脑.exe，验证密钥文件流程、默认端口、页面与 MJPEG。"""

from __future__ import annotations

import http.client
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "dist" / "手机监控电脑.exe"
PORT = 18765
KEY_FILENAME = "访问密钥.txt"


def wait_port_free(timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", PORT)) != 0:
                return True
        time.sleep(0.1)
    return False


class ExeRunner:
    """启动 exe，异步收集 stdout；stdin_value 为 None 时关闭 stdin（若程序要求输入会直接失败退出）。"""

    def __init__(self, exe_path: Path, stdin_value: str | None = None):
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            creationflags = 0
        self.proc = subprocess.Popen(
            [str(exe_path)],
            stdin=subprocess.PIPE if stdin_value is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        self.output = bytearray()
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read_output, daemon=True)
        self.reader.start()
        if stdin_value is not None:
            assert self.proc.stdin is not None
            self.proc.stdin.write((stdin_value + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            self.proc.stdin.close()

    def _read_output(self) -> None:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        while True:
            try:
                chunk = os.read(fd, 256)
            except OSError:
                break
            if not chunk:
                break
            with self.lock:
                self.output.extend(chunk)

    def text(self) -> bytes:
        with self.lock:
            return bytes(self.output)

    def wait_for_url(self, key: str, timeout: float = 25.0) -> str:
        pattern = re.compile(rb"http://[\d.]+:" + str(PORT).encode() + rb"/\?k=" + re.escape(key.encode()))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            match = pattern.search(self.text())
            if match:
                return match.group(0).decode("ascii")
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        raise AssertionError(
            f"exe 未在 {timeout:g} 秒内打印使用密钥 {key!r} 的访问地址，输出：\n"
            + self.text().decode("utf-8", "replace")
        )

    def kill(self) -> None:
        if self.proc.poll() is None:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        wait_port_free()


class ExeSmokeTest(unittest.TestCase):
    KEY = "TestKey_1"

    @classmethod
    def setUpClass(cls) -> None:
        if os.name != "nt" or not EXE.exists():
            raise unittest.SkipTest("仅 Windows 且已打包 exe 时运行")
        cls.tmp = tempfile.mkdtemp(prefix="screentap_exe_")
        cls.exe_copy = Path(cls.tmp) / "app.exe"
        shutil.copy2(EXE, cls.exe_copy)
        cls.key_path = Path(cls.tmp) / KEY_FILENAME
        wait_port_free()
        cls.runner = ExeRunner(cls.exe_copy, stdin_value=cls.KEY)
        cls.url = cls.runner.wait_for_url(cls.KEY)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "runner"):
            cls.runner.kill()
        if hasattr(cls, "tmp"):
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def request(
        self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    def _cookie(self) -> str:
        status, headers, _ = self.request("GET", f"/?k={self.KEY}")
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("location"), "/")
        cookie = headers.get("set-cookie", "").split(";", 1)[0]
        self.assertTrue(cookie.startswith("screen_tap_key="))
        return cookie

    def test_01_first_run_saved_key_file_and_page(self) -> None:
        self.assertTrue(self.key_path.is_file(), "首次运行后应在 exe 同目录生成密钥文件")
        self.assertEqual(self.key_path.read_text(encoding="utf-8"), self.KEY + "\n")
        self.assertIn(f":{PORT}/?k={self.KEY}", self.url)

        status, _, _ = self.request("GET", "/")
        self.assertEqual(status, 403)

        cookie = self._cookie()
        status, _, page = self.request("GET", "/", headers={"Cookie": cookie})
        text = page.decode("utf-8")
        self.assertEqual(status, 200)
        for marker in (
            'id="leftClick"',
            'id="rightClick"',
            'id="wheelUp"',
            'id="wheelDown"',
            'id="zoomOut"',
            'id="zoomReset"',
            'id="zoomIn"',
            'id="cursorMark"',
            'id="textInput"',
            'id="textSend"',
            'id="backspaceBtn"',
            'id="enterBtn"',
            "/type",
            "/key",
            "虚拟鼠标",
            "移动光标",
        ):
            self.assertIn(marker, text, "exe 内置页面应包含虚拟鼠标、文字输入与缩放界面")

        # 手机浏览器拼出多余路径时，不再出现“页面不存在”
        status, _, page = self.request("GET", "/some/extra/path", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn("虚拟鼠标", page.decode("utf-8"))

    def test_02_stream_from_exe(self) -> None:
        cookie = self._cookie()
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=12)
        try:
            conn.request("GET", "/stream", headers={"Cookie": cookie})
            resp = conn.getresponse()
            try:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.getheader("Content-Type", "").startswith("multipart/x-mixed-replace"))
                self.assertEqual(resp.fp.readline().strip(), b"--frame")
                length = None
                while True:
                    line = resp.fp.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    name, _, value = line.decode("ascii").partition(":")
                    if name.strip().lower() == "content-length":
                        length = int(value.strip())
                self.assertIsNotNone(length)
                frame = resp.fp.read(length)  # type: ignore[arg-type]
                self.assertTrue(frame.startswith(b"\xff\xd8"))
                self.assertTrue(frame.endswith(b"\xff\xd9"))
                self.assertGreater(len(frame), 1000)
            finally:
                resp.close()
        finally:
            conn.close()

    def test_03_input_endpoints_require_auth_and_old_click_is_gone(self) -> None:
        # 注意：这里只发送无密钥请求或必被拒绝的方法，不触发真实鼠标操作。
        status, _, _ = self.request(
            "POST", "/move", b'{"x":0.5,"y":0.5}', {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 403)
        for path in ("/left", "/right"):
            status, _, _ = self.request("POST", path, b"{}", {"Content-Type": "application/json"})
            self.assertEqual(status, 403)
        status, _, _ = self.request(
            "POST", "/wheel", b'{"direction":"up"}', {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 403)
        status, _, _ = self.request(
            "POST", "/type", b'{"text":"hello"}', {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 403)
        status, _, _ = self.request(
            "POST", "/key", b'{"key":"backspace"}', {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 403)

        cookie = self._cookie()
        for path in ("/left", "/right", "/type", "/key"):
            status, _, _ = self.request("GET", path, headers={"Cookie": cookie})
            self.assertEqual(status, 405)
        status, _, _ = self.request("POST", "/click", b"{}", {"Content-Type": "application/json", "Cookie": cookie})
        self.assertEqual(status, 404)


class ExeKeyPersistenceTest(unittest.TestCase):
    def test_prompt_save_reuse_delete_and_manual_edit(self) -> None:
        if os.name != "nt" or not EXE.exists():
            self.skipTest("仅 Windows 且已打包 exe 时运行")
        with tempfile.TemporaryDirectory(prefix="screentap_keys_") as tmp:
            exe_copy = Path(tmp) / "app.exe"
            shutil.copy2(EXE, exe_copy)
            key_path = Path(tmp) / KEY_FILENAME

            # 1. 首次运行：无密钥文件，从 stdin 读取并保存
            wait_port_free()
            first = ExeRunner(exe_copy, stdin_value="First_Key1")
            try:
                first.wait_for_url("First_Key1")
                self.assertEqual(key_path.read_text(encoding="utf-8"), "First_Key1\n")
            finally:
                first.kill()

            # 2. 第二次运行：stdin 关闭，不再询问，直接读取 First_Key1
            second = ExeRunner(exe_copy)
            try:
                second.wait_for_url("First_Key1")
                self.assertEqual(key_path.read_text(encoding="utf-8"), "First_Key1\n")
            finally:
                second.kill()

            # 3. 删除密钥文件：重新询问并保存新密钥
            key_path.unlink()
            third = ExeRunner(exe_copy, stdin_value="Second_Key2")
            try:
                third.wait_for_url("Second_Key2")
                self.assertEqual(key_path.read_text(encoding="utf-8"), "Second_Key2\n")
            finally:
                third.kill()

            # 4. 手动把文件改成另一个密钥：不询问，直接使用文件中的新值
            key_path.write_text("Edited_Key3\n", encoding="utf-8")
            fourth = ExeRunner(exe_copy)
            try:
                fourth.wait_for_url("Edited_Key3")
            finally:
                fourth.kill()


if __name__ == "__main__":
    unittest.main(verbosity=2)
