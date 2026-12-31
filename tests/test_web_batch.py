"""网页版批量翻译的离线测试：不调用真实 ffmpeg/Whisper。"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sublens.web import server as web_server


class SimJobManager(web_server.JobManager):
    """用线程模拟子进程执行，便于稳定测试队列状态。"""

    def __init__(self, fail_names=(), hold_first=False):
        self.fail_names = set(fail_names)
        self.hold_first = hold_first
        self.first_started = threading.Event()
        self.release = threading.Event()
        self._started_count = 0
        self._count_lock = threading.Lock()
        super().__init__()

    def _run(self, job):
        with self._count_lock:
            number = self._started_count
            self._started_count += 1
        with job.lock:
            job.status = "running"
            job.started = time.time()
            job.stage = "模拟运行"
        if self.hold_first and number == 0:
            self.first_started.set()
            self.release.wait(2)
        time.sleep(0.005)
        with job.lock:
            job.ended = time.time()
            if job.cancel_requested:
                job.status = "cancelled"
                job.stage = "已取消"
            elif Path(job.video).name in self.fail_names:
                job.status = "error"
                job.stage = "失败"
                job.error = "模拟失败"
            else:
                job.status = "done"
                job.stage = "完成"
                job.percent = 100.0


def wait_until(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class TestJobOptions(unittest.TestCase):
    def test_local_provider_forces_single_worker(self):
        options = web_server._parse_job_options(
            {"provider": "local", "workers": 8, "mode": "asr"}
        )
        self.assertEqual(options["workers"], 1)
        self.assertEqual(options["mode"], "asr")

    def test_local_auto_provider_forces_single_worker(self):
        options = web_server._parse_job_options(
            {"provider": "local-auto", "workers": 8, "mode": "asr"}
        )
        self.assertEqual(options["provider"], "local-auto")
        self.assertEqual(options["workers"], 1)
        job = web_server.Job(id="abcdef123456", video="x.mkv", options=options)
        command = web_server.JobManager._build_command(job)
        self.assertEqual(command[command.index("--provider") + 1], "local-auto")

    def test_deepseek_provider_forces_single_worker(self):
        options = web_server._parse_job_options(
            {"provider": "deepseek", "workers": 8, "mode": "asr"}
        )
        self.assertEqual(options["provider"], "deepseek")
        self.assertEqual(options["workers"], 1)
        job = web_server.Job(id="abcdef123456", video="x.mkv", options=options)
        command = web_server.JobManager._build_command(job)
        self.assertEqual(command[command.index("--provider") + 1], "deepseek")

    def test_invalid_mode_and_provider_rejected(self):
        with self.assertRaises(ValueError):
            web_server._parse_job_options({"mode": "bogus"})
        with self.assertRaises(ValueError):
            web_server._parse_job_options({"provider": "bogus"})

    def test_track_indices_are_optional(self):
        options = web_server._parse_job_options({"subtitle": "2", "audio": 0})
        self.assertEqual(options["subtitle"], 2)
        self.assertEqual(options["audio"], 0)
        self.assertIsNone(web_server._parse_job_options({})["subtitle"])

    def test_refresh_asr_is_parsed_and_passed_to_cli(self):
        options = web_server._parse_job_options({"force": True, "refresh_asr": True})
        self.assertTrue(options["refresh_asr"])
        job = web_server.Job(id="abcdef123456", video="x.mkv", options=options)
        command = web_server.JobManager._build_command(job)
        self.assertIn("--force", command)
        self.assertIn("--refresh-asr", command)
        self.assertFalse(web_server._parse_job_options({})["refresh_asr"])

    def test_google_cloud_key_is_masked_and_passed_through_environment(self):
        options = web_server._parse_job_options(
            {"provider": "google-cloud", "api_key": "secret-key"}
        )
        self.assertEqual(options["api_key"], "secret-key")
        job = web_server.Job(id="abcdef123456", video="x.mkv", options=options)
        self.assertEqual(job.to_dict()["options"]["api_key"], "***")
        env = web_server.JobManager._build_env(job)
        self.assertEqual(env["GOOGLE_API_KEY"], "secret-key")
        self.assertNotIn("secret-key", " ".join(web_server.JobManager._build_command(job)))

    def test_baidu_credentials_are_validated_masked_and_passed_through_environment(self):
        options = web_server._parse_job_options(
            {
                "provider": "baidu",
                "workers": 8,
                "baidu_app_id": "app-123",
                "baidu_secret_key": "secret-key",
                "baidu_monthly_limit": 250000,
            }
        )
        self.assertEqual(options["workers"], 1)
        self.assertEqual(options["baidu_app_id"], "app-123")
        self.assertEqual(options["baidu_secret_key"], "secret-key")
        self.assertEqual(options["baidu_monthly_limit"], 250000)
        job = web_server.Job(id="abcdef123456", video="x.mkv", options=options)
        self.assertEqual(job.to_dict()["options"]["baidu_secret_key"], "***")
        env = web_server.JobManager._build_env(job)
        self.assertEqual(env["BAIDU_TRANSLATE_APP_ID"], "app-123")
        self.assertEqual(env["BAIDU_TRANSLATE_SECRET_KEY"], "secret-key")
        self.assertEqual(env["SUBLENS_BAIDU_MONTHLY_LIMIT"], "250000")
        command = web_server.JobManager._build_command(job)
        self.assertNotIn("secret-key", " ".join(command))
        self.assertNotIn("app-123", " ".join(command))

    def test_baidu_missing_credentials_and_limit_are_handled(self):
        with mock.patch.object(
            web_server.config, "load_baidu_credentials", return_value=("", "")
        ):
            with self.assertRaises(ValueError):
                web_server._parse_job_options({"provider": "baidu"})
        options = web_server._parse_job_options(
            {
                "provider": "baidu",
                "baidu_app_id": "app",
                "baidu_secret_key": "secret",
                "baidu_monthly_limit": 9_999_999,
            }
        )
        self.assertEqual(options["baidu_monthly_limit"], 1_000_000)

    def test_baidu_fixed_credentials_are_used_when_blank(self):
        with mock.patch.object(
            web_server.config,
            "load_baidu_credentials",
            return_value=("fixed-app", "fixed-secret"),
        ):
            blank = web_server._parse_job_options({"provider": "baidu"})
            self.assertEqual(blank["baidu_app_id"], "fixed-app")
            self.assertEqual(blank["baidu_secret_key"], "fixed-secret")
            prefilled = web_server._parse_job_options(
                {"provider": "baidu", "baidu_app_id": "fixed-app"}
            )
            self.assertEqual(prefilled["baidu_secret_key"], "fixed-secret")
            custom = web_server._parse_job_options(
                {
                    "provider": "baidu",
                    "baidu_app_id": "custom-app",
                    "baidu_secret_key": "custom-secret",
                }
            )
            self.assertEqual(custom["baidu_app_id"], "custom-app")
            self.assertEqual(custom["baidu_secret_key"], "custom-secret")

    def test_reuse_existing_subs_is_parsed_and_passed_to_cli(self):
        self.assertFalse(web_server._parse_job_options({})["reuse_existing_subs"])
        options = web_server._parse_job_options({"reuse_existing_subs": True})
        self.assertTrue(options["reuse_existing_subs"])
        job = web_server.Job(id="abcdef123456", video="x.mkv", options=options)
        command = web_server.JobManager._build_command(job)
        self.assertIn("--reuse-existing-subs", command)
        self.assertTrue(job.to_dict()["options"]["reuse_existing_subs"])


class TestMovieGrouping(unittest.TestCase):
    def test_season_folders_share_one_series_group(self):
        base = r"\\NAS\media\links\动漫\国产动漫\镇魂街 (2016)"
        key, name = web_server._movie_group(base + r"\Season 1")
        self.assertEqual(key, base)
        self.assertEqual(name, "镇魂街 (2016)")
        self.assertEqual(web_server._movie_group(base + r"\Season 12 "), (base, "镇魂街 (2016)"))
        self.assertEqual(web_server._movie_group(base + r"\S02"), (base, "镇魂街 (2016)"))

    def test_regular_folder_stays_its_own_group(self):
        folder = r"D:\Movies\蛛楼 (2026)"
        self.assertEqual(web_server._movie_group(folder), (folder, "蛛楼 (2026)"))
        self.assertEqual(
            web_server._movie_group(r"E:\Anime\Show\Season 1"),
            (r"E:\Anime\Show", "Show"),
        )


class TestSidecarSubtitles(unittest.TestCase):
    def test_lists_matching_sidecars_first_and_skips_empty_or_non_subtitles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "EP01.mkv").write_bytes(b"video")
            for name in ("EP01.zh.zh.srt", "EP01.vtt", "EP01.zh.ass", "other.en.srt", "EP01.srt"):
                (root / name).write_text("subtitle", encoding="utf-8")
            (root / "empty.srt").write_text("", encoding="utf-8")
            (root / "EP01.txt").write_text("not a subtitle", encoding="utf-8")
            subs = web_server._list_sidecar_subtitles(root / "EP01.mkv")
            self.assertEqual(
                [item["name"] for item in subs],
                ["EP01.zh.ass", "EP01.zh.zh.srt", "EP01.srt", "EP01.vtt", "other.en.srt"],
            )
            self.assertEqual([item["match"] for item in subs], [True, True, True, True, False])
            self.assertNotIn("empty.srt", [item["name"] for item in subs])
            self.assertNotIn("EP01.txt", [item["name"] for item in subs])


class TestDerivedVideoFilter(unittest.TestCase):
    def test_generated_mkv_outputs_are_not_scanned_as_new_sources(self):
        for name in ("EP01.zh.mkv", "EP01.zh.zh.mkv", "EP01.zh-en.mkv", "EP01.mux.mkv", "EP01.ZH.MKV"):
            self.assertTrue(web_server._is_derived_video(Path(name)), name)
        for name in ("EP01.mkv", "EP01.en.mkv", "EP01 - 第 1 集.mkv", "EP01.zh.srt"):
            self.assertFalse(web_server._is_derived_video(Path(name)), name)


class TestModelMonitor(unittest.TestCase):
    def test_parse_llama_timing_text_and_totals(self):
        text = "\n".join([
            "17.00.00.100 I slot print_timing: id  0 | task 77590 | prompt eval time =      50.00 ms /   100 tokens (    0.50 ms per token,  2000.00 tokens per second)",
            "17.00.00.110 I slot print_timing: id  0 | task 77590 |        eval time =     500.00 ms /   100 tokens (    5.00 ms per token,   200.00 tokens per second)",
            "17.00.00.120 I slot print_timing: id  0 | task 77590 |       total time =     550.00 ms /   200 tokens",
            "17.00.01.100 I slot print_timing: id  0 | task 77591 | prompt eval time =      40.00 ms /   200 tokens (    0.20 ms per token,  5000.00 tokens per second)",
            "17.00.01.110 I slot print_timing: id  0 | task 77591 |        eval time =     250.00 ms /    50 tokens (    5.00 ms per token,   200.00 tokens per second)",
            "17.00.01.120 I slot print_timing: id  0 | task 77591 |       total time =     290.00 ms /   250 tokens",
        ])
        result = web_server._parse_llama_timing_text(text)
        self.assertTrue(result["available"])
        self.assertEqual(result["latest"]["task_id"], 77591)
        self.assertEqual(result["latest"]["gen_tps"], 200.0)
        self.assertEqual(result["latest"]["ttft_ms"], 45.0)
        self.assertEqual(result["average"]["gen_tps"], 200.0)
        self.assertEqual(result["average"]["requests"], 2)
        self.assertEqual(len(result["recent"]), 2)

    def test_static_ui_wires_model_monitor(self):
        static = Path(__file__).resolve().parent.parent / "sublens" / "web" / "static"
        html = (static / "index.html").read_text(encoding="utf-8")
        js = (static / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="monitorGenTps"', html)
        self.assertIn('id="monitorTtft"', html)
        self.assertIn("/api/model-status", js)
        self.assertIn("startModelMonitor", js)

    def test_all_javascript_id_references_exist_exactly_once(self):
        import re

        static = Path(__file__).resolve().parent.parent / "sublens" / "web" / "static"
        html = (static / "index.html").read_text(encoding="utf-8")
        js = (static / "app.js").read_text(encoding="utf-8")
        html_ids = re.findall(r'id="([^"]+)"', html)
        js_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
        self.assertEqual(len(html_ids), len(set(html_ids)))
        self.assertEqual(js_ids - set(html_ids), set())

    def test_primary_workflow_and_advanced_options_are_explicit(self):
        static = Path(__file__).resolve().parent.parent / "sublens" / "web" / "static"
        html = (static / "index.html").read_text(encoding="utf-8")
        self.assertIn("选择媒体", html)
        self.assertIn("选择影片，开始制作中文字幕", html)
        self.assertIn('class="advanced-options"', html)
        self.assertIn('aria-controls="monitorDetails"', html)

    def test_task_center_covers_single_jobs_batches_and_refresh_restore(self):
        static = Path(__file__).resolve().parent.parent / "sublens" / "web" / "static"
        html = (static / "index.html").read_text(encoding="utf-8")
        js = (static / "app.js").read_text(encoding="utf-8")
        for element_id in ("taskModal", "taskList", "taskSummary", "taskModalClose"):
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn('data-task-filter="single"', html)
        self.assertIn('data-task-filter="batch"', html)
        self.assertIn("restoreActiveWork", js)
        self.assertIn("openSingleTask", js)
        self.assertIn('api("/api/jobs")', js)
        self.assertIn('api("/api/batches")', js)

    def test_refresh_asr_controls_exist_for_single_and_batch(self):
        static = Path(__file__).resolve().parent.parent / "sublens" / "web" / "static"
        html = (static / "index.html").read_text(encoding="utf-8")
        js = (static / "app.js").read_text(encoding="utf-8")
        for element_id in ("refreshAsrCheck", "batchRefreshAsrCheck"):
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn("refresh_asr: $(\"refreshAsrCheck\").checked", js)
        self.assertIn("refresh_asr: $(\"batchRefreshAsrCheck\").checked", js)
        self.assertIn("batchRefreshAsrCheck\").checked = $(\"refreshAsrCheck\").checked", js)


class TestScanLimit(unittest.TestCase):
    def test_default_scan_limit_exceeds_old_800_cap(self):
        self.assertGreaterEqual(web_server.MAX_SCAN, 10000)
        self.assertEqual(web_server.MAX_BATCH_VIDEOS, web_server.MAX_SCAN)

    def test_truncated_flag_follows_configured_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("A.mkv", "B.mkv", "C.mkv"):
                with (root / name).open("wb") as handle:
                    handle.truncate(10 * 1024 * 1024)
            scanner = web_server.MovieScanner()
            with mock.patch.object(web_server, "MAX_SCAN", 2):
                movies, truncated = scanner.scan(root, refresh=True)
            self.assertEqual(len(movies), 2)
            self.assertTrue(truncated)
            with mock.patch.object(web_server, "MAX_SCAN", 10):
                movies, truncated = scanner.scan(root, refresh=True)
            self.assertEqual(len(movies), 3)
            self.assertFalse(truncated)


class TestDirectoryBrowse(unittest.TestCase):
    def test_browse_dirs_lists_sorted_child_directories_and_skips_noise(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("Season 10", "Season 2", "Season 1", "sample", ".hidden", "动漫"):
                (root / name).mkdir()
            (root / "Season 1" / "子目录").mkdir()
            (root / "note.txt").write_text("not a directory", encoding="utf-8")
            data = web_server._browse_dirs(root)
            self.assertEqual(data["path"], str(root))
            self.assertEqual(
                [item["name"] for item in data["dirs"]],
                ["Season 1", "Season 2", "Season 10", "动漫"],
            )
            self.assertEqual(data["parent"], str(root.parent))


class TestBatchQueue(unittest.TestCase):
    def test_natural_order_progress_and_skipped_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / name for name in ("E10.mkv", "E2.mkv", "E1.mkv", "E3.mkv")]
            manager = SimJobManager()
            try:
                batch = manager.create_batch(paths, {"mode": "auto"}, name="测试番")
                self.assertEqual(
                    [Path(manager.jobs[jid].video).name for jid in batch.job_ids],
                    ["E1.mkv", "E2.mkv", "E3.mkv", "E10.mkv"],
                )
                self.assertTrue(
                    wait_until(lambda: manager.batch_view(batch.id)["status"] == "done")
                )
                view = manager.batch_view(batch.id)
                self.assertEqual(view["percent"], 100.0)
                self.assertEqual(view["counts"]["done"], 4)
                self.assertEqual(len(view["items"]), 4)
                self.assertTrue(all(item["status"] == "done" for item in view["items"]))

                job = manager.jobs[batch.job_ids[0]]
                manager._handle_line(job, "输出已存在：D:\\anime\\E1.zh.srt")
                self.assertTrue(job.skipped)
                self.assertEqual(job.stage, "跳过（已有字幕）")
            finally:
                manager.shutdown()

    def test_partial_failure_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / f"E{i:02d}.mkv" for i in (1, 2, 3)]
            manager = SimJobManager(fail_names={"E02.mkv"})
            try:
                batch = manager.create_batch(paths, {"mode": "auto"}, name="重试测试")
                self.assertTrue(
                    wait_until(lambda: manager.batch_view(batch.id)["status"] == "partial")
                )
                view = manager.batch_view(batch.id)
                self.assertEqual(view["counts"]["done"], 2)
                self.assertEqual(view["counts"]["error"], 1)
                self.assertEqual(view["items"][1]["error"], "模拟失败")

                manager.fail_names.discard("E02.mkv")
                retry = manager.retry_batch(batch.id)
                self.assertIsNotNone(retry)
                self.assertIn("重试", retry["name"])
                self.assertEqual(retry["counts"]["total"], 1)
                self.assertTrue(wait_until(lambda: manager.batch_view(retry["id"])["status"] == "done"))
                self.assertEqual(manager.batch_view(retry["id"])["counts"]["done"], 1)
                self.assertIsNone(manager.retry_batch(retry["id"]))
            finally:
                manager.shutdown()

    def test_cancel_whole_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / f"E{i:02d}.mkv" for i in (1, 2, 3, 4)]
            manager = SimJobManager(hold_first=True)
            try:
                batch = manager.create_batch(paths, {"mode": "auto"})
                self.assertTrue(manager.first_started.wait(2))
                cancelled = manager.cancel_batch(batch.id)
                self.assertEqual(cancelled["status"], "running")
                self.assertEqual(cancelled["counts"]["cancelled"], 3)
                self.assertEqual(cancelled["counts"]["running"], 1)
                manager.release.set()
                self.assertTrue(
                    wait_until(lambda: manager.batch_view(batch.id)["status"] == "cancelled")
                )
                view = manager.batch_view(batch.id)
                self.assertEqual(view["counts"]["cancelled"], 4)
                self.assertEqual(view["counts"]["done"], 0)
            finally:
                manager.release.set()
                manager.shutdown()

    def test_long_batch_is_not_pruned_by_single_job_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / f"E{i:03d}.mkv" for i in range(1, 71)]
            manager = SimJobManager()
            try:
                batch = manager.create_batch(paths, {"mode": "auto"}, name="长篇测试")
                self.assertTrue(
                    wait_until(lambda: manager.batch_view(batch.id)["status"] == "done", timeout=5)
                )
                manager.create(paths[0], {"mode": "auto"})
                self.assertTrue(
                    wait_until(
                        lambda: manager.get(manager.order[-1]).status == "done", timeout=2
                    )
                )
                view = manager.batch_view(batch.id)
                self.assertEqual(view["counts"]["total"], 70)
                self.assertEqual(len(view["items"]), 70)
                self.assertEqual(view["counts"]["done"], 70)
            finally:
                manager.shutdown()


class TestBatchAppendQueue(unittest.TestCase):
    def test_append_to_running_batch_keeps_options_and_adds_to_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = SimJobManager(hold_first=True)
            try:
                batch = manager.create_batch(
                    [root / "E02.mkv", root / "E01.mkv"],
                    {"mode": "asr", "refresh_asr": True, "mux": True},
                    name="追加测试",
                )
                self.assertTrue(manager.first_started.wait(2))
                result = manager.append_to_batch(
                    batch.id, [root / "E10.mkv", root / "E01.mkv", root / "E03.mkv"]
                )
                self.assertIsNotNone(result)
                view, added_ids, duplicates = result
                self.assertEqual(len(added_ids), 2)
                self.assertEqual(len(duplicates), 1)
                self.assertEqual(
                    [item["video_name"] for item in view["items"]],
                    ["E01.mkv", "E02.mkv", "E03.mkv", "E10.mkv"],
                )
                self.assertEqual(view["counts"]["total"], 4)
                self.assertEqual(view["status"], "running")
                for added_id in added_ids:
                    options = manager.get(added_id).options
                    self.assertTrue(options["refresh_asr"])
                    self.assertTrue(options["mux"])
                manager.release.set()
                self.assertTrue(
                    wait_until(lambda: manager.batch_view(batch.id)["status"] == "done")
                )
                self.assertEqual(manager.batch_view(batch.id)["counts"]["done"], 4)
            finally:
                manager.release.set()
                manager.shutdown()

    def test_append_rejects_finished_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = SimJobManager()
            try:
                batch = manager.create_batch([root / "E1.mkv"], {"mode": "auto"})
                self.assertTrue(
                    wait_until(lambda: manager.batch_view(batch.id)["status"] == "done")
                )
                with self.assertRaises(ValueError):
                    manager.append_to_batch(batch.id, [root / "E2.mkv"])
            finally:
                manager.shutdown()


class TestBatchHTTP(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for name in ("E10.mkv", "E2.mkv", "E1.mkv"):
            (self.root / name).write_bytes(b"dummy")
        self.httpd = web_server.SubLensHTTPServer(("127.0.0.1", 0), [self.root])
        self.httpd.jobs.shutdown()
        self.httpd.jobs = SimJobManager()
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.jobs.shutdown()
        self._tmp.cleanup()

    def request(self, method, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = json.loads(response.read().decode("utf-8"))
        conn.close()
        return response.status, data

    def test_create_batch_and_query_progress(self):
        paths = [str(self.root / name) for name in ("E10.mkv", "E2.mkv", "E1.mkv")]
        status, data = self.request(
            "POST",
            "/api/batches",
            {
                "videos": paths,
                "name": "整部测试番",
                "mode": "auto",
                "bilingual": True,
                "subtitle": 2,
                "audio": 1,
            },
        )
        self.assertEqual(status, 201)
        batch = data["batch"]
        self.assertEqual(batch["name"], "整部测试番")
        self.assertEqual([item["video_name"] for item in batch["items"]], ["E1.mkv", "E2.mkv", "E10.mkv"])
        self.assertTrue(all(item.get("group_name") for item in batch["items"]))
        self.assertTrue(
            wait_until(lambda: self.httpd.jobs.batch_view(batch["id"])["status"] == "done")
        )
        first_job = self.httpd.jobs.get(batch["items"][0]["id"])
        self.assertIsNone(first_job.options["subtitle"])
        self.assertIsNone(first_job.options["audio"])

        status, data = self.request("GET", f"/api/batches/{batch['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(data["batch"]["counts"]["done"], 3)
        status, data = self.request("GET", "/api/batches")
        self.assertEqual(status, 200)
        self.assertEqual(data["batches"][0]["id"], batch["id"])
        self.assertNotIn("items", data["batches"][0])

    def test_append_to_active_batch_endpoint(self):
        self.httpd.jobs.shutdown()
        manager = SimJobManager(hold_first=True)
        self.httpd.jobs = manager
        (self.root / "E3.mkv").write_bytes(b"x")
        status, data = self.request(
            "POST",
            "/api/batches",
            {
                "videos": [str(self.root / name) for name in ("E1.mkv", "E2.mkv")],
                "mode": "asr",
                "refresh_asr": True,
            },
        )
        self.assertEqual(status, 201)
        batch_id = data["batch"]["id"]
        try:
            self.assertTrue(manager.first_started.wait(2))
            status, data = self.request(
                "POST",
                f"/api/batches/{batch_id}/append",
                {"videos": [str(self.root / "E3.mkv"), str(self.root / "E1.mkv")]},
            )
            self.assertEqual(status, 200)
            self.assertEqual(data["added"], 1)
            self.assertEqual(data["duplicates"], 1)
            self.assertEqual(
                [item["video_name"] for item in data["batch"]["items"]],
                ["E1.mkv", "E2.mkv", "E3.mkv"],
            )
            self.assertEqual(data["batch"]["counts"]["total"], 3)
        finally:
            manager.release.set()
        self.assertTrue(wait_until(lambda: manager.batch_view(batch_id)["status"] == "done"))
        self.assertEqual(manager.batch_view(batch_id)["counts"]["done"], 3)
        status, _ = self.request(
            "POST", f"/api/batches/{batch_id}/append", {"videos": [str(self.root / "E3.mkv")]}
        )
        self.assertEqual(status, 409)

    def test_batch_validation(self):
        outside = Path(tempfile.gettempdir()) / "sublens_outside_test.mkv"
        outside.write_bytes(b"x")
        try:
            status, data = self.request("POST", "/api/batches", {"videos": []})
            self.assertEqual(status, 400)
            self.assertIn("error", data)
            status, _ = self.request("POST", "/api/batches", {"videos": [str(self.root / "missing.mkv")]})
            self.assertEqual(status, 400)
            status, _ = self.request("POST", "/api/batches", {"videos": [str(outside)]})
            self.assertEqual(status, 403)
        finally:
            outside.unlink(missing_ok=True)

    def test_directory_browse_endpoint(self):
        (self.root / "动漫" / "日本番剧").mkdir(parents=True)
        (self.root / "sample").mkdir()
        status, data = self.request("GET", "/api/dirs")
        self.assertEqual(status, 200)
        self.assertIn(str(self.root), [str(Path(path).resolve()) for path in data["roots"]])
        self.assertIsInstance(data["drives"], list)

        status, data = self.request(
            "GET", "/api/dirs?path=" + quote(str(self.root), safe="")
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["path"], str(self.root))
        self.assertEqual([item["name"] for item in data["dirs"]], ["动漫"])
        self.assertEqual(data["parent"], str(self.root.parent))

        status, data = self.request("GET", "/api/dirs?path=" + quote(str(self.root / "missing")))
        self.assertEqual(status, 404)
        self.assertIn("error", data)

    def test_config_advertises_cloud_and_mux_support(self):
        status, data = self.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(data["google_cloud_supported"])
        self.assertTrue(data["mux_supported"])
        self.assertTrue(data["append_batch_supported"])
        self.assertTrue(data["baidu_supported"])
        self.assertEqual(data["baidu_monthly_limit_default"], 1_000_000)
        self.assertTrue(data["reuse_existing_subs_supported"])
        self.assertTrue(data["local_auto_supported"])
        self.assertTrue(data["deepseek_supported"])

    def test_mux_only_endpoint_with_fake_ffmpeg_layer(self):
        video = self.root / "E1.mkv"
        subtitle = self.root / "E1.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
        output = self.root / "E1.mux.mkv"
        output.write_bytes(b"old-output")
        status, data = self.request("POST", "/api/mux", {"video": str(video), "subtitle": str(subtitle)})
        self.assertEqual(status, 409)
        self.assertIn("输出文件已存在", data["error"])

        calls = []

        def fake_mux(v, s, out_path, **kwargs):
            calls.append((v, s, Path(out_path), kwargs))
            Path(out_path).write_bytes(b"fake-mkv-data")
            return Path(out_path)

        with mock.patch.object(web_server.media, "probe", return_value=mock.Mock()), \
                mock.patch.object(web_server.media, "mux_subtitle", side_effect=fake_mux):
            status, data = self.request(
                "POST",
                "/api/mux",
                {"video": str(video), "subtitle": str(subtitle), "force": True},
            )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["output"], str(output))
        self.assertEqual(data["output_name"], "E1.mux.mkv")
        self.assertEqual(data["output_size"], len(b"fake-mkv-data"))
        self.assertEqual(output.read_bytes(), b"fake-mkv-data")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2].name, ".E1.mux.muxing.mkv")
        self.assertEqual(calls[0][3]["title"], "外挂字幕")
        self.assertEqual(calls[0][3]["language"], "chi")
        self.assertFalse(calls[0][2].exists())

        bad = self.root / "E1.txt"
        bad.write_text("x", encoding="utf-8")
        status, data = self.request("POST", "/api/mux", {"video": str(video), "subtitle": str(bad)})
        self.assertEqual(status, 400)
        self.assertIn("仅支持", data["error"])

    def test_cancel_and_retry_endpoints(self):
        self.httpd.jobs.shutdown()
        self.httpd.jobs = SimJobManager(fail_names={"E2.mkv"})
        paths = [str(self.root / name) for name in ("E1.mkv", "E2.mkv", "E10.mkv")]
        status, data = self.request("POST", "/api/batches", {"videos": paths})
        self.assertEqual(status, 201)
        batch_id = data["batch"]["id"]
        self.assertTrue(
            wait_until(lambda: self.httpd.jobs.batch_view(batch_id)["status"] == "partial")
        )
        self.httpd.jobs.fail_names.clear()
        status, data = self.request("POST", f"/api/batches/{batch_id}/retry", {})
        self.assertEqual(status, 201)
        retry_id = data["batch"]["id"]
        self.assertEqual(data["batch"]["counts"]["total"], 1)
        self.assertTrue(
            wait_until(lambda: self.httpd.jobs.batch_view(retry_id)["status"] == "done")
        )

        manager = SimJobManager(hold_first=True)
        self.httpd.jobs.shutdown()
        self.httpd.jobs = manager
        status, data = self.request("POST", "/api/batches", {"videos": paths})
        self.assertEqual(status, 201)
        cancel_id = data["batch"]["id"]
        self.assertTrue(manager.first_started.wait(2))
        status, data = self.request("POST", f"/api/batches/{cancel_id}/cancel", {})
        self.assertEqual(status, 200)
        self.assertEqual(data["batch"]["counts"]["cancelled"], 2)
        manager.release.set()
        self.assertTrue(
            wait_until(lambda: manager.batch_view(cancel_id)["status"] == "cancelled")
        )


if __name__ == "__main__":
    unittest.main()
