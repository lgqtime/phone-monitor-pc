"""项目自检：真实抓屏 + 真实 HTTP 服务；鼠标操作替换为记录器，不移动真实鼠标。"""

from __future__ import annotations

import ctypes
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402

TOKEN = "testkey123"
COOKIE = f"{server.COOKIE_NAME}={TOKEN}"
JSON_HEADERS = {"Content-Type": "application/json"}


class ServerFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        server.enable_dpi_awareness()
        cls.hub = server.ScreenHub(max_width=640, quality=55, fps=10)
        cls.moves: list[tuple[int, int]] = []
        cls.lefts: list[bool] = []
        cls.rights: list[bool] = []
        cls.wheels: list[int] = []
        cls.typed: list[str] = []
        cls.keys: list[str] = []
        cls.app = server.App(
            cls.hub,
            TOKEN,
            move_fn=lambda x, y: cls.moves.append((x, y)),
            left_click_fn=lambda: cls.lefts.append(True),
            right_click_fn=lambda: cls.rights.append(True),
            wheel_fn=lambda delta: cls.wheels.append(delta),
            type_fn=lambda text: cls.typed.append(text),
            key_fn=lambda key: cls.keys.append(key),
        )
        cls.httpd = server.MonitorServer(("127.0.0.1", 0), cls.app)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(
            target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.hub.close()
        cls.thread.join(timeout=3)

    def clear_events(self) -> None:
        self.moves.clear()
        self.lefts.clear()
        self.rights.clear()
        self.wheels.clear()
        self.typed.clear()
        self.keys.clear()

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 8,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def post_json(
        self, path: str, payload: object, cookie: str | None = COOKIE
    ) -> tuple[int, dict[str, str], bytes]:
        headers = dict(JSON_HEADERS)
        if cookie:
            headers["Cookie"] = cookie
        return self.request("POST", path, json.dumps(payload).encode(), headers)

    def test_01_auth_and_page(self) -> None:
        status, _, _ = self.request("GET", "/")
        self.assertEqual(status, 403)

        status, _, _ = self.request("GET", "/?k=wrong")
        self.assertEqual(status, 403)

        status, headers, _ = self.request("GET", f"/?k={TOKEN}")
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("location"), "/")
        self.assertIn(f"{server.COOKIE_NAME}={TOKEN}", headers.get("set-cookie", ""))

        status, _, page = self.request("GET", "/", headers={"Cookie": COOKIE})
        self.assertEqual(status, 200)
        text = page.decode("utf-8")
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
            "/move",
            "/left",
            "/right",
            "/wheel",
            "/type",
            "/key",
            "移动光标",
        ):
            self.assertIn(marker, text)
        self.assertNotIn("/click", text, "旧版点击接口不应再出现在页面中")

    def test_02_stream_delivers_real_jpeg_frames(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/stream", headers={"Cookie": COOKIE})
            resp = conn.getresponse()
            try:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.getheader("Content-Type", "").startswith("multipart/x-mixed-replace"))
                self.assertEqual(resp.getheader("Connection"), "close")
                frames = [self._read_mjpeg_frame(resp), self._read_mjpeg_frame(resp)]
            finally:
                resp.close()
        finally:
            conn.close()

        for frame in frames:
            self.assertTrue(frame.startswith(b"\xff\xd8"), "应为 JPEG 开头")
            self.assertTrue(frame.endswith(b"\xff\xd9"), "应为 JPEG 结尾")
            self.assertGreater(len(frame), 1000)

        deadline = time.monotonic() + 3
        while self.hub._clients != 0 and time.monotonic() < deadline:  # noqa: SLF001
            time.sleep(0.05)
        self.assertEqual(self.hub._clients, 0, "断开后应释放观看计数")  # noqa: SLF001

    @staticmethod
    def _read_mjpeg_frame(resp: http.client.HTTPResponse) -> bytes:
        boundary = resp.fp.readline()
        if boundary.strip() != b"--frame":
            raise AssertionError(f"bad boundary: {boundary!r}")
        length = None
        while True:
            line = resp.fp.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            name, _, value = line.decode("ascii").partition(":")
            if name.strip().lower() == "content-length":
                length = int(value.strip())
        if length is None:
            raise AssertionError("missing Content-Length")
        data = resp.fp.read(length)
        trailing = resp.fp.read(2)
        if trailing != b"\r\n":
            raise AssertionError(f"bad trailing bytes: {trailing!r}")
        return data

    def test_03_move_only_moves_cursor_and_maps_coordinates(self) -> None:
        self.clear_events()
        monitor = self.hub.monitor
        half = (
            monitor["left"] + round(0.5 * (monitor["width"] - 1)),
            monitor["top"] + round(0.25 * (monitor["height"] - 1)),
        )
        corners = [
            (monitor["left"], monitor["top"]),
            (monitor["left"] + monitor["width"] - 1, monitor["top"] + monitor["height"] - 1),
        ]

        self.assertEqual(self.post_json("/move", {"x": 0.5, "y": 0.25})[0], 200)
        self.assertEqual(self.post_json("/move", {"x": 0, "y": 0})[0], 200)
        self.assertEqual(self.post_json("/move", {"x": 1, "y": 1})[0], 200)

        self.assertEqual(self.moves, [half, *corners])
        self.assertEqual(self.lefts, [], "移动光标不应触发左键")
        self.assertEqual(self.rights, [], "移动光标不应触发右键")
        self.assertEqual(self.wheels, [], "移动光标不应触发滚轮")

    def test_04_left_right_wheel_actions(self) -> None:
        self.clear_events()

        self.assertEqual(self.post_json("/left", {})[0], 200)
        # 左键 / 右键也允许空请求体
        self.assertEqual(self.request("POST", "/left", headers={"Cookie": COOKIE})[0], 200)
        self.assertEqual(self.post_json("/right", {})[0], 200)
        self.assertEqual(self.post_json("/wheel", {"direction": "up"})[0], 200)
        self.assertEqual(self.post_json("/wheel", {"direction": "down"})[0], 200)

        self.assertEqual(len(self.lefts), 2)
        self.assertEqual(len(self.rights), 1)
        self.assertEqual(self.wheels, [server.WHEEL_DELTA, -server.WHEEL_DELTA])
        self.assertEqual(self.moves, [], "点击和滚轮不应改变光标位置")

    def test_04b_type_text_and_press_keys(self) -> None:
        self.clear_events()

        self.assertEqual(self.post_json("/type", {"text": "你好 Hello 123!"})[0], 200)
        self.assertEqual(self.post_json("/type", {"text": "  leading and trailing  "})[0], 200)
        self.assertEqual(self.post_json("/type", {"text": "emoji😀换行\n下一行\tTab"})[0], 200)
        self.assertEqual(self.post_json("/key", {"key": "backspace"})[0], 200)
        self.assertEqual(self.post_json("/key", {"key": "enter"})[0], 200)
        self.assertEqual(self.post_json("/key", {"key": "tab"})[0], 200)

        self.assertEqual(
            self.typed,
            ["你好 Hello 123!", "  leading and trailing  ", "emoji😀换行\n下一行\tTab"],
        )
        self.assertEqual(self.keys, ["backspace", "enter", "tab"])
        self.assertEqual(self.moves, [], "文字输入不应改变光标位置")
        self.assertEqual(self.lefts, [], "文字输入不应触发左键")
        self.assertEqual(self.rights, [], "文字输入不应触发右键")
        self.assertEqual(self.wheels, [], "文字输入不应触发滚轮")

    def test_05_invalid_and_unauthorized_requests_do_nothing(self) -> None:
        self.clear_events()

        # 无密钥 / 错密钥
        for path, payload in (
            ("/move", {"x": 0.5, "y": 0.5}),
            ("/left", {}),
            ("/right", {}),
            ("/wheel", {"direction": "up"}),
            ("/type", {"text": "hello"}),
            ("/key", {"key": "backspace"}),
        ):
            self.assertEqual(self.post_json(path, payload, cookie=None)[0], 403)
            self.assertEqual(self.post_json(path, payload, cookie="screen_tap_key=bad")[0], 403)

        # 非法坐标 / 非法 JSON / 非法滚动方向
        self.assertEqual(self.post_json("/move", {"x": 1.01, "y": 0.5})[0], 400)
        self.assertEqual(self.post_json("/move", {"x": 0.5, "y": -0.01})[0], 400)
        self.assertEqual(self.post_json("/move", {"x": "0.5", "y": 0.5})[0], 400)
        self.assertEqual(self.post_json("/move", {"x": True, "y": 0.5})[0], 400)
        self.assertEqual(self.post_json("/move", {"x": float("nan"), "y": 0.5})[0], 400)
        self.assertEqual(self.post_json("/move", {"x": 0.5})[0], 400)
        self.assertEqual(self.post_json("/move", [0.5, 0.5])[0], 400)
        self.assertEqual(self.post_json("/wheel", {"direction": "left"})[0], 400)
        self.assertEqual(self.post_json("/wheel", {})[0], 400)
        self.assertEqual(self.post_json("/type", {})[0], 400)
        self.assertEqual(self.post_json("/type", {"text": ""})[0], 400)
        self.assertEqual(self.post_json("/type", {"text": 123})[0], 400)
        self.assertEqual(self.post_json("/type", {"text": ["a"]})[0], 400)
        self.assertEqual(self.post_json("/type", {"text": "x" * (server.MAX_TEXT_LEN + 1)})[0], 400)
        self.assertEqual(self.post_json("/type", {"text": "bad\u0000text"})[0], 400)
        self.assertEqual(self.post_json("/type", {"text": "bad\u001btext"})[0], 400)
        self.assertEqual(self.post_json("/key", {})[0], 400)
        self.assertEqual(self.post_json("/key", {"key": "ctrl+c"})[0], 400)
        self.assertEqual(self.post_json("/key", {"key": "delete"})[0], 400)
        self.assertEqual(self.post_json("/key", {"key": 1})[0], 400)
        status, _, _ = self.request(
            "POST", "/type", b'{"text":"hi"}', {"Content-Type": "text/plain", "Cookie": COOKIE}
        )
        self.assertEqual(status, 415)
        status, _, _ = self.request(
            "POST", "/key", b'{"key":"backspace"}', {"Content-Type": "text/plain", "Cookie": COOKIE}
        )
        self.assertEqual(status, 415)
        status, _, _ = self.request(
            "POST", "/type", b" " * 9000, {**JSON_HEADERS, "Cookie": COOKIE}
        )
        self.assertEqual(status, 400)

        status, _, _ = self.request(
            "POST", "/move", b'{"x":0.5,"y":0.5}', {"Content-Type": "text/plain", "Cookie": COOKIE}
        )
        self.assertEqual(status, 415)
        status, _, _ = self.request(
            "POST", "/move", b"{not json", {**JSON_HEADERS, "Cookie": COOKIE}
        )
        self.assertEqual(status, 400)
        status, _, _ = self.request(
            "POST", "/move", b" " * 2000, {**JSON_HEADERS, "Cookie": COOKIE}
        )
        self.assertEqual(status, 400)

        # 方法 / 路径错误
        for path in ("/move", "/left", "/right", "/wheel", "/type", "/key"):
            self.assertEqual(self.request("GET", path, headers={"Cookie": COOKIE})[0], 405)
        self.assertEqual(self.post_json("/click", {"x": 0.5, "y": 0.5})[0], 404)
        self.assertEqual(self.post_json("/unknown", {})[0], 404)

        # 非接口 GET 仍然回退监控页
        status, _, page = self.request("GET", "/unknown", headers={"Cookie": COOKIE})
        self.assertEqual(status, 200)
        self.assertIn("虚拟鼠标", page.decode("utf-8"))

        self.assertEqual(self.moves, [])
        self.assertEqual(self.lefts, [])
        self.assertEqual(self.rights, [])
        self.assertEqual(self.wheels, [])
        self.assertEqual(self.typed, [])
        self.assertEqual(self.keys, [])

    def test_06_no_auth_mode_and_coordinate_math(self) -> None:
        old_hub = self.app.hub
        fake_hub = server.ScreenHub.__new__(server.ScreenHub)
        fake_hub.monitor = {"left": 0, "top": 0, "width": 100, "height": 50}
        self.app.hub = fake_hub
        try:
            self.assertEqual(fake_hub.to_native(0.6, 0.6), (59, 29))
            self.assertEqual(fake_hub.to_native(0, 0), (0, 0))
            self.assertEqual(fake_hub.to_native(1, 1), (99, 49))
        finally:
            self.app.hub = old_hub
            del fake_hub

        hits: list[str] = []
        app = server.App(
            hub=self.hub,
            token="",
            left_click_fn=lambda: hits.append("left"),
            right_click_fn=lambda: hits.append("right"),
        )
        httpd = server.MonitorServer(("127.0.0.1", 0), app)
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("GET", "/")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            resp.read()

            for path in ("/left", "/right"):
                conn.request("POST", path, b"{}", JSON_HEADERS)
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                resp.read()
            conn.close()
            self.assertEqual(hits, ["left", "right"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


class KeyboardHelperTest(unittest.TestCase):
    def test_input_struct_layout(self) -> None:
        if sys.platform == "win32":
            expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
            self.assertEqual(ctypes.sizeof(server.INPUT), expected)

    def test_build_unicode_inputs_for_text_newline_and_tab(self) -> None:
        self.assertEqual(server._build_text_inputs(""), [])  # noqa: SLF001
        inputs = server._build_text_inputs("A中😀\n\t")  # noqa: SLF001
        # A(2) + 中(2) + emoji 代理对 2 个码元(4) + 回车(2) + Tab(2) = 12 个键盘事件
        self.assertEqual(len(inputs), 12)
        self.assertTrue(all(item.type == server.INPUT_KEYBOARD for item in inputs))

        down = inputs[0]
        self.assertEqual(down.ki.wScan, ord("A"))
        self.assertEqual(down.ki.wVk, 0)
        self.assertEqual(down.ki.dwFlags, server.KEYEVENTF_UNICODE)
        up = inputs[1]
        self.assertEqual(up.ki.wScan, ord("A"))
        self.assertEqual(up.ki.dwFlags, server.KEYEVENTF_UNICODE | server.KEYEVENTF_KEYUP)

        # 中文是单个 UTF-16 码元；emoji 拆成高低代理两个码元
        self.assertEqual(inputs[2].ki.wScan, ord("中"))
        expected_units = [int.from_bytes(b, "little") for b in (b"\x3d\xd8", b"\x00\xde")]
        self.assertEqual(
            [inputs[i].ki.wScan for i in (4, 6)],
            expected_units,
        )

        # 换行和 Tab 分别转为 VK_RETURN、VK_TAB 的按下/抬起
        self.assertEqual(inputs[8].ki.wVk, server.VK_RETURN)
        self.assertEqual(inputs[9].ki.wVk, server.VK_RETURN)
        self.assertEqual(inputs[9].ki.dwFlags, server.KEYEVENTF_KEYUP)
        self.assertEqual(inputs[10].ki.wVk, server.VK_TAB)
        self.assertEqual(inputs[11].ki.wVk, server.VK_TAB)
        self.assertEqual(inputs[11].ki.dwFlags, server.KEYEVENTF_KEYUP)

        # \r\n 归一化为单个回车，而不是两个
        self.assertEqual(len(server._build_text_inputs("a\r\nb")), 6)  # noqa: SLF001

    def test_unknown_key_rejected_before_sending(self) -> None:
        with self.assertRaises(ValueError):
            server.press_key("ctrl+c")


class KeyFileTest(unittest.TestCase):
    def test_validation_rules(self) -> None:
        for good in ("a", "A_b-1.2", "x" * 64, "123456"):
            self.assertTrue(server.is_valid_key(good), good)
        for bad in ("", "x" * 65, "has space", "中文密钥", "a/b", "a?b", "a&b", "a=b"):
            self.assertFalse(server.is_valid_key(bad), bad)

    def test_missing_file_prompts_validates_and_saves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / server.KEY_FILENAME
            answers = iter(["bad key", "", "x" * 65, "Good_Key-1"])
            prompts: list[str] = []
            logs: list[str] = []

            def fake_input(prompt: str) -> str:
                prompts.append(prompt)
                return next(answers)

            key = server.ensure_access_key(path, input_fn=fake_input, output_fn=logs.append)
            self.assertEqual(key, "Good_Key-1")
            self.assertEqual(len(prompts), 4, "非法/空/超长输入都应被拒绝并重新询问")
            self.assertEqual(path.read_text(encoding="utf-8"), "Good_Key-1\n")
            self.assertTrue(any("密钥已保存" in line for line in logs))

            # 后续启动直接读取，不能再询问
            def must_not_prompt(prompt: str) -> str:
                raise AssertionError("已有密钥文件时不应再次询问")

            logs.clear()
            key2 = server.ensure_access_key(path, input_fn=must_not_prompt, output_fn=logs.append)
            self.assertEqual(key2, "Good_Key-1")
            self.assertTrue(any("已读取访问密钥文件" in line for line in logs))

    def test_delete_invalid_or_bom_file_behaviour(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / server.KEY_FILENAME
            logs: list[str] = []

            # 删除后重新填写新密钥
            path.write_text("First123\n", encoding="utf-8")
            self.assertEqual(
                server.ensure_access_key(path, input_fn=lambda p: "unused", output_fn=logs.append),
                "First123",
            )
            path.unlink()
            self.assertEqual(
                server.ensure_access_key(path, input_fn=lambda p: "NewKey-2", output_fn=logs.append),
                "NewKey-2",
            )
            self.assertEqual(path.read_text(encoding="utf-8"), "NewKey-2\n")

            # 空文件 / 格式错误文件会重新询问并覆盖
            path.write_text("   \n", encoding="utf-8")
            self.assertEqual(
                server.ensure_access_key(path, input_fn=lambda p: "AfterEmpty3", output_fn=logs.append),
                "AfterEmpty3",
            )
            path.write_text("bad key with space\n", encoding="utf-8")
            self.assertEqual(
                server.ensure_access_key(path, input_fn=lambda p: "AfterBad4", output_fn=logs.append),
                "AfterBad4",
            )

            # 带 UTF-8 BOM 和 Windows 换行的文件也能正确读取
            path.write_bytes(b"\xef\xbb\xbfBomKey5\r\n")

            def must_not_prompt(prompt: str) -> str:
                raise AssertionError("有效密钥不应询问")

            self.assertEqual(
                server.ensure_access_key(path, input_fn=must_not_prompt, output_fn=logs.append),
                "BomKey5",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
