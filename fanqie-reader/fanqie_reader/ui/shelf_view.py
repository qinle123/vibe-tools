from __future__ import annotations
import threading
import time
from datetime import datetime
from typing import List, Optional, Tuple

from ..models import ShelfItem, Book, Chapter
from ..storage import StorageManager
from ..api import FanqieAPI
from ..auth import AuthManager
from ..sources import SourceManager, SourceBook
from ..sync import sync_bookshelf
from ..text_engine import (
    str_visual_width, truncate_to_width, pad_to_width,
    apply_line_edit, slice_input_window,
)
from .terminal import (
    TerminalApp,
    RESET, BOLD, DIM, INVERSE,
    FG_GREEN, FG_CYAN, FG_YELLOW, FG_WHITE, FG_GRAY, FG_RED, FG_MAGENTA,
    BG_BLUE, BG_DARK_GRAY,
    KEY_UP, KEY_DOWN, KEY_PGUP, KEY_PGDN, KEY_HOME, KEY_END,
    KEY_ENTER, KEY_ESC, KEY_BACKSPACE, KEY_TAB
)
from .reader_view import ReaderView
from .search_view import SearchView
from .toc_view import TOCView
from .login_view import LoginView
from .download_view import DownloadView
from .link_view import LinkBookView

# This shelf entry is the audiobook feed for the text edition already in the cloud shelf.
TEXT_EDITION_OVERRIDES = {
    "7237435769856494652": "7005106440989838336",
}

def format_relative_time(timestamp: float) -> str:
    """人性化相对时间展示"""
    now = time.time()
    diff = now - timestamp
    if diff < 60:
        return "刚刚"
    elif diff < 3600:
        return f"{int(diff // 60)}分钟前"
    elif diff < 86400:
        return f"{int(diff // 3600)}小时前"
    elif diff < 86400 * 3:
        return f"{int(diff // 86400)}天前"
    else:
        dt = datetime.fromtimestamp(timestamp)
        return dt.strftime("%m-%d %H:%M")

class ShelfView:
    """本地个人书架控制台视图"""

    def __init__(
        self,
        term: TerminalApp,
        api: FanqieAPI,
        storage: StorageManager,
        auth: Optional[AuthManager] = None,
        source_manager: Optional[SourceManager] = None,
    ):
        self.term = term
        self.api = api
        self.storage = storage
        self.auth = auth or AuthManager()
        self.source_manager = source_manager or SourceManager()

        self.shelf_items: List[ShelfItem] = []
        self.cursor_pos: int = 0
        self.top_offset: int = 0

        self.filter_mode: bool = False
        self.filter_query: str = ""
        self.filter_cursor: int = 0

        self.toast_msg: str = ""
        self.toast_time: float = 0.0
        self.confirm_delete_id: Optional[str] = None
        self._shelf_version: int = 0
        self._last_render_state = None

        self.reload_shelf()

    def reload_shelf(self) -> None:
        self.shelf_items = self.storage.load_shelf()
        self._shelf_version += 1
        self._last_render_state = None
        display_items = self._get_display_items()
        self.cursor_pos = min(self.cursor_pos, max(0, len(display_items) - 1))

    def _get_display_items(self) -> List[ShelfItem]:
        visible_items = [
            item for item in self.shelf_items
            if item.book.media_genre != 4 and item.book.book_id not in TEXT_EDITION_OVERRIDES
        ]
        if self.filter_mode and self.filter_query.strip():
            q = self.filter_query.strip().lower()
            return [it for it in visible_items if q in it.book.title.lower() or q in (it.book.author or "").lower()]
        return visible_items

    def show_toast(self, msg: str, duration: float = 2.5) -> None:
        self.toast_msg = msg
        self.toast_time = time.time() + duration

    def _adjust_scroll(self, list_height: int) -> None:
        display_items = self._get_display_items()
        if not display_items:
            self.cursor_pos = 0
            self.top_offset = 0
            return
        self.cursor_pos = max(0, min(self.cursor_pos, len(display_items) - 1))
        if self.cursor_pos < self.top_offset:
            self.top_offset = self.cursor_pos
        elif self.cursor_pos >= self.top_offset + list_height:
            self.top_offset = self.cursor_pos - list_height + 1

    def render(self) -> None:
        cols, rows = self.term.get_size()
        cols, rows = max(1, cols), max(1, rows)
        safe_width = max(1, cols - 1)
        display_items = self._get_display_items()

        # 计算可用高度: 顶部栏(1) + 过滤栏(0或2) + 列表 + 底部栏(1) = rows
        header_lines = 3 if self.filter_mode else 1
        list_height = max(1, rows - 1 - header_lines)

        now = time.time()
        active_toast = self.toast_msg if (self.toast_msg and now < self.toast_time) else ""
        visible_items = display_items[self.top_offset : self.top_offset + list_height]
        dl_sig = tuple(
            (t.status, t.done, t.total)
            for item in visible_items
            if (t := self.source_manager.get_download_task(item.book.book_id)) is not None
        )
        render_state = (
            cols,
            rows,
            getattr(self.term, "winch_epoch", 0),
            self._shelf_version,
            self.cursor_pos,
            self.top_offset,
            self.filter_mode,
            self.filter_query,
            self.filter_cursor,
            self.confirm_delete_id,
            active_toast,
            dl_sig,
            int(now // 60),
            self.auth.is_logged_in(),
        )
        if self._last_render_state == render_state:
            return

        buffer = ["\033[H"]

        # 1. 顶部标题栏
        auth_status = f"● {self.auth.get_display_name()}" if self.auth.is_logged_in() else "○ 未登录"
        top_title = f" 📚 番茄小说 · 书架 [{auth_status}]"
        top_meta = f"已藏 {len(self.shelf_items)} 本 "
        gap = max(1, safe_width - str_visual_width(top_title) - str_visual_width(top_meta))
        header = top_title + (" " * gap) + top_meta
        buffer.append(f"\033[K{INVERSE}{BOLD}{pad_to_width(truncate_to_width(header, safe_width), safe_width)}{RESET}\n")

        # 2. 如果处于过滤模式，显示过滤条
        f_cursor_offset = 0
        if self.filter_mode:
            f_prefix = " 🔍 过滤书架: "
            f_p_w = str_visual_width(f_prefix)
            f_hint = f"匹配 {len(display_items)} 本 [Enter阅读 | ESC退出]"
            f_h_w = str_visual_width(f_hint)
            f_q, f_cursor_offset = slice_input_window(
                self.filter_query,
                self.filter_cursor,
                max(4, safe_width - f_p_w - f_h_w - 1),
            )
            f_gap = max(1, safe_width - f_p_w - str_visual_width(f_q) - f_h_w)
            f_line = f_prefix + f"{FG_YELLOW}{BOLD}{f_q}{RESET}" + (" " * f_gap) + f"{FG_GRAY}{f_hint}{RESET}"
            buffer.append(f"\033[K{f_line}\n")
            buffer.append(f"\033[K{FG_GRAY}{'─' * safe_width}{RESET}\n")

        # 3. 书架内容列表
        if not display_items:
            pad_y = max(0, list_height // 2 - 2)
            for _ in range(pad_y):
                buffer.append("\033[K\n")

            if self.filter_mode and self.filter_query:
                guide_lines = [
                    f"{FG_YELLOW}未在书架中找到匹配《{self.filter_query}》的书籍{RESET}",
                    "",
                    f"按 {FG_GREEN}[Backspace]{RESET} 修改过滤词，或按 {FG_GRAY}[ESC]{RESET} 退出过滤模式。"
                ]
            else:
                guide_lines = [
                    f"{FG_YELLOW}你的书架还是空的！{RESET}",
                    "",
                    f"按 {FG_GREEN}[s]{RESET} 搜全网，或按 {FG_CYAN}[S]{RESET} 一键同步手机端书架！",
                    f"按 {FG_GRAY}[q]{RESET} 退出程序。"
                ]
            for gline in guide_lines:
                pad_x = max(0, (safe_width - str_visual_width(gline)) // 2)
                buffer.append("\033[K" + " " * pad_x + gline + "\n")

            for _ in range(max(0, list_height - pad_y - len(guide_lines))):
                buffer.append("\033[K\n")
        else:
            visible_items = display_items[self.top_offset : self.top_offset + list_height]
            for v_idx in range(list_height):
                if v_idx < len(visible_items):
                    real_idx = self.top_offset + v_idx
                    item = visible_items[v_idx]
                    is_selected = (real_idx == self.cursor_pos)

                    idx_str = f" {real_idx + 1:2d}. "
                    is_cloud = item.is_cloud_book()
                    origin_label = "[番茄]" if is_cloud else "[本地]"
                    title_str = f"《{item.book.title}》"
                    author_str = f" {item.book.author}" if item.book.author else ""

                    cur_ch_str = item.last_chapter_title or f"第 {item.last_chapter_index + 1} 章"
                    pct_str = f"{item.progress_percent():.1f}%"
                    total_str = f"共{item.book.chapter_total}章" if item.book.chapter_total else ""
                    dl_task = self.source_manager.get_download_task(item.book.book_id)
                    if dl_task and dl_task.is_active:
                        dl_tag = "解析目录中" if dl_task.status == "fetching_toc" else f"下载中 {dl_task.percent}%"
                    else:
                        is_downloaded = self.storage.is_book_downloaded(item.book.book_id)
                        if is_downloaded and item.book.source_name:
                            dl_tag = f"已下载·{item.book.source_name}"
                        elif is_downloaded:
                            dl_tag = "已下载"
                        else:
                            dl_tag = "未下载"

                    progress_info = f"[{dl_tag} | {cur_ch_str} {pct_str} {total_str}]"
                    time_info = format_relative_time(item.last_read_time) + " "

                    left_col = f"{idx_str}{origin_label} {title_str}{author_str}"
                    right_col = f"{progress_info}  {time_info}"

                    l_w = str_visual_width(left_col)
                    r_w = str_visual_width(right_col)
                    line_gap = max(1, safe_width - l_w - r_w)
                    full_line = left_col + (" " * line_gap) + right_col
                    full_line = pad_to_width(truncate_to_width(full_line, safe_width), safe_width)

                    if is_selected:
                        buffer.append(f"\033[K{BG_BLUE}{FG_WHITE}{BOLD}{full_line}{RESET}\n")
                    else:
                        if origin_label in full_line:
                            tag_color = FG_CYAN if is_cloud else FG_YELLOW
                            full_line = full_line.replace(origin_label, f"{tag_color}{origin_label}{RESET}", 1)
                        buffer.append(f"\033[K{full_line}\n")
                else:
                    buffer.append("\033[K\n")

        # 4. 底部状态与操作指引
        if self.confirm_delete_id:
            del_item = next(
                (it for it in self.shelf_items if it.book.book_id == self.confirm_delete_id),
                None,
            ) or self.storage.get_shelf_item(self.confirm_delete_id)
            book_name = del_item.book.title if del_item else ""
            warn_text = truncate_to_width(f" ⚠ 确认将《{book_name}》从书架移除？(按 y 确认，其他键取消)", safe_width)
            buffer.append(f"\033[K{BG_DARK_GRAY}{FG_YELLOW}{BOLD}{pad_to_width(warn_text, safe_width)}{RESET}\033[J")
        elif active_toast:
            t_text = truncate_to_width(f" ✔ {active_toast}", safe_width)
            buffer.append(f"\033[K{INVERSE}{FG_GREEN}{pad_to_width(t_text, safe_width)}{RESET}\033[J")
        else:
            if self.filter_mode:
                b_left = " [Enter]阅读  [↑/↓]选书  [ESC]退出过滤"
                b_right = " 过滤模式 "
            else:
                b_left = " [Enter]阅读 [/]过滤 [s]搜书 [c]换源 [b]关联 [S]同步 [L]登录 [t]目录 [d]移除"
                b_right = " [q]退出 "
            if str_visual_width(b_left) + str_visual_width(b_right) + 1 > safe_width:
                b_right = ""
            b_gap = max(0, safe_width - str_visual_width(b_left) - str_visual_width(b_right))
            footer = b_left + (" " * b_gap) + b_right
            buffer.append(f"\033[K{INVERSE}{pad_to_width(truncate_to_width(footer, safe_width), safe_width)}{RESET}\033[J")

        self.term.write("".join(buffer))
        if self.filter_mode:
            f_p_w = str_visual_width(" 🔍 过滤书架: ")
            cur_col = min(safe_width, 1 + f_p_w + f_cursor_offset)
            self.term.move_cursor(cur_col, 2)
            self.term.show_cursor()
        else:
            self.term.hide_cursor()
        self.term.flush()
        self._last_render_state = render_state

    def sync_mobile(self) -> None:
        """从手机端/云端同步官方书架和最新阅读位置（多线程并发极速拉取）"""
        if not self.auth.is_logged_in():
            self.show_toast("未登录账号，请先按 [L] 扫码登录手机账号")
            return
        
        self.show_toast("正在连接番茄官方云端书架...")
        self.render()
        try:
            cookie_header = self.auth.get_cookie_header()

            def _on_progress(completed: int, total: int) -> None:
                if completed % 3 == 0 or completed == total:
                    self.toast_msg = f"正在同步云端书架 ({completed}/{total})..."
                    self.toast_time = time.time() + 5.0
                    self.render()

            res = sync_bookshelf(
                self.api,
                self.storage,
                cookie_header,
                on_fetch_progress=_on_progress,
            )
            if res.new_books > 0 or res.merged_books > 0:
                self.cursor_pos = 0
                self.top_offset = 0
            self.reload_shelf()
            parts = [
                f"新增 {res.new_books} 本",
                f"对齐 {res.downloaded_progress} 本",
            ]
            if res.merged_books:
                parts.append(f"合并 {res.merged_books} 本")
            if res.failed_books:
                parts.append(f"{res.failed_books} 本失败")
            self.show_toast(f"同步成功！{'，'.join(parts)} ★", duration=4.0)
            self.render()
        except Exception as e:
            self.show_toast(f"同步失败: {e}", duration=4.0)
            self.render()

    def _switch_book_source(
        self,
        book: Book,
        is_switch_source: bool = True,
        priority_index: int = 0,
    ) -> Optional[Tuple[Book, List[Chapter]]]:
        """引导用户搜索并下载/换源书籍"""
        dl_view = DownloadView(
            self.term,
            self.source_manager,
            self.storage,
            book=book,
            is_switch_source=is_switch_source,
            priority_index=priority_index,
        )
        res = dl_view.run()
        self.reload_shelf()
        return res

    def _open_book_reader(self, item: ShelfItem) -> None:
        """加载本地书籍并打开阅读器；若本地尚未下载则先引导搜索下载（首章落盘即进阅读）"""
        text_book_id = TEXT_EDITION_OVERRIDES.get(item.book.book_id)
        if text_book_id:
            text_item = self.storage.get_shelf_item(text_book_id)
            if text_item:
                item = text_item

        # 本地尚未下载时引导搜索下载
        if not self.storage.is_book_downloaded(item.book.book_id):
            downloaded = self._switch_book_source(
                item.book,
                is_switch_source=False,
                priority_index=item.last_chapter_index,
            )
            if not downloaded:
                self.show_toast("已取消下载")
                return
            _, chapters = downloaded
            item = self.storage.get_shelf_item(item.book.book_id) or item
        else:
            chapters = self.storage.get_chapters_meta(item.book.book_id) or []

        reader_holder: List[ReaderView] = []

        def _handle_switch_source(b: Book) -> Optional[Tuple[Book, List[Chapter]]]:
            cur_idx = reader_holder[0].chapter_index if reader_holder else item.last_chapter_index
            return self._switch_book_source(b, is_switch_source=True, priority_index=cur_idx)

        reader = ReaderView(
            term=self.term,
            storage=self.storage,
            book=item.book,
            chapters=chapters,
            initial_chapter_index=item.last_chapter_index,
            initial_line_offset=item.line_offset,
            source_manager=self.source_manager,
            on_switch_source=_handle_switch_source,
        )
        reader_holder.append(reader)
        reader.run()
        self.cursor_pos = 0
        self.top_offset = 0
        self.reload_shelf()

    def _link_selected_book(self, item: ShelfItem) -> None:
        """Manually merge a local book with a Fanqie cloud shelf book (even with different titles)."""
        pick_cloud = not item.is_cloud_book()
        if pick_cloud:
            candidates = [it for it in self.shelf_items if it.is_cloud_book() and it.book.book_id != item.book.book_id]
            empty_msg = "书架中暂无番茄云端书籍，请先按 [S] 同步手机书架"
        else:
            candidates = [it for it in self.shelf_items if not it.is_cloud_book() and it.book.book_id != item.book.book_id]
            empty_msg = "当前没有可合并的纯本地书籍，若书名不同可按 [c] 换源并按 [/] 修改关键词"

        if not candidates:
            self.show_toast(empty_msg, duration=3.5)
            return

        picker = LinkBookView(self.term, item, candidates, pick_cloud=pick_cloud)
        chosen = picker.run()
        if not chosen:
            return

        local_item = item if pick_cloud else chosen
        cloud_item = chosen if pick_cloud else item
        merged = self.storage.merge_books(local_item.book.book_id, cloud_item.book.book_id)
        if merged:
            self.cursor_pos = 0
            self.top_offset = 0
            self.reload_shelf()
            self.show_toast(f"已关联合并《{cloud_item.book.title}》← 《{local_item.book.title}》 ★", duration=4.0)

    def _idle_timeout(self) -> float:
        timeout = 2.0
        has_active = getattr(self.source_manager, "has_active_downloads", None)
        if callable(has_active) and has_active():
            timeout = 0.5
        if self.toast_msg and time.time() < self.toast_time:
            timeout = min(timeout, max(0.05, self.toast_time - time.time()))
        return timeout

    def run(self) -> None:
        """书架主循环"""
        try:
            while True:
                self.render()
                key = self.term.read_key(self._idle_timeout(), text_input=self.filter_mode)
                if not key:
                    continue

                cols, rows = self.term.get_size()
                header_lines = 3 if self.filter_mode else 1
                list_height = max(1, rows - 1 - header_lines)
                display_items = self._get_display_items()

                # 正在处于删除确认态
                if self.confirm_delete_id:
                    if key in ('y', 'Y'):
                        self.storage.remove_from_shelf(self.confirm_delete_id)
                        self.show_toast("已移出书架")
                        self.reload_shelf()
                    self.confirm_delete_id = None
                    continue

                # ── 无论哪种模式，物理上下键 100% 可用 ──
                if key == KEY_UP:
                    if self.cursor_pos > 0:
                        self.cursor_pos -= 1
                        self._adjust_scroll(list_height)
                    continue

                elif key == KEY_DOWN:
                    if display_items and self.cursor_pos < len(display_items) - 1:
                        self.cursor_pos += 1
                        self._adjust_scroll(list_height)
                    continue

                elif key == KEY_PGUP:
                    self.cursor_pos = max(0, self.cursor_pos - list_height)
                    self._adjust_scroll(list_height)
                    continue

                elif key == KEY_PGDN:
                    if display_items:
                        self.cursor_pos = min(len(display_items) - 1, self.cursor_pos + list_height)
                        self._adjust_scroll(list_height)
                    continue

                elif key == KEY_HOME:
                    self.cursor_pos = 0
                    self._adjust_scroll(list_height)
                    continue

                elif key == KEY_END:
                    if display_items:
                        self.cursor_pos = max(0, len(display_items) - 1)
                        self._adjust_scroll(list_height)
                    continue

                # ── 处于书架快速过滤模式 ──
                if self.filter_mode:
                    if key == KEY_ESC:
                        # ESC 退出过滤模式
                        self.filter_mode = False
                        self.filter_query = ""
                        self.filter_cursor = 0
                        self.cursor_pos = 0
                        self.top_offset = 0

                    elif key == KEY_ENTER:
                        # 选定当前过滤命中的书籍开始阅读
                        if display_items and 0 <= self.cursor_pos < len(display_items):
                            chosen = display_items[self.cursor_pos]
                            self._open_book_reader(chosen)

                    elif key == KEY_BACKSPACE and not self.filter_query:
                        # 已经删空，再按退格退出过滤模式
                        self.filter_mode = False
                        self.filter_cursor = 0

                    else:
                        new_q, new_cur, handled = apply_line_edit(
                            self.filter_query, self.filter_cursor, key
                        )
                        if handled:
                            if new_q != self.filter_query:
                                self.cursor_pos = 0
                                self.top_offset = 0
                            self.filter_query = new_q
                            self.filter_cursor = new_cur

                # ── 普通主书架模式 ──
                else:
                    # 只有在非过滤状态下按 'q' 才是退出程序，ESC 绝对不退出，绝不闪退！
                    if key == 'q':
                        break

                    elif key == KEY_ESC:
                        # 若存在活跃下载则打断，普通态绝不误触退出
                        has_active = getattr(self.source_manager, "has_active_downloads", None)
                        if callable(has_active) and has_active():
                            self.source_manager.cancel_all_downloads()
                            self.show_toast("已取消下载")
                            self.reload_shelf()

                    # Vim 键位上下选择
                    elif key == 'k':
                        if self.cursor_pos > 0:
                            self.cursor_pos -= 1
                            self._adjust_scroll(list_height)

                    elif key == 'j':
                        if self.cursor_pos < len(display_items) - 1:
                            self.cursor_pos += 1
                            self._adjust_scroll(list_height)

                    # 按 / 键：进入书架快速过滤模式
                    elif key == '/':
                        self.filter_mode = True
                        self.filter_query = ""
                        self.filter_cursor = 0
                        self.cursor_pos = 0
                        self.top_offset = 0

                    # 回车：进入断点续读
                    elif key == KEY_ENTER:
                        if display_items and 0 <= self.cursor_pos < len(display_items):
                            chosen = display_items[self.cursor_pos]
                            self._open_book_reader(chosen)

                    # 按 s：全网书源搜索下载
                    elif key == 's':
                        search = SearchView(self.term, self.source_manager, self.storage)
                        new_book = search.run()
                        self.reload_shelf()
                        if new_book:
                            shelf_item = self.storage.get_shelf_item(new_book.book_id)
                            if shelf_item:
                                self._open_book_reader(shelf_item)

                    # 按 c：换源 / 重新下载选中书籍（优先当前断点章节，首章落盘即进入阅读）
                    elif key == 'c':
                        if display_items and 0 <= self.cursor_pos < len(display_items):
                            item = display_items[self.cursor_pos]
                            res = self._switch_book_source(
                                item.book,
                                is_switch_source=True,
                                priority_index=item.last_chapter_index,
                            )
                            if res:
                                shelf_item = self.storage.get_shelf_item(item.book.book_id) or item
                                self._open_book_reader(shelf_item)
                            self.reload_shelf()

                    # 按 b：手动关联本地书与番茄云端书（解决书名不同导致的割裂）
                    elif key == 'b':
                        if display_items and 0 <= self.cursor_pos < len(display_items):
                            self._link_selected_book(display_items[self.cursor_pos])

                    # 按 L：官方账号扫码/Cookie登录
                    elif key in ('l', 'L'):
                        login_v = LoginView(self.term, self.auth)
                        changed = login_v.run()
                        if changed and self.auth.is_logged_in():
                            self.show_toast(f"登录成功: {self.auth.get_display_name()}，正在同步手机...")
                            self.sync_mobile()

                    # 按 S：一键同步手机端书架与进度
                    elif key == 'S':
                        self.sync_mobile()

                    # 按 d：移出书架
                    elif key == 'd':
                        if display_items and 0 <= self.cursor_pos < len(display_items):
                            self.confirm_delete_id = display_items[self.cursor_pos].book.book_id

                    # 按 t：查看选中书籍目录并跳转
                    elif key == 't':
                        if display_items and 0 <= self.cursor_pos < len(display_items):
                            item = display_items[self.cursor_pos]
                            chapters = self.storage.get_chapters_meta(item.book.book_id)
                            if not chapters or not self.storage.is_book_downloaded(item.book.book_id):
                                res = self._switch_book_source(item.book, is_switch_source=False)
                                if not res:
                                    continue
                                item.book, chapters = res

                            toc = TOCView(self.term, chapters, item.last_chapter_index)
                            chosen_idx = toc.run()
                            if chosen_idx is not None:
                                item.last_chapter_index = chosen_idx
                                item.line_offset = 0
                                self._open_book_reader(item)

                    # 按 r：从当前书源重新下载/更新章节
                    elif key == 'r':
                        if display_items and 0 <= self.cursor_pos < len(display_items):
                            item = display_items[self.cursor_pos]
                            if item.book.source_name and item.book.source_url:
                                sb = SourceBook(
                                    source_name=item.book.source_name,
                                    source_base_url="",
                                    book_url=item.book.source_url,
                                    title=item.book.title,
                                    author=item.book.author,
                                )
                                task = self.source_manager.start_download(sb, self.storage, item.book)
                                cancelled = False
                                while not task.done_event.is_set():
                                    if task.status == "fetching_toc":
                                        self.show_toast(
                                            f"正在从 [{item.book.source_name}] 获取《{item.book.title}》目录... [Esc取消]",
                                            duration=5.0,
                                        )
                                    else:
                                        self.show_toast(
                                            f"正在更新《{item.book.title}》 {task.done}/{task.total} ({task.percent}%) [Esc取消]",
                                            duration=5.0,
                                        )
                                    self.render()
                                    if task.done_event.wait(0.02):
                                        break
                                    k = self.term.read_key(0.06)
                                    if k in (KEY_ESC, "q"):
                                        self.source_manager.cancel_download(item.book.book_id)
                                        cancelled = True
                                        break
                                if cancelled:
                                    self.show_toast("已取消更新")
                                elif task.status == "done":
                                    self.show_toast(f"更新成功，当前全书共 {len(task.chapters)} 章")
                                elif task.status == "error":
                                    self.show_toast(f"更新失败: {task.error}")
                                self.reload_shelf()
                            else:
                                res = self._switch_book_source(item.book, is_switch_source=False)
                                if res:
                                    self.show_toast(f"《{item.book.title}》下载完成")
                                self.reload_shelf()
        finally:
            self.term.hide_cursor()
