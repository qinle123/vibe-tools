from __future__ import annotations
import threading
import time
from typing import Any, Dict, List, Optional

from ..models import Book, SourceBook, make_local_book_id
from ..sources import SourceManager
from ..storage import StorageManager
from ..text_engine import (
    str_visual_width, truncate_to_width, pad_to_width,
    apply_line_edit, slice_input_window,
)
from .terminal import (
    TerminalApp,
    RESET, BOLD, INVERSE,
    FG_GREEN, FG_CYAN, FG_YELLOW, FG_WHITE, FG_GRAY, FG_RED,
    BG_BLUE,
    KEY_UP, KEY_DOWN, KEY_PGUP, KEY_PGDN, KEY_HOME, KEY_END,
    KEY_ENTER, KEY_ESC, KEY_BACKSPACE, KEY_TAB
)


class SearchView:
    """全网书源聚合搜索与直接下载视图"""

    def __init__(
        self,
        term: TerminalApp,
        source_manager: SourceManager,
        storage: StorageManager,
        initial_query: str = "",
    ):
        self.term = term
        self.source_manager = source_manager
        self.storage = storage

        self.query: str = initial_query
        self.query_cursor: int = len(initial_query)
        self.results: List[SourceBook] = []
        self.cursor_pos: int = 0
        self.top_offset: int = 0
        self.is_searching: bool = False
        self.search_status: str = ""
        self.error_msg: str = ""
        self.toast_msg: str = ""
        self.toast_time: float = 0.0

        self.focus: str = "input"
        self._last_render_state = None
        self._results_version: int = 0
        self._search_lock = threading.Lock()
        self._search_cancel: Optional[threading.Event] = None
        self._search_done: Optional[threading.Event] = None
        self._search_id: int = 0

        if initial_query:
            self._do_search()

    def show_toast(self, msg: str) -> None:
        self.toast_msg = msg
        self.toast_time = time.time() + 2.5

    def _find_matching_shelf_item(self, sb: SourceBook):
        """Return existing shelf item matching title+author without mutating it."""
        for item in self.storage.load_shelf():
            if item.book.title.strip() == sb.title.strip() and (
                not item.book.author or not sb.author or item.book.author.strip() == sb.author.strip()
            ):
                return item
        return None

    def _find_or_build_book(self, sb: SourceBook) -> Book:
        """If a book with the same title+author is already in shelf, reuse its book_id."""
        item = self._find_matching_shelf_item(sb)
        if item is not None:
            b = item.book
            b.source_name = sb.source_name
            b.source_url = sb.book_url
            if not b.author and sb.author:
                b.author = sb.author
            if not b.abstract and sb.intro:
                b.abstract = sb.intro
            return b

        return Book(
            book_id=make_local_book_id(sb.title, sb.author),
            title=sb.title,
            author=sb.author,
            abstract=sb.intro,
            category=sb.category,
            source_name=sb.source_name,
            source_url=sb.book_url,
        )

    def _cancel_active_search(self, toast: bool = False) -> bool:
        """取消当前活跃搜索，返回此前是否存在进行中的搜索。"""
        with self._search_lock:
            cancel_event = self._search_cancel
            was_searching = self.is_searching and cancel_event is not None
            self._search_id += 1
            self._search_cancel = None
            self._search_done = None
            self.is_searching = False
            self.search_status = ""
        if cancel_event is not None:
            cancel_event.set()
            if hasattr(self.source_manager, "cancel_search"):
                self.source_manager.cancel_search(cancel_event)
        if was_searching and toast:
            self.show_toast("已取消搜索")
        return was_searching

    def _do_search(self) -> None:
        keyword = self.query.strip()
        if not keyword:
            return

        self._cancel_active_search()

        cancel_event = threading.Event()
        done_event = threading.Event()
        with self._search_lock:
            self._search_id += 1
            search_id = self._search_id
            self._search_cancel = cancel_event
            self._search_done = done_event
            self.results = []
            self.cursor_pos = 0
            self.top_offset = 0
            self._results_version += 1
            self.is_searching = True
            self.error_msg = ""
            self.search_status = "正在检索可用书源... [Esc取消]"
        self.render()

        streamed_any = False

        def _on_results(new_hits: List[SourceBook], done: int, total: int, src_name: str) -> None:
            nonlocal streamed_any
            with self._search_lock:
                if cancel_event.is_set() or search_id != self._search_id:
                    return
                streamed_any = True
                selected_obj = (
                    self.results[self.cursor_pos]
                    if self.focus == "list" and self.results and 0 <= self.cursor_pos < len(self.results)
                    else None
                )
                merged = list(self.results) + list(new_hits)
                merged.sort(key=lambda x: x.match_score, reverse=True)
                self.results = merged
                if selected_obj is not None:
                    for idx, item in enumerate(self.results):
                        if item is selected_obj:
                            self.cursor_pos = idx
                            break
                elif self.focus != "list":
                    self.cursor_pos = 0
                    self.top_offset = 0
                self._results_version += 1
                self.search_status = f"搜索中 ({done}/{total}) 已获{len(self.results)}条 · {src_name} [Esc取消]"

        def _on_progress(done: int, total: int, src_name: str) -> None:
            with self._search_lock:
                if cancel_event.is_set() or search_id != self._search_id:
                    return
                count_note = f" 已获{len(self.results)}条" if self.results else ""
                self.search_status = f"搜索中 ({done}/{total}){count_note} · {src_name} [Esc取消]"

        def _worker() -> None:
            hits: List[SourceBook] = []
            err: Optional[Exception] = None
            try:
                hits = self.source_manager.search_all(
                    keyword,
                    on_progress=_on_progress,
                    on_results=_on_results,
                    cancel_event=cancel_event,
                )
            except Exception as e:
                err = e
            finally:
                with self._search_lock:
                    if not cancel_event.is_set() and search_id == self._search_id:
                        self.is_searching = False
                        self.search_status = ""
                        self._search_cancel = None
                        self._search_done = None
                        if err is not None:
                            self.results = []
                            self._results_version += 1
                            self.error_msg = f"搜索出错: {err}"
                            self.focus = "input"
                        else:
                            if not streamed_any:
                                self.results = list(hits)
                                self.cursor_pos = 0
                                self.top_offset = 0
                                self._results_version += 1
                            if not self.results:
                                self.error_msg = f"未在可用书源中找到与 '{keyword}' 相关的书籍。"
                done_event.set()

        threading.Thread(target=_worker, daemon=True).start()
        if done_event.wait(0.02):
            with self._search_lock:
                if not cancel_event.is_set() and search_id == self._search_id and self.results and self.focus == "input":
                    self.focus = "list"

    def _download_and_open(self, sb: SourceBook) -> Optional[Book]:
        self._cancel_active_search()
        shelf_item = self._find_matching_shelf_item(sb)
        if (
            shelf_item is not None
            and self.storage.is_book_downloaded(shelf_item.book.book_id)
            and shelf_item.book.source_url == sb.book_url
        ):
            return shelf_item.book

        was_in_shelf = shelf_item is not None
        priority_idx = shelf_item.last_chapter_index if shelf_item else 0
        book = self._find_or_build_book(sb)
        if priority_idx > 0:
            task = self.source_manager.start_download(sb, self.storage, book, priority_index=priority_idx)
        else:
            task = self.source_manager.start_download(sb, self.storage, book)

        self.is_searching = True
        self.error_msg = ""
        try:
            while not task.done_event.is_set():
                if task.first_chapter_event.is_set() and not task.cancel_event.is_set():
                    return book
                if task.status == "fetching_toc":
                    self.search_status = f"[{sb.source_name}] 解析目录... [Esc取消]"
                else:
                    fail_note = f" 失{task.failed}" if task.failed else ""
                    self.search_status = (
                        f"下载首章 [{sb.source_name}] {task.done}/{task.total} ({task.percent}%){fail_note} [Esc取消]"
                    )
                self.render()
                if task.first_chapter_event.wait(0.02) and not task.cancel_event.is_set():
                    return book
                if task.done_event.is_set():
                    break
                key = self.term.read_key(0.06)
                if key == KEY_ESC:
                    self.source_manager.cancel_download(book.book_id)
                    if not was_in_shelf:
                        self.storage.remove_from_shelf(book.book_id)
                        self.storage.clear_book_cache(book.book_id)
                    self.show_toast("已取消下载")
                    return None

            if (task.first_chapter_event.is_set() or task.status == "done") and not task.cancel_event.is_set():
                return book
            if task.status == "error":
                self.show_toast(f"下载失败: {task.error}")
            return None
        finally:
            self.is_searching = False
            self.search_status = ""

    def _adjust_scroll(self, list_height: int) -> None:
        if self.cursor_pos < self.top_offset:
            self.top_offset = self.cursor_pos
        elif self.cursor_pos >= self.top_offset + list_height:
            self.top_offset = self.cursor_pos - list_height + 1

    def render(self) -> None:
        cols, rows = self.term.get_size()
        cols, rows = max(1, cols), max(1, rows)
        safe_width = max(1, cols - 1)
        # 固定行: 标题(1) + 搜索栏(1) + 上分隔线(1) + 下分隔线(1) + 预览(2) + 底栏(1) = 7
        list_height = max(1, rows - 7)

        with self._search_lock:
            results_snapshot = list(self.results)
            results_version = self._results_version
            cursor_pos = self.cursor_pos
            top_offset = self.top_offset
            is_searching = self.is_searching
            search_status = self.search_status
            error_msg = self.error_msg
            focus = self.focus
        if results_snapshot:
            cursor_pos = max(0, min(cursor_pos, len(results_snapshot) - 1))
            if cursor_pos < top_offset:
                top_offset = cursor_pos
            elif cursor_pos >= top_offset + list_height:
                top_offset = cursor_pos - list_height + 1
        else:
            cursor_pos = 0
            top_offset = 0

        active_toast = self.toast_msg if (self.toast_msg and time.time() < self.toast_time) else ""
        render_state = (
            cols,
            rows,
            getattr(self.term, "winch_epoch", 0),
            self.query,
            self.query_cursor,
            focus,
            cursor_pos,
            top_offset,
            is_searching,
            search_status,
            error_msg,
            active_toast,
            results_version,
            len(results_snapshot),
        )
        if self._last_render_state == render_state:
            return

        buffer = ["\033[H"]

        # 1. 顶部标题栏
        top_title = " 🔍 全网小说搜索下载"
        top_meta = f"so-novel 多书源 ({len(self.source_manager.rules)}源) "
        gap = max(1, safe_width - str_visual_width(top_title) - str_visual_width(top_meta))
        header = top_title + (" " * gap) + top_meta
        buffer.append(f"\033[K{INVERSE}{BOLD}{pad_to_width(truncate_to_width(header, safe_width), safe_width)}{RESET}\n")

        # 2. 搜索输入框
        prompt = " 输入书名/作者: "
        disp_q = self.query
        if focus == "input":
            q_color = f"{FG_YELLOW}{BOLD}"
            box_hint = "[回车重搜 | ↓选书]" if results_snapshot else "[回车搜索 ↵]"
        else:
            q_color = f"{FG_WHITE}"
            box_hint = "[↑/↓选书 | Tab编辑]"

        status_info = search_status if is_searching else f"共{len(results_snapshot)}条 {box_hint}"

        p_w = str_visual_width(prompt)
        s_w = str_visual_width(status_info)
        avail_q_w = max(4, safe_width - p_w - s_w - 2)
        q_text, q_cursor_offset = slice_input_window(disp_q, self.query_cursor, avail_q_w)

        s_gap = max(1, safe_width - p_w - str_visual_width(q_text) - s_w)
        search_bar = prompt + f"{q_color}{q_text}{RESET}" + (" " * s_gap) + f"{FG_GRAY}{truncate_to_width(status_info, max(1, safe_width - p_w - str_visual_width(q_text) - 1))}{RESET}"
        buffer.append(f"\033[K{search_bar}\n")
        buffer.append(f"\033[K{FG_GRAY}{'─' * safe_width}{RESET}\n")

        # 3. 搜索结果列表
        if error_msg:
            pad_y = max(0, list_height // 2)
            for _ in range(pad_y):
                buffer.append("\033[K\n")
            buffer.append(f"\033[K  {FG_RED}{truncate_to_width(error_msg, max(1, safe_width - 2))}{RESET}\n")
            for _ in range(max(0, list_height - pad_y - 1)):
                buffer.append("\033[K\n")
        else:
            visible_books = results_snapshot[top_offset : top_offset + list_height]
            for v_idx in range(list_height):
                if v_idx < len(visible_books):
                    real_idx = top_offset + v_idx
                    sb = visible_books[v_idx]
                    is_selected = (focus == "list" and real_idx == cursor_pos)

                    cand_id = make_local_book_id(sb.title, sb.author)
                    if self.storage.is_book_downloaded(cand_id):
                        in_shelf = "★已下载"
                    elif self.storage.is_in_shelf(cand_id):
                        in_shelf = "☆在书架"
                    else:
                        in_shelf = "+可下载"

                    fixed_w = 4 + 10 + 2
                    remain_w = max(12, safe_width - fixed_w)

                    title_w = int(remain_w * 0.42)
                    author_w = int(remain_w * 0.23)
                    src_w = remain_w - title_w - author_w

                    idx_str = f" {real_idx + 1:2d}. "
                    title_pad = pad_to_width(truncate_to_width(sb.title, title_w, ellipsis=".."), title_w)
                    author_display = f"[{sb.author}]" if sb.author else ""
                    author_pad = pad_to_width(truncate_to_width(author_display, author_w, ellipsis=".."), author_w)
                    src_display = f"({sb.source_name})"
                    src_pad = pad_to_width(truncate_to_width(src_display, src_w, ellipsis=".."), src_w)
                    state_pad = pad_to_width(f" {in_shelf}", 10, align="right")

                    line_content = f"{idx_str}{title_pad} {author_pad} {src_pad}{state_pad}"
                    final_line = pad_to_width(truncate_to_width(line_content, safe_width), safe_width)

                    if is_selected:
                        buffer.append(f"\033[K{BG_BLUE}{FG_WHITE}{BOLD}{final_line}{RESET}\n")
                    else:
                        buffer.append(f"\033[K{final_line}\n")
                else:
                    buffer.append("\033[K\n")

        # 4. 底部详情预览框
        buffer.append(f"\033[K{FG_GRAY}{'─' * safe_width}{RESET}\n")
        if results_snapshot and 0 <= cursor_pos < len(results_snapshot):
            cur = results_snapshot[cursor_pos]
            latest_line = f"书源: {cur.source_name}  最新: {cur.latest_chapter or '未知'}  更新: {cur.last_update_time or '未知'}"
            abs_text = (cur.intro or "").replace("\n", " ").strip() or "选中后按 Enter 自动下载并分章阅读。"
            buffer.append(f"\033[K  {FG_CYAN}来源:{RESET} {truncate_to_width(latest_line, max(1, safe_width - 8))}\n")
            buffer.append(f"\033[K  {FG_GRAY}简介:{RESET} {truncate_to_width(abs_text, max(1, safe_width - 8))}\n")
        else:
            buffer.append("\033[K\n\033[K\n")

        # 5. 底部状态与操作指引
        if active_toast:
            footer = f" ✔ {active_toast}"
            buffer.append(f"\033[K{INVERSE}{pad_to_width(truncate_to_width(footer, safe_width), safe_width)}{RESET}\033[J")
        else:
            if focus == "input":
                b_left = " [Enter]搜索  [↓/Tab]选书  [Esc]返回"
                b_right = " 编辑中 "
            else:
                b_left = " [Enter]下载阅读  [a]加书架  [↑/↓]选书  [Tab]编辑"
                b_right = " 选结果 "

            if str_visual_width(b_left) + str_visual_width(b_right) + 1 > safe_width:
                b_right = ""
            b_gap = max(0, safe_width - str_visual_width(b_left) - str_visual_width(b_right))
            footer = b_left + (" " * b_gap) + b_right
            buffer.append(f"\033[K{INVERSE}{pad_to_width(truncate_to_width(footer, safe_width), safe_width)}{RESET}\033[J")

        self.term.write("".join(buffer))
        if focus == "input":
            cursor_col = min(safe_width, 1 + p_w + q_cursor_offset)
            self.term.move_cursor(cursor_col, 2)
            self.term.show_cursor()
        else:
            self.term.hide_cursor()
        self.term.flush()
        self._last_render_state = render_state

    def run(self) -> Optional[Book]:
        """运行搜索循环，若用户选中下载并首章就绪则返回 Book 对象，否则返回 None"""
        try:
            while True:
                self.render()
                timeout = 0.08 if self.is_searching else 2.0
                if self.toast_msg and time.time() < self.toast_time:
                    timeout = min(timeout, max(0.05, self.toast_time - time.time()))
                key = self.term.read_key(timeout, text_input=self.focus == "input")
                if not key:
                    continue

                _, rows = self.term.get_size()
                list_height = max(1, rows - 7)

                if key == KEY_ESC:
                    if self._cancel_active_search(toast=True):
                        continue
                    return None

                if key == KEY_DOWN or (self.focus == "list" and key == "j"):
                    with self._search_lock:
                        if self.focus == "input":
                            if self.results:
                                self.focus = "list"
                                self.cursor_pos = 0
                                self.top_offset = 0
                        else:
                            if self.cursor_pos < len(self.results) - 1:
                                self.cursor_pos += 1
                                self._adjust_scroll(list_height)
                    continue

                if key == KEY_UP or (self.focus == "list" and key == "k"):
                    with self._search_lock:
                        if self.focus == "list" and self.cursor_pos > 0:
                            self.cursor_pos -= 1
                            self._adjust_scroll(list_height)
                    continue

                if self.focus == "input":
                    if key == KEY_ENTER:
                        self._do_search()
                    elif key == KEY_TAB:
                        with self._search_lock:
                            if self.results:
                                self.focus = "list"
                                self.cursor_pos = 0
                                self.top_offset = 0
                    else:
                        self.query, self.query_cursor, _ = apply_line_edit(
                            self.query, self.query_cursor, key
                        )
                else:
                    if key == KEY_PGUP:
                        with self._search_lock:
                            self.cursor_pos = max(0, self.cursor_pos - list_height)
                            self._adjust_scroll(list_height)
                    elif key == KEY_PGDN:
                        with self._search_lock:
                            self.cursor_pos = min(max(0, len(self.results) - 1), self.cursor_pos + list_height)
                            self._adjust_scroll(list_height)
                    elif key == KEY_HOME:
                        with self._search_lock:
                            self.cursor_pos = 0
                            self._adjust_scroll(list_height)
                    elif key == KEY_END:
                        with self._search_lock:
                            self.cursor_pos = max(0, len(self.results) - 1)
                            self._adjust_scroll(list_height)
                    elif key == KEY_TAB:
                        with self._search_lock:
                            self.focus = "input"
                    elif key == KEY_ENTER:
                        with self._search_lock:
                            chosen = (
                                self.results[self.cursor_pos]
                                if self.results and 0 <= self.cursor_pos < len(self.results)
                                else None
                            )
                        if chosen is not None:
                            book = self._download_and_open(chosen)
                            if book:
                                return book
                    elif key == "a":
                        with self._search_lock:
                            target = (
                                self.results[self.cursor_pos]
                                if self.results and 0 <= self.cursor_pos < len(self.results)
                                else None
                            )
                        if target is not None:
                            book = self._find_or_build_book(target)
                            self.storage.add_to_shelf(book)
                            self.show_toast(f"《{book.title}》已加入书架 ★")
        finally:
            self._cancel_active_search()
            self.term.hide_cursor()
