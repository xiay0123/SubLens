"""页面本地模型开关：状态机、脚本调用和任务保护。"""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens.web import server as web_server


class TestModelControlState(unittest.TestCase):
    def test_only_one_operation_at_a_time(self):
        control = web_server.ModelControl()
        self.assertTrue(control.try_begin("start"))
        self.assertFalse(control.try_begin("stop"))
        self.assertEqual(control.snapshot()["action"], "start")
        self.assertTrue(control.snapshot()["busy"])
        control.finish("start", "本地模型已启动")
        self.assertFalse(control.snapshot()["busy"])
        self.assertTrue(control.try_begin("stop"))
        control.finish("stop", "本地模型已关闭")

    def test_run_model_script_uses_powershell_and_passes_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "start-model.ps1"
            script.write_text("Write-Output 'ok'\n", encoding="utf-8")
            captured = {}

            class FakeProcess:
                def __init__(self, returncode, output):
                    self.returncode = returncode
                    self.output = output
                    self.stdout = None

                def wait(self, timeout=None):
                    self.stdout.write(self.output)
                    self.stdout.flush()
                    return self.returncode

            def fake_popen(cmd, **kwargs):
                captured["cmd"] = [str(x) for x in cmd]
                captured["kwargs"] = kwargs
                proc = FakeProcess(0, b"started\r\n")
                proc.stdout = kwargs["stdout"]
                return proc

            env = {
                "SUBLENS_MODEL_START_SCRIPT": str(script),
                "SUBLENS_LOCAL_URL": "http://127.0.0.1:1234/v1",
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                web_server.subprocess, "Popen", side_effect=fake_popen
            ):
                output = web_server._run_model_script("start")
            self.assertEqual(output, "started")
            cmd = captured["cmd"]
            self.assertEqual(Path(cmd[0]).name.lower(), "powershell.exe")
            self.assertIn("-File", cmd)
            self.assertEqual(cmd[cmd.index("-File") + 1], str(script))
            self.assertEqual(cmd[cmd.index("-Port") + 1], "1234")
            self.assertIsNotNone(captured["kwargs"]["stdout"])

    def test_run_model_script_raises_with_script_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "stop-model.ps1"
            script.write_text("", encoding="utf-8")
            class FakeProcess:
                returncode = 1

                def wait(self, timeout=None):
                    self.stdout.write(b"port busy\n")
                    self.stdout.flush()
                    return 1

            def fake_popen(cmd, **kwargs):
                proc = FakeProcess()
                proc.stdout = kwargs["stdout"]
                return proc

            with mock.patch.dict(
                os.environ, {"SUBLENS_MODEL_STOP_SCRIPT": str(script)}, clear=False
            ), mock.patch.object(web_server.subprocess, "Popen", side_effect=fake_popen):
                with self.assertRaises(RuntimeError) as ctx:
                    web_server._run_model_script("stop")
            self.assertIn("port busy", str(ctx.exception))


class TestModelControlHTTP(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.httpd = web_server.SubLensHTTPServer(("127.0.0.1", 0), [self.root])
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.jobs.shutdown()
        self._tmp.cleanup()

    def request(self, method, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = json.loads(response.read().decode("utf-8"))
        conn.close()
        return response.status, data

    def test_start_and_stop_update_online_status(self):
        model = {"online": False}

        def collect():
            return {"online": model["online"], "checked_at": time.time()}

        def run_script(action):
            model["online"] = action == "start"
            return f"{action} done"

        with mock.patch.object(
            web_server, "_collect_model_status", side_effect=collect
        ), mock.patch.object(
            web_server, "_run_model_script", side_effect=run_script
        ) as script:
            status, data = self.request(
                "GET", "/api/model-status"
            )
            self.assertEqual(status, 200)
            self.assertFalse(data["online"])
            self.assertEqual(data["active_jobs"], 0)
            self.assertFalse(data["control"]["busy"])

            status, data = self.request("POST", "/api/model/start", {})
            self.assertEqual(status, 200)
            self.assertTrue(data["online"])
            self.assertEqual(data["message"], "本地模型已启动")
            script.assert_called_once_with("start")

            status, data = self.request("GET", "/api/model-status")
            self.assertEqual(status, 200)
            self.assertTrue(data["online"])
            self.assertFalse(data["control"]["busy"])

            # 已在运行时再次启动是幂等的，不再执行脚本。
            status, data = self.request("POST", "/api/model/start", {})
            self.assertEqual(status, 200)
            self.assertFalse(data["changed"])
            self.assertEqual(script.call_count, 1)

            status, data = self.request("POST", "/api/model/stop", {})
            self.assertEqual(status, 200)
            self.assertFalse(data["online"])
            script.assert_called_with("stop")
            self.assertEqual(script.call_count, 2)

    def test_model_switch_is_blocked_while_job_is_active(self):
        video = self.root / "episode.mkv"
        video.write_bytes(b"not-a-real-video")
        with self.httpd.jobs._lock:
            job = self.httpd.jobs._new_job(video, {"provider": "local"})
        ran = []
        with mock.patch.object(
            web_server,
            "_collect_model_status",
            return_value={"online": False, "checked_at": time.time()},
        ), mock.patch.object(
            web_server,
            "_run_model_script",
            side_effect=lambda action: ran.append(action) or "ok",
        ):
            status, data = self.request("POST", "/api/model/start", {})
            self.assertEqual(status, 409)
            self.assertIn("任务正在运行或排队", data["error"])
            self.assertEqual(ran, [])
            self.assertEqual(self.httpd.model_control.snapshot()["busy"], False)
        with self.httpd.jobs._lock:
            job.status = "done"

    def test_config_exposes_model_control_capability(self):
        status, data = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(data["model_control_supported"])


if __name__ == "__main__":
    unittest.main()
