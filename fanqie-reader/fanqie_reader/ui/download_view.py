from __future__ import annotations
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..models import Book, Chapter, SourceBook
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
    KEY_ENTER, KEY_ESC, KEY_BACKSPACE,
)


class DownloadView:
    """首次下载引导与换源选择视图（基于 so-novel 书源聚合检索）"""

    def __init__(
        self,
        term: TerminalApp,
        source_manager: SourceManager,
        storage: StorageManager,
        book: Book,
        is_switch_source: bool = False,
        priority_index: int = 0,
    ):
        self.term = term
        self.source_manager = source_manager
        self.storage = storage
        self.book = book
        self.is_switch_source = is_switch_source
        self.priority_index = max(0, priority_index)

        self.query: str = book.title
        self.query_cursor: int = len(book.title)
        self.results: List[SourceBook] = []
        self.cursor_pos: int = 0
        self.top_offset: int = 0

        self.editing_query: bool = False
        self.status_msg: str = ""
        self.error_msg: str = ""
        self.is_busy: bool = False
        self._last_render_state = None
        self._results_version: int = 0
        self._search_lock = threading.Lock()
        self._search_cancel: Optional[threading.Event] = None
        self._search_done: Optional[threading.Event] = None
        self._search_id: int = 0

    def _adjust_scroll(self, list_height: int) -> None:
        if not self.results:
            self.cursor_pos = 0
            self.top_offset = 0
            return
        self.cursor_pos = max(0, min(self.cursor_pos, len(self.results) - 1))
        if self.cursor_pos < self.top_offset:
            self.top_offset = self.cursor_pos
        elif self.cursor_pos >= self.top_offset + list_height:
            self.top_offset = self.cursor_pos - list_height + 1

    def _cancel_active_search(self, status_msg: Optional[str] = None) -> bool:
        """取消当前活跃搜索，返回此前是否存在进行中的搜索。"""
        with self._search_lock:
            cancel_event = self._search_cancel
            was_searching = self.is_busy and cancel_event is not None
            self._search_id += 1
            self._search_cancel = None
            self._search_done = None
            self.is_busy = False
            if status_msg is not None:
                self.status_msg = status_msg
        if cancel_event is not None:
            cancel_event.set()
            if hasattr(self.source_manager, "cancel_search"):
                self.source_manager.cancel_search(cancel_event)
        return was_searching

    def _search_sources(self) -> bool:
        """启动异步并发书源检索，结果按站点返回动态叠加；不阻塞选源与下载。"""
        keyword = self.query.strip()
        if not keyword:
            return True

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
            self.is_busy = True
            self.error_msg = ""
            self.status_msg = f"正在全网书源搜索《{keyword}》... [Esc取消]"
        self.render()

        streamed_any = False

        def _on_results(new_hits: List[SourceBook], done: int, total: int, source_name: str) -> None:
            nonlocal streamed_any
            with self._search_lock:
                if cancel_event.is_set() or search_id != self._search_id:
                    return
                streamed_any = True
                selected_obj = (
                    self.results[self.cursor_pos]
                    if self.results and 0 <= self.cursor_pos < len(self.results)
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
                else:
                    self.cursor_pos = 0
                    self.top_offset = 0
                self._results_version += 1
                self.status_msg = f"检索书源 ({done}/{total}) 已获{len(self.results)}条: {source_name}... [Esc取消]"

        def _on_progress(done: int, total: int, source_name: str) -> None:
            with self._search_lock:
                if cancel_event.is_set() or search_id != self._search_id:
                    return
                count_note = f" 已获{len(self.results)}条" if self.results else ""
                self.status_msg = f"检索书源 ({done}/{total}){count_note}: {source_name}... [Esc取消]"

        def _worker() -> None:
            hits: List[SourceBook] = []
            err: Optional[Exception] = None
            try:
                hits = self.source_manager.search_all(
                    keyword,
                    target_title=self.book.title,
                    target_author=self.book.author,
                    on_progress=_on_progress,
                    on_results=_on_results,
                    cancel_event=cancel_event,
                )
            except Exception as e:
                err = e
            finally:
                with self._search_lock:
                    if not cancel_event.is_set() and search_id == self._search_id:
                        self.is_busy = False
                        self._search_cancel = None
                        self._search_done = None
                        if err is not None:
                            self.results = []
                            self._results_version += 1
                            self.error_msg = f"搜索书源失败: {err}"
                        else:
                            if not streamed_any:
                                self.results = list(hits)
                                self.cursor_pos = 0
                                self.top_offset = 0
                                self._results_version += 1
                            if not self.results:
                                self.error_msg = f"未在可用书源中找到《{keyword}》，可按 [/] 修改关键词重试。"
                            else:
                                self.status_msg = f"共找到 {len(self.results)} 个书源结果（已按同名同作者优先排序）"
                done_event.set()

        threading.Thread(target=_worker, daemon=True).start()
        done_event.wait(0.02)
        return True

    def _download_selected(self) -> Tuple[Optional[Tuple[Book, List[Chapter]]], bool]:
        """Download selected source; enter reader as soon as the first chapter is saved."""
        with self._search_lock:
            if not (0 <= self.cursor_pos < len(self.results)):
                return None, False
            chosen = self.results[self.cursor_pos]
        self._cancel_active_search()
        self.storage.add_to_shelf(self.book)
        if self.priority_index > 0:
            task = self.source_manager.start_download(
                chosen, self.storage, self.book, priority_index=self.priority_index
            )
        else:
            task = self.source_manager.start_download(chosen, self.storage, self.book)

        self.is_busy = True
        self.error_msg = ""
        try:
            while not task.done_event.is_set():
                if task.first_chapter_event.is_set() and not task.cancel_event.is_set():
                    return (self.book, list(task.chapters)), False
                if task.status == "fetching_toc":
                    self.status_msg = f"正在从 [{chosen.source_name}] 获取目录... (按 Esc/q 取消下载)"
                else:
                    fail_note = f" (失败 {task.failed})" if task.failed else ""
                    self.status_msg = (
                        f"下载首章中 [{chosen.source_name}] {task.done}/{task.total} ({task.percent}%){fail_note}"
                        f" · {task.current_chapter} [Esc取消]"
                    )
                self.render()
                if task.first_chapter_event.wait(0.02) and not task.cancel_event.is_set():
                    return (self.book, list(task.chapters)), False
                if task.done_event.is_set():
                    break
                key = self.term.read_key(0.06)
                if key in ("q", KEY_ESC):
                    self.source_manager.cancel_download(self.book.book_id)
                    return None, True

            if (task.first_chapter_event.is_set() or task.status == "done") and not task.cancel_event.is_set():
                return (self.book, list(task.chapters)), False
            if task.status == "error":
                self.error_msg = f"下载失败 [{chosen.source_name}]: {task.error}"
            return None, False
        finally:
            self.is_busy = False

    def render(self) -> None:
        cols, rows = self.term.get_size()
        cols, rows = max(1, cols), max(1, rows)
        safe_width = max(1, cols - 1)
        list_height = max(1, rows - 5)

        with self._search_lock:
            results_snapshot = list(self.results)
            results_version = self._results_version
            cursor_pos = self.cursor_pos
            top_offset = self.top_offset
            status_msg = self.status_msg
            error_msg = self.error_msg
            is_busy = self.is_busy
        if results_snapshot:
            cursor_pos = max(0, min(cursor_pos, len(results_snapshot) - 1))
            if cursor_pos < top_offset:
                top_offset = cursor_pos
            elif cursor_pos >= top_offset + list_height:
                top_offset = cursor_pos - list_height + 1
        else:
            cursor_pos = 0
            top_offset = 0

        render_state = (
            cols,
            rows,
            getattr(self.term, "winch_epoch", 0),
            self.query,
            self.query_cursor,
            self.editing_query,
            cursor_pos,
            top_offset,
            status_msg,
            error_msg,
            is_busy,
            results_version,
            len(results_snapshot),
        )
        if self._last_render_state == render_state:
            return

        buffer = ["\033[H"]

        # 1. 顶部栏
        mode_label = "换源下载" if self.is_switch_source else "首次下载引导"
        author_label = f" · {self.book.author}" if self.book.author else ""
        cur_src = f"当前源: {self.book.source_name} " if self.book.source_name else "本地未下载 "
        top_title = f" ⬇ {mode_label}: 《{self.book.title}》{author_label}"
        gap = max(1, safe_width - str_visual_width(top_title) - str_visual_width(cur_src))
        header = top_title + (" " * gap) + cur_src
        buffer.append(f"\033[K{INVERSE}{BOLD}{pad_to_width(truncate_to_width(header, safe_width), safe_width)}{RESET}\n")

        # 2. 搜索词 / 状态栏
        q_cursor_offset = 0
        if self.editing_query:
            prompt = " 修改搜索词: "
            hint = "[Enter重搜 | Esc取消]"
            avail_q = max(4, safe_width - str_visual_width(prompt) - str_visual_width(hint) - 1)
            q_disp, q_cursor_offset = slice_input_window(self.query, self.query_cursor, avail_q)
            q_gap = max(1, safe_width - str_visual_width(prompt) - str_visual_width(q_disp) - str_visual_width(hint))
            line2 = f"{prompt}{FG_YELLOW}{BOLD}{q_disp}{RESET}{' ' * q_gap}{FG_GRAY}{hint}{RESET}"
            buffer.append(f"\033[K{line2}\n")
        else:
            status_txt = truncate_to_width(status_msg or "请选择书源并按 Enter 下载", max(1, safe_width - 1))
            buffer.append(f"\033[K {FG_CYAN}{status_txt}{RESET}\n")
        buffer.append(f"\033[K{FG_GRAY}{'─' * safe_width}{RESET}\n")

        # 3. 书源列表
        if error_msg:
            pad_y = max(0, list_height // 2)
            for _ in range(pad_y):
                buffer.append("\033[K\n")
            buffer.append(f"\033[K  {FG_RED}{truncate_to_width(error_msg, max(1, safe_width - 4))}{RESET}\n")
            for _ in range(max(0, list_height - pad_y - 1)):
                buffer.append("\033[K\n")
        else:
            visible = results_snapshot[top_offset : top_offset + list_height]
            for v_idx in range(list_height):
                if v_idx < len(visible):
                    real_idx = top_offset + v_idx
                    sb = visible[v_idx]
                    is_selected = (real_idx == cursor_pos)

                    if sb.match_score >= 200:
                        badge = "[同名同作者]"
                    elif sb.match_score >= 120:
                        badge = "[同名]"
                    else:
                        badge = "[相似]"

                    src_tag = f"[{sb.source_name}]"
                    author_tag = f"({sb.author})" if sb.author else ""
                    latest_tag = f" · {sb.latest_chapter}" if sb.latest_chapter else ""
                    line_txt = f" {real_idx + 1:2d}. {badge} {src_tag} 《{sb.title}》{author_tag}{latest_tag}"
                    line_txt = pad_to_width(truncate_to_width(line_txt, safe_width), safe_width)

                    if is_selected:
                        buffer.append(f"\033[K{BG_BLUE}{FG_WHITE}{BOLD}{line_txt}{RESET}\n")
                    elif sb.match_score >= 200:
                        buffer.append(f"\033[K{FG_GREEN}{line_txt}{RESET}\n")
                    else:
                        buffer.append(f"\033[K{line_txt}\n")
                else:
                    buffer.append("\033[K\n")

        # 4. 底部操作栏
        buffer.append(f"\033[K{FG_GRAY}{'─' * safe_width}{RESET}\n")
        if self.editing_query:
            b_left = " [Enter]重新搜索  [↑/↓]选源  [Esc]取消编辑"
        else:
            b_left = " [Enter]下载分章  [↑/↓]选源  [/]改词  [r]刷新"
        b_right = " [Esc/q]返回 "
        if str_visual_width(b_left) + str_visual_width(b_right) + 1 > safe_width:
            b_right = ""
        b_gap = max(0, safe_width - str_visual_width(b_left) - str_visual_width(b_right))
        footer = b_left + (" " * b_gap) + b_right
        buffer.append(f"\033[K{INVERSE}{pad_to_width(truncate_to_width(footer, safe_width), safe_width)}{RESET}\033[J")

        self.term.write("".join(buffer))
        if self.editing_query:
            cur_col = min(safe_width, 1 + str_visual_width(" 修改搜索词: ") + q_cursor_offset)
            self.term.move_cursor(cur_col, 2)
            self.term.show_cursor()
        else:
            self.term.hide_cursor()
        self.term.flush()
        self._last_render_state = render_state

    def run(self) -> Optional[Tuple[Book, List[Chapter]]]:
        """运行下载引导流程，首章落盘即返回 (Book, Chapters) 进入阅读，取消返回 None"""
        try:
            self._search_sources()
            while True:
                self.render()
                timeout = 0.08 if self.is_busy else 2.0
                key = self.term.read_key(timeout, text_input=self.editing_query)
                if not key:
                    continue

                _, rows = self.term.get_size()
                list_height = max(1, rows - 5)

                if self.editing_query:
                    if key == KEY_ESC:
                        self.editing_query = False
                    elif key == KEY_ENTER:
                        self.editing_query = False
                        self._search_sources()
                    elif key == KEY_DOWN:
                        with self._search_lock:
                            if self.results:
                                self.editing_query = False
                                if self.cursor_pos < len(self.results) - 1:
                                    self.cursor_pos += 1
                                    self._adjust_scroll(list_height)
                    elif key == KEY_UP:
                        with self._search_lock:
                            if self.results:
                                self.editing_query = False
                                if self.cursor_pos > 0:
                                    self.cursor_pos -= 1
                                    self._adjust_scroll(list_height)
                    else:
                        self.query, self.query_cursor, _ = apply_line_edit(
                            self.query, self.query_cursor, key
                        )
                    continue

                if key in ("q", KEY_ESC):
                    if self._cancel_active_search(status_msg="已取消搜索"):
                        with self._search_lock:
                            has_results = bool(self.results)
                        if not has_results:
                            return None
                        continue
                    return None
                elif key in (KEY_UP, "k"):
                    with self._search_lock:
                        if self.cursor_pos > 0:
                            self.cursor_pos -= 1
                            self._adjust_scroll(list_height)
                elif key in (KEY_DOWN, "j"):
                    with self._search_lock:
                        if self.results and self.cursor_pos < len(self.results) - 1:
                            self.cursor_pos += 1
                            self._adjust_scroll(list_height)
                elif key == KEY_PGUP:
                    with self._search_lock:
                        self.cursor_pos = max(0, self.cursor_pos - list_height)
                        self._adjust_scroll(list_height)
                elif key == KEY_PGDN:
                    with self._search_lock:
                        if self.results:
                            self.cursor_pos = min(len(self.results) - 1, self.cursor_pos + list_height)
                            self._adjust_scroll(list_height)
                elif key == KEY_HOME:
                    with self._search_lock:
                        self.cursor_pos = 0
                        self._adjust_scroll(list_height)
                elif key == KEY_END:
                    with self._search_lock:
                        if self.results:
                            self.cursor_pos = max(0, len(self.results) - 1)
                            self._adjust_scroll(list_height)
                elif key == "/":
                    self.editing_query = True
                elif key == "r":
                    self._search_sources()
                elif key == KEY_ENTER:
                    res, aborted = self._download_selected()
                    if res is not None:
                        return res
                    if aborted:
                        return None
        finally:
            self._cancel_active_search()
            self.term.hide_cursor()
