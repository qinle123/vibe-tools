import contextlib
import io
import tempfile
import unittest

from fanqie_reader.api import FanqieAPI
from fanqie_reader.cli import headless_sync
from fanqie_reader.models import Book, Chapter
from fanqie_reader.storage import StorageManager
from fanqie_reader.sync import sync_bookshelf, upload_item_progress


class FakeAuth:
    def is_logged_in(self):
        return True

    def get_display_name(self):
        return "test"

    def get_cookie_header(self):
        return "session=test"


class FakeAPI:
    def get_cloud_bookshelf(self, _cookie):
        return [
            {"book_id": "new", "last_operate_time": 300},
            {"book_id": "new", "last_operate_time": 320},
        ]

    def get_cloud_progress(self, _cookie):
        return [{
            "book_id": "existing",
            "item_id": "chapter-1031",
            "index": "0",
            "read_timestamp": "200",
        }]

    def get_book_info(self, book_id):
        return Book(book_id=book_id, title="新书", updated_at=999)


class TestSyncWorkflow(unittest.TestCase):
    def test_sync_keeps_cloud_shelf_order_and_uses_chapter_id_for_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = StorageManager(directory)
            old = storage.add_to_shelf(Book("existing", "旧书", updated_at=100))
            old.last_read_time = 500
            storage.save_shelf([old])
            chapters = [Chapter(f"chapter-{i}", f"第{i}章", index=i - 1) for i in range(1, 1032)]
            storage.save_chapters_meta("existing", chapters)

            with contextlib.redirect_stdout(io.StringIO()):
                headless_sync(FakeAPI(), storage, FakeAuth())

            shelf = storage.load_shelf()
            new = next(item for item in shelf if item.book.book_id == "new")
            resumed = next(item for item in shelf if item.book.book_id == "existing")
            self.assertEqual(new.added_at, 320)
            self.assertEqual(resumed.last_chapter_index, 1030)
            self.assertEqual(resumed.last_chapter_id, "chapter-1031")
            self.assertEqual(resumed.last_read_time, 200)

    def test_phone_order_uses_latest_duplicate_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = StorageManager(directory)
            storage.add_to_shelf(Book("a", "较早", updated_at=100))
            storage.add_to_shelf(Book("b", "较新", updated_at=200))
            storage.apply_cloud_shelf_order([
                {"book_id": "a", "last_operate_time": 300},
                {"book_id": "b", "last_operate_time": 400},
                {"book_id": "a", "last_operate_time": 500},
            ])
            self.assertEqual([item.book.book_id for item in storage.load_shelf()], ["a", "b"])

    def test_phone_order_is_newest_first(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = StorageManager(directory)
            storage.add_to_shelf(Book("old", "旧书", updated_at=10))
            storage.add_to_shelf(Book("new", "新书", updated_at=20))
            storage.apply_cloud_shelf_order([
                {"book_id": "old", "last_operate_time": 100},
                {"book_id": "new", "last_operate_time": 200},
            ])
            self.assertEqual([item.book.book_id for item in storage.load_shelf()], ["new", "old"])

    def test_newly_added_cloud_book_ranks_above_older_read_book(self):
        with tempfile.TemporaryDirectory() as directory:
            storage = StorageManager(directory)
            old_read = storage.add_to_shelf(Book("old", "旧书", updated_at=100), added_at=100)
            old_read.last_read_time = 200
            storage.save_shelf([old_read])

            storage.add_to_shelf(Book("brand_new", "手机新加", updated_at=500), added_at=500, in_cloud_shelf=True)
            shelf = storage.load_shelf()
            self.assertEqual([item.book.book_id for item in shelf], ["brand_new", "old"])

    def test_sync_does_not_upload_progress_and_preserves_newer_local_progress(self):
        uploaded = []

        class NoUploadAPI:
            def get_cloud_bookshelf(self, _cookie):
                return [{"book_id": "cloud_1", "last_operate_time": 100}]

            def get_cloud_progress(self, _cookie):
                return [{"book_id": "cloud_1", "item_id": "9001", "index": "0", "read_timestamp": "200"}]

            def get_book_info(self, book_id):
                return Book(book_id=book_id, title="云端书")

            def resolve_official_chapter(self, book_id, chapter_index, chapter_title="", current_item_id=""):
                return ("9005", 4)

            def update_cloud_progress(self, cookie_header, book_id, item_id, chapter_index=0, read_timestamp=None, genre_type=0):
                uploaded.append((book_id, item_id, chapter_index, int(read_timestamp or 0)))
                return True

        with tempfile.TemporaryDirectory() as directory:
            storage = StorageManager(directory)
            # 云端书：本地进度 (500) 新于云端 (200)，不再上传且保留本地较新进度
            c_item = storage.add_to_shelf(Book("cloud_1", "云端书"), added_at=100, in_cloud_shelf=True)
            c_item.last_chapter_index = 4
            c_item.last_chapter_id = "ch_00004"
            c_item.last_chapter_title = "第5章"
            c_item.last_read_time = 500.0

            l_item = storage.add_to_shelf(Book("local_1", "纯本地书"), added_at=100, in_cloud_shelf=False)
            l_item.last_chapter_index = 10
            l_item.last_chapter_id = "ch_00010"
            l_item.last_read_time = 600.0
            storage.save_shelf([c_item, l_item])

            res = sync_bookshelf(NoUploadAPI(), storage, "session=ok")
            self.assertEqual(res.uploaded_progress, 0)
            self.assertEqual(uploaded, [])
            saved_cloud = storage.get_shelf_item("cloud_1")
            self.assertEqual(saved_cloud.last_chapter_index, 4)
            self.assertEqual(saved_cloud.last_read_time, 500.0)

    def test_api_resolve_official_chapter_matches_title_and_falls_back_to_index(self):
        from unittest.mock import patch

        api = FanqieAPI()
        official = [
            Chapter("7001", "第1章 大唐", index=0),
            Chapter("7002", "第2章 摊牌", index=1),
            Chapter("7003", "第3章 放飞自我", index=2),
        ]
        with patch.object(api, "get_book_detail", return_value=(Book("479043", "大唐"), official)):
            self.assertEqual(api.resolve_official_chapter("479043", 0, "第2章 摊牌", "ch_00001"), ("7002", 1))
            # 标题未命中时按序号回退
            self.assertEqual(api.resolve_official_chapter("479043", 2, "不匹配的标题", "ch_00002"), ("7003", 2))
            # 本身就是官方数字 item_id 时直接透传
            self.assertEqual(api.resolve_official_chapter("479043", 1, "", "7002"), ("7002", 1))

    def test_sync_auto_merges_same_title_local_and_cloud_book(self):
        uploaded = []

        class MergeSyncAPI:
            def get_cloud_bookshelf(self, _cookie):
                return [{"book_id": "7143506226230332447", "last_operate_time": 100}]

            def get_cloud_progress(self, _cookie):
                return [{"book_id": "7143506226230332447", "item_id": "7001", "index": "0", "read_timestamp": "150"}]

            def get_book_info(self, book_id):
                return Book(book_id=book_id, title="大唐：李世民求我造反", author="天下乐")

            def resolve_official_chapter(self, book_id, chapter_index, chapter_title="", current_item_id=""):
                return ("7005", 4)

            def update_cloud_progress(self, cookie_header, book_id, item_id, chapter_index=0, read_timestamp=None, genre_type=0):
                uploaded.append((book_id, item_id, chapter_index))
                return True

        with tempfile.TemporaryDirectory() as directory:
            storage = StorageManager(directory)
            local_book = Book("local_80153f29a371", "大唐：李世民求我造反", author="天下乐", source_name="爱下电子书", source_url="https://ixdzs8.com/read/479043/")
            storage.add_to_shelf(local_book, added_at=50.0, in_cloud_shelf=False)
            storage.save_chapters_meta("local_80153f29a371", [Chapter("ch_00004", "第5章", index=4)])
            storage.save_chapter_cache("local_80153f29a371", "ch_00004", "第5章", "正文")
            loc_item = storage.get_shelf_item("local_80153f29a371")
            loc_item.last_chapter_index = 4
            loc_item.last_chapter_id = "ch_00004"
            loc_item.last_chapter_title = "第5章"
            loc_item.last_read_time = 500.0
            storage.save_shelf([loc_item])

            res = sync_bookshelf(MergeSyncAPI(), storage, "session=ok")
            self.assertEqual(res.merged_books, 1)
            self.assertEqual(res.uploaded_progress, 0)
            self.assertFalse(storage.is_in_shelf("local_80153f29a371"))
            self.assertTrue(storage.is_book_downloaded("7143506226230332447"))
            self.assertEqual(uploaded, [])
            merged_cloud = storage.get_shelf_item("7143506226230332447")
            self.assertEqual(merged_cloud.last_chapter_index, 4)


if __name__ == "__main__":
    unittest.main()
