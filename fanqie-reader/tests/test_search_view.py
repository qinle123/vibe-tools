import unittest
import tempfile
import shutil
from unittest.mock import MagicMock

from fanqie_reader.models import Book, Chapter, SourceBook, make_local_book_id
from fanqie_reader.storage import StorageManager
from fanqie_reader.ui.search_view import SearchView
from fanqie_reader.ui.terminal import (
    KEY_UP, KEY_DOWN, KEY_ENTER, KEY_ESC, KEY_TAB
)


class MockTerminal:
    def __init__(self, key_sequence):
        self.keys = list(key_sequence)
        self.output = []

    def get_size(self):
        return 80, 24

    def write(self, s: str):
        self.output.append(s)

    def flush(self):
        pass

    def move_cursor(self, col: int, row: int):
        pass

    def show_cursor(self):
        pass

    def hide_cursor(self):
        pass

    def read_key(self, timeout=None, *, text_input=False):
        if self.keys:
            return self.keys.pop(0)
        return KEY_ESC


class TestSearchView(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.storage = StorageManager(base_dir=self.test_dir)
        self.mock_source = MagicMock()
        self.mock_source.rules = [{"name": "香书小说"}]
        self.mock_source.search_all.return_value = [
            SourceBook(
                source_name="香书小说",
                source_base_url="http://www.ibiqugu.net/",
                book_url="http://www.ibiqugu.net/1/1/",
                title="剑来",
                author="烽火戏诸侯",
                category="仙侠",
            ),
            SourceBook(
                source_name="书海阁小说网",
                source_base_url="https://www.shuhaige.net/",
                book_url="https://www.shuhaige.net/2/",
                title="雪中悍刀行",
                author="烽火戏诸侯",
                category="武侠",
            ),
        ]

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_input_text_not_intercepted_by_vim_keys(self):
        keys = ['j', 'i', 'a', 'n', KEY_ENTER, KEY_ESC]
        mock_term = MockTerminal(keys)

        view = SearchView(mock_term, self.mock_source, self.storage)
        chosen = view.run()

        self.assertIsNone(chosen)
        self.assertEqual(view.query, "jian")
        self.mock_source.search_all.assert_called_once()

    def test_arrows_select_results_and_tab_returns_to_input(self):
        keys = [
            'x', KEY_ENTER,     # 搜索 'x' (有结果后自动聚焦到 list)
            KEY_DOWN,           # 下移到第 1 项
            KEY_UP,             # 上移回到第 0 项
            'j', 'k',           # 列表态下 Vim 导航
            'a',                # 列表快捷键：加入书架
            KEY_TAB, 'j', 'k',  # 返回输入框后 j/k 为普通文本
            KEY_ESC
        ]
        mock_term = MockTerminal(keys)
        view = SearchView(mock_term, self.mock_source, self.storage)
        chosen = view.run()

        self.assertIsNone(chosen)
        self.assertEqual(view.focus, "input")
        self.assertEqual(view.query, "xjk")
        self.assertTrue(self.storage.is_in_shelf(make_local_book_id("剑来", "烽火戏诸侯")))

    def test_open_book_from_list_enter_downloads_and_returns_book(self):
        from fanqie_reader.sources import DownloadTask

        def fake_start(_sb, storage, book):
            ch = Chapter("ch_00000", "第一章", index=0)
            storage.save_chapters_meta(book.book_id, [ch])
            storage.save_chapter_cache(book.book_id, ch.item_id, ch.title, "正文内容")
            storage.add_to_shelf(book)
            task = DownloadTask(book_id=book.book_id, source_name="香书小说", status="done", done=1, total=1, chapters=[ch])
            task.done_event.set()
            return task

        self.mock_source.start_download.side_effect = fake_start
        keys = [
            'j', 'i', 'a', 'n', KEY_ENTER,
            KEY_ENTER
        ]
        mock_term = MockTerminal(keys)
        view = SearchView(mock_term, self.mock_source, self.storage)
        chosen = view.run()

        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.title, "剑来")
        self.assertTrue(self.storage.is_book_downloaded(chosen.book_id))

    def test_esc_during_download_cancels_task_and_cleans_unadded_book(self):
        from fanqie_reader.sources import DownloadTask

        task = DownloadTask(book_id=make_local_book_id("剑来", "烽火戏诸侯"), source_name="香书小说", status="downloading", done=3, total=10)
        self.mock_source.start_download.return_value = task
        self.mock_source.cancel_download.side_effect = lambda _bid: task.cancel_event.set()

        keys = ['j', 'i', 'a', 'n', KEY_ENTER, KEY_ENTER, KEY_ESC]
        mock_term = MockTerminal(keys)
        view = SearchView(mock_term, self.mock_source, self.storage)
        chosen = view.run()

        self.assertIsNone(chosen)
        self.mock_source.cancel_download.assert_called_once_with(task.book_id)
        self.assertTrue(task.cancel_event.is_set())
        self.assertFalse(self.storage.is_in_shelf(task.book_id))

    def test_esc_during_download_view_cancels_task_and_exits_view(self):
        from fanqie_reader.sources import DownloadTask
        from fanqie_reader.ui.download_view import DownloadView

        book = Book("101", "剑来", "烽火戏诸侯")
        task = DownloadTask(book_id="101", source_name="香书小说", status="downloading", done=2, total=10)
        self.mock_source.start_download.return_value = task
        self.mock_source.cancel_download.side_effect = lambda _bid: task.cancel_event.set()

        mock_term = MockTerminal([KEY_ENTER, KEY_ESC])
        dv = DownloadView(mock_term, self.mock_source, self.storage, book)
        res = dv.run()

        self.assertIsNone(res)
        self.mock_source.cancel_download.assert_called_once_with("101")
        self.assertTrue(task.cancel_event.is_set())

    def test_download_view_cancel_refresh_clears_status_and_exits_when_empty(self):
        import threading
        from fanqie_reader.ui.download_view import DownloadView

        book = Book("101", "剑来", "烽火戏诸侯")
        calls = {"n": 0}
        entered = threading.Event()
        release = threading.Event()

        def fake_search_all(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return []
            entered.set()
            release.wait(timeout=1.0)
            return []

        self.mock_source.search_all.side_effect = fake_search_all

        class ThreadedTerm(MockTerminal):
            def read_key(self, timeout=None, *, text_input=False):
                if self.keys:
                    return self.keys.pop(0)
                return None

        # 首次空结果 -> 按 r 刷新并在检索中被 Esc 取消 -> 应退出 DownloadView 且 status_msg 不残留检索中
        dv = DownloadView(ThreadedTerm(["r", KEY_ESC]), self.mock_source, self.storage, book)
        res = dv.run()
        release.set()
        self.assertIsNone(res)
        self.assertEqual(dv.status_msg, "已取消搜索")

    def test_all_views_fit_narrow_terminal_without_wrapping_or_stale_rows(self):
        import re
        from fanqie_reader.ui.download_view import DownloadView
        from fanqie_reader.ui.shelf_view import ShelfView
        from fanqie_reader.ui.toc_view import TOCView
        from fanqie_reader.text_engine import str_visual_width

        cols, rows = 66, 22

        class NarrowTerm(MockTerminal):
            def get_size(self):
                return cols, rows

        def assert_frame_clean(frame: str, name: str):
            self.assertTrue(frame.endswith("\033[J"), f"{name} missing \\033[J")
            lines = frame.split("\n")
            self.assertEqual(len(lines), rows, f"{name} row count mismatch: {len(lines)} != {rows}")
            for idx, line in enumerate(lines):
                plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line)
                self.assertLessEqual(
                    str_visual_width(plain),
                    cols - 1,
                    f"{name} line {idx + 1} overflowed: {plain!r}",
                )

        sv = SearchView(NarrowTerm([]), self.mock_source, self.storage)
        sv.render()
        assert_frame_clean(sv.term.output[-1], "SearchView")

        dv = DownloadView(NarrowTerm([]), self.mock_source, self.storage, Book("101", "诡舍", "作者"))
        dv.render()
        assert_frame_clean(dv.term.output[-1], "DownloadView")

        shv = ShelfView(NarrowTerm([]), MagicMock(), self.storage, MagicMock())
        shv.render()
        assert_frame_clean(shv.term.output[-1], "ShelfView")

        tv = TOCView(NarrowTerm([]), [Chapter("c1", "第一章 测试标题")], 0)
        tv.render()
        assert_frame_clean(tv.term.output[-1], "TOCView")


if __name__ == "__main__":
    unittest.main()
