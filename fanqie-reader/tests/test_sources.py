import tempfile
import unittest
from unittest.mock import patch

from fanqie_reader.models import Book, SourceBook
from fanqie_reader.sources import SourceManager, score_match, _decode_html
from fanqie_reader.storage import StorageManager


class TestSourcesEngine(unittest.TestCase):
    def test_builtin_rules_loaded(self):
        mgr = SourceManager()
        self.assertGreaterEqual(len(mgr.rules), 10)
        self.assertIsNotNone(mgr.get_rule_by_name("香书小说"))
        ixdzs = mgr.get_rule_by_name("爱下电子书")
        self.assertIsNotNone(ixdzs)
        self.assertEqual(ixdzs.get("httpClient"), "curl")

    def test_decode_html_gbk_and_utf8(self):
        gbk_bytes = "<html><meta charset='gbk'><body>测试中文</body></html>".encode("gbk")
        self.assertIn("测试中文", _decode_html(gbk_bytes))
        utf8_bytes = "<html><body>UTF8中文</body></html>".encode("utf-8")
        self.assertIn("UTF8中文", _decode_html(utf8_bytes, "text/html; charset=utf-8"))

    def test_score_match_prioritizes_same_title_and_author(self):
        exact = SourceBook("A", "", "http://a", "剑来", "烽火戏诸侯")
        same_title = SourceBook("B", "", "http://b", "剑来", "其他人")
        partial = SourceBook("C", "", "http://c", "剑来外传", "烽火戏诸侯")

        self.assertGreater(
            score_match(exact, "剑来", "烽火戏诸侯"),
            score_match(same_title, "剑来", "烽火戏诸侯"),
        )
        self.assertGreater(
            score_match(same_title, "剑来", "烽火戏诸侯"),
            score_match(partial, "剑来", "烽火戏诸侯"),
        )

    def test_fetch_toc_and_chapter_cleaning(self):
        rule = {
            "name": "测试源",
            "url": "https://example.com/",
            "toc": {"item": "#list > dl > dd > a"},
            "chapter": {
                "title": "h1",
                "content": "#content",
                "paragraphTagClosed": False,
                "filterTag": "script, .ad",
                "filterTxt": r"广告：[^\n]+",
            },
        }
        toc_html = """
        <div id="list"><dl>
          <dd><a href="/book/1/1.html">第一章 初入</a></dd>
          <dd><a href="/book/1/2.html">第二章 进阶</a></dd>
        </dl></div>
        """
        ch_html = """
        <html><body>
          <h1>第一章 初入</h1>
          <div id="content">
            <div class="ad">弹窗广告</div>
            <script>alert(1)</script>
            第一段正文。<br><br>
            广告：请记住本站域名<br>
            第二段正文。
          </div>
        </body></html>
        """
        mgr = SourceManager()
        with patch.object(mgr, "_http_get", return_value=(toc_html, "https://example.com/book/1/")):
            chapters = mgr.fetch_toc(rule, "https://example.com/book/1/")
        self.assertEqual(len(chapters), 2)
        self.assertEqual(chapters[0].source_url, "https://example.com/book/1/1.html")

        with patch.object(mgr, "_http_get", return_value=(ch_html, "https://example.com/book/1/1.html")):
            title, content = mgr.fetch_chapter_content(rule, "https://example.com/book/1/1.html")
        self.assertEqual(title, "第一章 初入")
        self.assertEqual(content, "第一段正文。\n第二段正文。")

    def test_download_book_splits_chapters_and_clears_old_cache_on_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b1", "测试书", author="作者")
            storage.save_chapter_cache("b1", "stale_ch", "旧章节", "旧内容")

            mgr = SourceManager()
            sb = SourceBook("香书小说", "http://www.ibiqugu.net/", "http://www.ibiqugu.net/1/", "测试书", "作者")
            fake_chapters = [
                type("Ch", (), {"item_id": "ch_00000", "title": "第一章", "index": 0, "source_url": "http://u/1", "to_dict": lambda self: {"item_id": "ch_00000", "title": "第一章", "volume_name": "", "index": 0, "source_url": "http://u/1"}})(),
                type("Ch", (), {"item_id": "ch_00001", "title": "第二章", "index": 1, "source_url": "http://u/2", "to_dict": lambda self: {"item_id": "ch_00001", "title": "第二章", "volume_name": "", "index": 1, "source_url": "http://u/2"}})(),
            ]
            with patch.object(mgr, "fetch_toc", return_value=fake_chapters), patch.object(
                mgr, "fetch_chapter_content", side_effect=[("第一章", "正文1"), ("第二章", "正文2")]
            ):
                mgr.download_book(sb, storage, book)

            self.assertIsNone(storage.get_chapter_cache("b1", "stale_ch"))
            self.assertEqual(storage.get_chapter_cache("b1", "ch_00000"), ("第一章", "正文1"))
            self.assertEqual(storage.get_chapter_cache("b1", "ch_00001"), ("第二章", "正文2"))
            self.assertTrue(storage.is_book_downloaded("b1"))

    def test_start_download_and_cancel_all_downloads(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b2", "后台书", author="作者")
            sb = SourceBook("香书小说", "http://www.ibiqugu.net/", "http://www.ibiqugu.net/2/", "后台书", "作者")
            mgr = SourceManager()

            gate = threading.Event()
            fake_chapters = [
                type("Ch", (), {"item_id": f"ch_{i:05d}", "title": f"第{i}章", "index": i, "source_url": f"http://u/{i}", "to_dict": lambda self, i=i: {"item_id": f"ch_{i:05d}", "title": f"第{i}章", "volume_name": "", "index": i, "source_url": f"http://u/{i}"}})()
                for i in range(4)
            ]

            def slow_fetch(_rule, _url):
                gate.wait(timeout=2.0)
                return "章节", "正文"

            with patch.object(mgr, "fetch_toc", return_value=fake_chapters), patch.object(
                mgr, "fetch_chapter_content", side_effect=slow_fetch
            ):
                task = mgr.start_download(sb, storage, book, max_workers=1)
                deadline = time.monotonic() + 1.0
                while task.status == "fetching_toc" and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(mgr.get_download_task("b2"), task)
                mgr.cancel_all_downloads()
                gate.set()
                self.assertTrue(task.done_event.wait(timeout=2.0))
                self.assertEqual(task.status, "cancelled")

    def test_post_toc_with_curl_rule(self):
        mgr = SourceManager()
        rule = mgr.get_rule_by_name("爱下电子书")
        self.assertIsNotNone(rule)
        toc_fragment = (
            '<li><a href="/read/479043/p1.html">第1章 大唐</a></li>'
            '<li><a href="/read/479043/p2.html">第2章 摊牌</a></li>'
        )
        with patch.object(
            mgr, "_http_post", return_value=(toc_fragment, "https://ixdzs8.com/novel/html")
        ) as mock_post:
            chapters = mgr.fetch_toc(rule, "https://ixdzs8.com/read/479043/")

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(mock_post.call_args[0][0], "https://ixdzs8.com/novel/html")
        self.assertEqual(mock_post.call_args[0][1], {"bid": "479043"})
        self.assertTrue(kwargs.get("use_curl"))
        self.assertEqual(len(chapters), 2)
        self.assertEqual(chapters[0].title, "第1章 大唐")
        self.assertEqual(chapters[0].source_url, "https://ixdzs8.com/read/479043/p1.html")

    def test_http_get_403_falls_back_to_curl(self):
        import urllib.error

        mgr = SourceManager(retries=1)
        err_403 = urllib.error.HTTPError(
            "https://ixdzs8.com/read/479043/", 403, "Forbidden", {}, None
        )
        with patch("urllib.request.urlopen", side_effect=err_403), patch(
            "shutil.which", return_value="/usr/bin/curl"
        ), patch.object(
            mgr, "_curl_request", return_value=("<html>ok</html>", "https://ixdzs8.com/read/479043/")
        ) as mock_curl:
            html, final_url = mgr._http_get("https://ixdzs8.com/read/479043/")

        self.assertEqual(html, "<html>ok</html>")
        self.assertEqual(final_url, "https://ixdzs8.com/read/479043/")
        mock_curl.assert_called_once()

    def test_cancel_download_terminates_active_curl_process(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b_curl", "Curl测试", author="作者")
            sb = SourceBook("爱下电子书", "https://ixdzs8.com/", "https://ixdzs8.com/read/1/", "Curl测试", "作者")
            mgr = SourceManager()

            started = threading.Event()
            terminated = threading.Event()

            class FakePopen:
                def __init__(self, *_args, **_kwargs):
                    self.returncode = 0
                    started.set()

                def terminate(self):
                    terminated.set()

                def kill(self):
                    terminated.set()

                def communicate(self, timeout=None):
                    terminated.wait(timeout=2.0)
                    return b"", b"terminated"

            with patch("shutil.which", return_value="/usr/bin/curl"), patch(
                "subprocess.Popen", side_effect=FakePopen
            ):
                task = mgr.start_download(sb, storage, book)
                self.assertTrue(started.wait(timeout=1.0))
                mgr.cancel_download("b_curl")
                self.assertTrue(terminated.is_set())
                self.assertTrue(task.done_event.wait(timeout=1.0))
                self.assertEqual(task.status, "cancelled")

    def test_search_all_returns_empty_when_cancelled(self):
        import threading

        mgr = SourceManager()
        ev = threading.Event()
        ev.set()
        hits = mgr.search_all("剑来", cancel_event=ev)
        self.assertEqual(hits, [])

    def test_cancel_all_marks_inactive_and_prevents_stale_shelf_write(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b_race", "竞态测试书", author="作者")
            sb = SourceBook("香书小说", "http://www.ibiqugu.net/", "http://www.ibiqugu.net/9/", "竞态测试书", "作者")
            mgr = SourceManager()
            toc_entered = threading.Event()
            release_toc = threading.Event()
            fake_chapters = [
                type("Ch", (), {"item_id": "ch_00000", "title": "第一章", "index": 0, "source_url": "http://u/0", "to_dict": lambda self: {"item_id": "ch_00000", "title": "第一章", "volume_name": "", "index": 0, "source_url": "http://u/0"}})()
            ]

            def slow_toc(_rule, _url):
                toc_entered.set()
                release_toc.wait(timeout=2.0)
                return fake_chapters

            with patch.object(mgr, "fetch_toc", side_effect=slow_toc):
                task = mgr.start_download(sb, storage, book)
                self.assertTrue(toc_entered.wait(timeout=1.0))
                mgr.cancel_all_downloads()
                self.assertFalse(task.is_active)
                self.assertFalse(mgr.has_active_downloads())
                self.assertEqual(task.status, "cancelled")
                release_toc.set()
                self.assertTrue(task.done_event.wait(timeout=1.0))
                self.assertFalse(storage.is_in_shelf("b_race"))

    def test_search_all_streams_on_results_with_scores_before_slow_source_finishes(self):
        import threading
        import time

        mgr = SourceManager()
        mgr.rules = [
            {"name": "快源", "url": "https://fast.example", "search": {"url": "https://fast.example?q=%s"}},
            {"name": "慢源", "url": "https://slow.example", "search": {"url": "https://slow.example?q=%s"}},
        ]
        fast_arrived = threading.Event()
        release_slow = threading.Event()
        streamed = []

        def fake_search_source(rule, _keyword, _cancel_event=None):
            if rule["name"] == "快源":
                return [SourceBook("快源", "", "https://fast.example/1", "剑来", "烽火戏诸侯")]
            release_slow.wait(timeout=2.0)
            return [SourceBook("慢源", "", "https://slow.example/2", "剑来外传", "他人")]

        def on_results(hits, done, total, src_name):
            streamed.append((src_name, done, total, [(h.title, h.match_score) for h in hits]))
            if src_name == "快源":
                fast_arrived.set()

        holder = {}

        def run_search():
            holder["hits"] = mgr.search_all("剑来", on_results=on_results, max_workers=2)

        with patch.object(mgr, "search_source", side_effect=fake_search_source):
            t = threading.Thread(target=run_search, daemon=True)
            t.start()
            self.assertTrue(fast_arrived.wait(timeout=1.0))
            self.assertEqual(len(streamed), 1)
            self.assertEqual(streamed[0][0], "快源")
            self.assertEqual(streamed[0][3][0][0], "剑来")
            self.assertGreater(streamed[0][3][0][1], 0)
            release_slow.set()
            t.join(timeout=2.0)

        self.assertEqual(len(streamed), 2)
        self.assertEqual(len(holder["hits"]), 2)
        self.assertEqual(holder["hits"][0].source_name, "快源")

    def test_start_download_sets_first_chapter_event_before_completion_and_prioritizes_index(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b_stream", "流式测试书", author="作者")
            sb = SourceBook("香书小说", "http://www.ibiqugu.net/", "http://www.ibiqugu.net/10/", "流式测试书", "作者")
            mgr = SourceManager()

            release_rest = threading.Event()
            fetch_order = []
            progress_events = []
            fake_chapters = [
                type("Ch", (), {
                    "item_id": f"ch_{i:05d}",
                    "title": f"第{i + 1}章",
                    "index": i,
                    "source_url": f"http://u/{i}",
                    "to_dict": lambda self, i=i: {
                        "item_id": f"ch_{i:05d}",
                        "title": f"第{i + 1}章",
                        "volume_name": "",
                        "index": i,
                        "source_url": f"http://u/{i}",
                    },
                })()
                for i in range(4)
            ]

            def fake_fetch(_rule, url):
                fetch_order.append(url)
                if url == "http://u/2":
                    return "第3章", "优先章节正文"
                release_rest.wait(timeout=2.0)
                return f"章{url}", f"正文{url}"

            orig_download_book = mgr.download_book

            def spy_download_book(*args, **kwargs):
                orig_cb = kwargs.get("progress_cb")

                def wrap_cb(done, total, ch_title, failed):
                    progress_events.append((done, total))
                    if orig_cb:
                        orig_cb(done, total, ch_title, failed)

                kwargs["progress_cb"] = wrap_cb
                return orig_download_book(*args, **kwargs)

            with patch.object(mgr, "fetch_toc", return_value=fake_chapters), patch.object(
                mgr, "fetch_chapter_content", side_effect=fake_fetch
            ), patch.object(mgr, "download_book", side_effect=spy_download_book):
                task = mgr.start_download(sb, storage, book, max_workers=1, priority_index=2)
                self.assertTrue(task.first_chapter_event.wait(timeout=1.5))
                self.assertFalse(task.done_event.is_set())
                self.assertEqual(fetch_order[0], "http://u/2")
                self.assertEqual(storage.get_chapter_cache("b_stream", "ch_00002"), ("第3章", "优先章节正文"))
                self.assertTrue(storage.is_book_downloaded("b_stream"))
                self.assertEqual(task.done, 1)
                self.assertEqual(task.total, 4)
                release_rest.set()
                self.assertTrue(task.done_event.wait(timeout=2.0))
                self.assertEqual(task.status, "done")
                self.assertEqual(progress_events, [(0, 4), (1, 4), (2, 4), (3, 4), (4, 4)])

    def test_start_download_cancels_previous_task_when_switching_source(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b_sw", "换源书", author="作者")
            sb1 = SourceBook("香书小说", "http://a/", "http://a/1/", "换源书", "作者")
            sb2 = SourceBook("书海阁小说网", "http://b/", "http://b/2/", "换源书", "作者")
            mgr = SourceManager()

            gate1 = threading.Event()
            entered1 = threading.Event()

            def fake_toc(rule, _url):
                if rule["name"] == "香书小说":
                    entered1.set()
                    gate1.wait(timeout=2.0)
                    return []
                return [
                    type("Ch", (), {
                        "item_id": "ch_00000",
                        "title": "第一章",
                        "index": 0,
                        "source_url": "http://b/ch1",
                        "to_dict": lambda self: {
                            "item_id": "ch_00000",
                            "title": "第一章",
                            "volume_name": "",
                            "index": 0,
                            "source_url": "http://b/ch1",
                        },
                    })()
                ]

            with patch.object(mgr, "fetch_toc", side_effect=fake_toc), patch.object(
                mgr, "fetch_chapter_content", return_value=("第一章", "新源正文")
            ):
                t1 = mgr.start_download(sb1, storage, book)
                self.assertTrue(entered1.wait(timeout=1.0))
                t2 = mgr.start_download(sb2, storage, book)
                self.assertIsNot(t1, t2)
                self.assertEqual(t1.status, "cancelled")
                self.assertTrue(t1.cancel_event.is_set())
                self.assertTrue(t2.done_event.wait(timeout=2.0))
                self.assertEqual(t2.status, "done")
                gate1.set()

    def test_first_chapter_event_waits_for_target_chapter_under_concurrent_out_of_order_finish(self):
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b_ooo", "乱序测试书", author="作者")
            sb = SourceBook("香书小说", "http://www.ibiqugu.net/", "http://www.ibiqugu.net/11/", "乱序测试书", "作者")
            mgr = SourceManager()

            non_target_done = threading.Event()
            release_target = threading.Event()
            fake_chapters = [
                type("Ch", (), {
                    "item_id": f"ch_{i:05d}",
                    "title": f"第{i + 1}章",
                    "index": i,
                    "source_url": f"http://u/{i}",
                    "to_dict": lambda self, i=i: {
                        "item_id": f"ch_{i:05d}",
                        "title": f"第{i + 1}章",
                        "volume_name": "",
                        "index": i,
                        "source_url": f"http://u/{i}",
                    },
                })()
                for i in range(3)
            ]

            def fake_fetch(_rule, url):
                if url == "http://u/1":
                    # 目标章稍后才完成
                    release_target.wait(timeout=2.0)
                    return "第2章", "目标正文"
                return f"章{url}", f"非目标正文{url}"

            orig_save = storage.save_chapter_cache

            def spy_save(book_id, item_id, title, content):
                orig_save(book_id, item_id, title, content)
                if item_id != "ch_00001":
                    non_target_done.set()

            with patch.object(mgr, "fetch_toc", return_value=fake_chapters), patch.object(
                mgr, "fetch_chapter_content", side_effect=fake_fetch
            ), patch.object(storage, "save_chapter_cache", side_effect=spy_save):
                task = mgr.start_download(sb, storage, book, max_workers=3, priority_index=1)
                self.assertTrue(non_target_done.wait(timeout=1.5))
                # 非目标章先落盘时不应提前触发 first_chapter_event
                self.assertFalse(task.first_chapter_event.wait(timeout=0.05))
                release_target.set()
                self.assertTrue(task.first_chapter_event.wait(timeout=1.5))
                self.assertEqual(storage.get_chapter_cache("b_ooo", "ch_00001"), ("第2章", "目标正文"))
                self.assertTrue(task.done_event.wait(timeout=2.0))
                self.assertEqual(task.status, "done")

    def test_download_book_all_chapters_failed_sets_error_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = StorageManager(tmp)
            book = Book("b_fail", "全败书", author="作者")
            sb = SourceBook("香书小说", "http://www.ibiqugu.net/", "http://www.ibiqugu.net/12/", "全败书", "作者")
            mgr = SourceManager()
            fake_chapters = [
                type("Ch", (), {
                    "item_id": "ch_00000",
                    "title": "第一章",
                    "index": 0,
                    "source_url": "http://u/0",
                    "to_dict": lambda self: {
                        "item_id": "ch_00000",
                        "title": "第一章",
                        "volume_name": "",
                        "index": 0,
                        "source_url": "http://u/0",
                    },
                })()
            ]
            with patch.object(mgr, "fetch_toc", return_value=fake_chapters), patch.object(
                mgr, "fetch_chapter_content", return_value=("第一章", "   ")
            ):
                task = mgr.start_download(sb, storage, book)
                self.assertTrue(task.done_event.wait(timeout=2.0))
                self.assertEqual(task.status, "error")
                self.assertIn("全部章节下载失败", task.error)
                self.assertFalse(task.first_chapter_event.is_set())


if __name__ == "__main__":
    unittest.main()
