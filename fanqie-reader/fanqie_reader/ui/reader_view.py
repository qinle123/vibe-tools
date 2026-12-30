from __future__ import annotations
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..models import Book, Chapter
from ..storage import StorageManager
from ..sources import SourceManager
from ..text_engine import (
    TextLayoutEngine, str_visual_width, truncate_to_width, pad_to_width, sanitize_terminal_text,
)
from .terminal import (
    TerminalApp,
    RESET, BOLD, DIM, INVERSE,
    FG_GREEN, FG_CYAN, FG_YELLOW, FG_WHITE, FG_GRAY, FG_MAGENTA, FG_RED,
    BG_BLACK, BG_DARK_GRAY, BG_BLUE, BG_CYAN, BG_YELLOW, BG_SOFT,
    KEY_UP, KEY_DOWN, KEY_PGUP, KEY_PGDN, KEY_HOME, KEY_END,
    KEY_ENTER, KEY_ESC, KEY_BACKSPACE, FG_BLACK
)
from .toc_view import TOCView

class ReaderView:
    """沉浸式终端小说阅读器核心引擎"""

    WIDTH_PRESETS = [65, 80, 100]

    def __init__(
        self,
        term: TerminalApp,
        storage: StorageManager,
        book: Book,
        chapters: List[Chapter],
        initial_chapter_index: int = 0,
        initial_line_offset: int = 0,
        source_manager: Optional[SourceManager] = None,
        on_switch_source: Optional[Callable[[Book], Optional[Tuple[Book, List[Chapter]]]]] = None,
    ):
        self.term = term
        self.storage = storage
        self.source_manager = source_manager
        self.on_switch_source = on_switch_source
        self.book = book
        self.chapters = chapters
        progress_item = storage.get_shelf_item(book.book_id)
        chapter_id_index = next((i for i, chapter in enumerate(chapters) if progress_item and chapter.item_id == progress_item.last_chapter_id), None)
        if chapter_id_index is not None:
            initial_chapter_index = chapter_id_index
        self.chapter_index = max(0, min(initial_chapter_index, len(chapters) - 1)) if chapters else 0
        self.line_offset = max(0, initial_line_offset)

        self.width_idx = 1  # 默认 80 宽
        self.layout_engine = TextLayoutEngine(self.WIDTH_PRESETS[self.width_idx])

        # 当前章节正文排版行
        self.current_title: str = ""
        self.formatted_lines: List[str] = []
        self._layout_source: Optional[Tuple[str, str]] = None
        self._layout_is_error = False
        self._last_frame = None
        self._last_frame_size = None
        self._last_render_state = None
        self._layout_version: int = 0
        self._rendered_lines_cache: Dict[int, str] = {}
        self._rendered_cache_key: Optional[Tuple[int, int, int]] = None
        self._last_winch_epoch: int = getattr(term, "winch_epoch", 0)
        self.loading: bool = False
        self.toast_message: str = ""
        self.toast_time: float = 0.0
        self.highlight_line: Optional[int] = None
        self.highlight_until: float = 0.0
        self.zen_mode: bool = False
        self._progress_dirty: bool = False
        self._last_save_time: float = 0.0

        # 后台预加载线程
        self.prefetch_thread: Optional[threading.Thread] = None
        self._prefetch_lock = threading.Lock()
        self._prefetching_ids: Set[str] = set()

    def show_toast(self, msg: str, duration: float = 2.0) -> None:
        self.toast_message = msg
        self.toast_time = time.time() + duration

    def _update_layout(self, cols: int, *, force: bool = False, preserve_position: bool = True) -> None:
        """窗口/列宽改变时重排一次，以正文字符位置保留阅读锚点。"""
        margin = 4 if cols >= 48 else 2
        width = min(self.WIDTH_PRESETS[self.width_idx], max(2, cols - margin))
        if not force and width == self.layout_engine.content_width:
            return
        anchor = sum(len(line.strip()) for line in self.formatted_lines[:self.line_offset])
        self.layout_engine.set_content_width(width)
        if self._layout_source is None:
            return
        title, content = self._layout_source
        if self._layout_is_error:
            self.formatted_lines = [
                line for paragraph in content.splitlines()
                for line in self.layout_engine.wrap_paragraph(paragraph)
            ]
        else:
            self.formatted_lines = self.layout_engine.layout_chapter(title, content)
        self._layout_version += 1
        self._rendered_lines_cache.clear()
        if preserve_position:
            consumed = 0
            for index, line in enumerate(self.formatted_lines):
                length = len(line.strip())
                if consumed + length > anchor:
                    self.line_offset = index
                    break
                consumed += length
            else:
                self.line_offset = max(0, len(self.formatted_lines) - 1)
        self.highlight_line = None

    def _fetch_chapter_content(self, ch_idx: int) -> Tuple[str, str]:
        """获取章节内容（优先从本地离线缓存读，缺失时尝试从绑定书源补拉）"""
        if not (0 <= ch_idx < len(self.chapters)):
            return "", ""

        target_ch = self.chapters[ch_idx]
        cached = self.storage.get_chapter_cache(self.book.book_id, target_ch.item_id)
        if cached and cached[1].strip():
            return cached

        if self.source_manager and self.book.source_name and target_ch.source_url:
            rule = self.source_manager.get_rule_by_name(self.book.source_name)
            if rule:
                title, content = self.source_manager.fetch_chapter_content(rule, target_ch.source_url)
                if not title:
                    title = target_ch.title
                if content.strip():
                    self.storage.save_chapter_cache(self.book.book_id, target_ch.item_id, title, content)
                    return title, content

        raise RuntimeError("本章尚未下载到本地，请按 [c] 换源或重新下载本书。")

    def _prefetch_next_chapter(self) -> None:
        """后台异步预加载下一章（已缓存或正在预加载时跳过，避免重复线程与 IO）"""
        next_idx = self.chapter_index + 1
        if not (0 <= next_idx < len(self.chapters)):
            return
        next_ch = self.chapters[next_idx]
        if self.storage.has_chapter_cache(self.book.book_id, next_ch.item_id):
            return
        with self._prefetch_lock:
            if next_ch.item_id in self._prefetching_ids:
                return
            self._prefetching_ids.add(next_ch.item_id)

        def _worker():
            try:
                self._fetch_chapter_content(next_idx)
            except Exception:
                pass
            finally:
                with self._prefetch_lock:
                    self._prefetching_ids.discard(next_ch.item_id)

        self.prefetch_thread = threading.Thread(target=_worker, daemon=True)
        self.prefetch_thread.start()

    def load_current_chapter(self, reset_offset: bool = False, to_end: bool = False) -> None:
        """载入当前章节并进行中文智能折行排版"""
        if not self.chapters:
            self._layout_source = None
            self.formatted_lines = ["当前书籍无可用章节。"]
            self._layout_version += 1
            self._rendered_lines_cache.clear()
            return

        self.loading = True
        self.render()
        loaded = False

        try:
            title, content = self._fetch_chapter_content(self.chapter_index)
            self.current_title = title or self.chapters[self.chapter_index].title
            self._layout_source = (self.current_title, content)
            self._layout_is_error = False
            loaded = True
        except Exception as e:
            self.current_title = self.chapters[self.chapter_index].title
            error_lines = [
                "",
                "章节正文暂不可用",
                str(e),
                "按 'c' 切换书源并下载，或按 'r' 重试拉取本章。",
                "也可按 '[' / ']' 切换章节，按 'q' 返回书架。",
                ""
            ]
            self._layout_source = (self.current_title, "\n".join(error_lines))
            self._layout_is_error = True

        cols, term_rows = self.term.get_size()
        self._update_layout(cols, force=True, preserve_position=False)

        self.loading = False

        if reset_offset:
            self.line_offset = 0
        elif to_end:
            content_rows = max(1, term_rows - 2)
            self.line_offset = max(0, len(self.formatted_lines) - content_rows)
        self.line_offset = min(self.line_offset, max(0, len(self.formatted_lines) - max(1, term_rows - 2)))

        if loaded:
            self._prefetch_next_chapter()
            self.save_current_progress()

    def save_current_progress(self) -> None:
        """保存本地断点续读记录"""
        self._progress_dirty = False
        self._last_save_time = time.monotonic()
        if not self.chapters or not (0 <= self.chapter_index < len(self.chapters)):
            return

        cur_ch = self.chapters[self.chapter_index]
        self.storage.update_progress(
            book_id=self.book.book_id,
            chapter_index=self.chapter_index,
            chapter_id=cur_ch.item_id,
            chapter_title=self.current_title or cur_ch.title,
            line_offset=self.line_offset,
            book=self.book
        )

    def _mark_progress_dirty(self) -> None:
        """标记阅读进度待保存，延后到空闲停顿时写盘，避免连续翻行卡顿。"""
        self._progress_dirty = True

    def _flush_progress_if_dirty(self) -> None:
        if self._progress_dirty:
            self.save_current_progress()

    def scroll_half_page(self, direction: int) -> None:
        _, rows = self.term.get_size()
        content_rows = max(1, rows - 2)
        max_offset = max(0, len(self.formatted_lines) - content_rows)
        previous_offset = self.line_offset
        step = max(1, content_rows // 2)
        if direction > 0:
            self.line_offset = min(max_offset, previous_offset + step)
            target_line = min(len(self.formatted_lines) - 1, previous_offset + content_rows)
        else:
            self.line_offset = max(0, previous_offset - step)
            target_line = previous_offset
        if self.line_offset != previous_offset:
            self.highlight_line = target_line
            self.highlight_until = time.monotonic() + 1.2
            self._mark_progress_dirty()

    def _get_download_status(self) -> Optional[Tuple[str, int, int, int]]:
        """返回当前书籍活跃下载任务的 (status, done, total, failed)；完成或无任务时返回 None。"""
        if not self.source_manager:
            return None
        getter = getattr(self.source_manager, "get_download_task", None)
        if not callable(getter):
            return None
        task = getter(self.book.book_id)
        if task is None:
            return None
        status = getattr(task, "status", None)
        if status not in ("fetching_toc", "downloading"):
            return None
        lock = getattr(task, "_lock", None)
        if lock is not None:
            with lock:
                if task.status not in ("fetching_toc", "downloading") or task.cancel_event.is_set():
                    return None
                return (task.status, task.done, task.total, task.failed)
        return (status, int(getattr(task, "done", 0)), int(getattr(task, "total", 0)), int(getattr(task, "failed", 0)))

    @staticmethod
    def _compose_bar(left: str, right: str, width: int) -> str:
        left = sanitize_terminal_text(left)
        right = truncate_to_width(sanitize_terminal_text(right), width)
        budget = max(0, width - str_visual_width(right) - 1)
        left = truncate_to_width(left, budget, ellipsis="…")
        return left + " " * max(0, width - str_visual_width(left + right)) + right

    def render(self) -> None:
        """按固定屏幕行绘制，只更新变化的行；不触发终端换行/滚屏。"""
        cols, rows = self.term.get_size()
        cols, rows = max(1, cols), max(1, rows)
        # 留出右边界，避免终端最后一列的自动换行状态。
        safe_width = cols - 1
        now_wall = time.time()
        active_toast = self.toast_message if (self.toast_message and now_wall < self.toast_time) else ""
        show_bars = not self.zen_mode
        show_bottom = show_bars or bool(active_toast)
        reserved_rows = (1 if show_bars else 0) + (1 if (rows > 1 and show_bottom) else 0)
        content_rows = max(0, rows - reserved_rows)
        if not self.loading:
            self._update_layout(cols)
            self.line_offset = min(self.line_offset, max(0, len(self.formatted_lines) - max(1, content_rows)))
        if self.highlight_line is not None and time.monotonic() >= self.highlight_until:
            self.highlight_line = None

        in_shelf = self.storage.is_in_shelf(self.book.book_id)
        dl_status = self._get_download_status()
        clock_str = time.strftime('%H:%M')
        winch_epoch = getattr(self.term, "winch_epoch", 0)
        if winch_epoch != self._last_winch_epoch:
            self._last_frame = None
            self._last_winch_epoch = winch_epoch
        render_state = (
            cols,
            rows,
            winch_epoch,
            self.loading,
            self.line_offset,
            self.chapter_index,
            self.width_idx,
            self.zen_mode,
            self.layout_engine.indent_paragraphs,
            in_shelf,
            dl_status,
            active_toast,
            self.highlight_line,
            clock_str,
            self.book.book_id,
            self.book.source_name,
            self.current_title,
            len(self.formatted_lines),
            self._layout_version,
            id(self._layout_source),
        )
        if self._last_frame is not None and self._last_render_state == render_state:
            return

        frame = []
        if show_bars:
            cur_title = self.current_title or (self.chapters[self.chapter_index].title if self.chapters else "")
            vol_info = f"[{self.chapters[self.chapter_index].volume_name}] " if self.chapters and self.chapters[self.chapter_index].volume_name else ""
            top_bar = self._compose_bar(
                f" {self.book.title} ❯ {vol_info}{cur_title}",
                f" {clock_str} ", safe_width,
            )
            frame.append((top_bar, BG_SOFT + FG_WHITE))

        cache_key = (cols, self.layout_engine.content_width, self._layout_version)
        if self._rendered_cache_key != cache_key:
            self._rendered_lines_cache.clear()
            self._rendered_cache_key = cache_key

        for index in range(content_rows):
            line_index = self.line_offset + index
            text, style = "", ""
            if self.loading:
                if index == content_rows // 2:
                    text = truncate_to_width("正在获取正文并解密排版中...", safe_width)
                    text = " " * max(0, (safe_width - str_visual_width(text)) // 2) + text
                    style = FG_YELLOW
                    text = truncate_to_width(sanitize_terminal_text(text), safe_width)
            elif line_index < len(self.formatted_lines):
                cached_line = self._rendered_lines_cache.get(line_index)
                if cached_line is None:
                    centered = self.layout_engine.pad_line_to_center(self.formatted_lines[line_index], cols)
                    cached_line = truncate_to_width(sanitize_terminal_text(centered), safe_width)
                    self._rendered_lines_cache[line_index] = cached_line
                text = cached_line
                if line_index == self.highlight_line:
                    style = BG_YELLOW + FG_BLACK
            frame.append((text, style))

        if rows > 1 and show_bottom:
            if active_toast:
                bottom_bar = pad_to_width(truncate_to_width(sanitize_terminal_text(f" ✔ {active_toast}"), safe_width), safe_width)
                bottom_style = BG_SOFT + FG_GREEN
            else:
                total_lines = len(self.formatted_lines)
                end = min(total_lines, self.line_offset + content_rows)
                percent = int(end / max(1, total_lines) * 100)
                chapter = f"{self.chapter_index + 1}/{len(self.chapters)}"
                left = f" 章节:{chapter} 行:{end}/{total_lines} {percent}%"
                if dl_status is not None:
                    d_state, d_done, d_total, _d_failed = dl_status
                    if d_state == "fetching_toc":
                        dl_hint = "下载:目录中"
                    elif d_total > 0:
                        dl_hint = f"下载:{d_done}/{d_total}"
                    else:
                        dl_hint = "下载中"
                    left = f"{left} · {dl_hint}"
                right = "[t]目录 [w]宽 [i]缩进 [z]沉浸 [?]帮助 [Esc]返回 "
                if str_visual_width(left + right) + 1 > safe_width:
                    right = "[t]目录 [z]沉浸 [?]帮助 "
                if str_visual_width(left + right) + 1 > safe_width:
                    right = "[?]帮助 "
                if safe_width < 48:
                    if dl_status is not None:
                        d_state, d_done, d_total, _d_failed = dl_status
                        dl_short = "目录中" if d_state == "fetching_toc" else (f"{d_done}/{d_total}" if d_total > 0 else "下载中")
                        left, right = f" {chapter} {percent}% ↓{dl_short}", "[?]帮助 "
                    else:
                        left, right = f" {chapter} {percent}%", "[?]帮助 "
                bottom_bar = self._compose_bar(left, right, safe_width)
                bottom_style = BG_SOFT + FG_GRAY
            frame.append((bottom_bar, bottom_style))

        previous = self._last_frame if self._last_frame_size == (cols, rows) else None
        buffer = []
        for index, (text, style) in enumerate(frame):
            if previous is None or previous[index] != (text, style):
                # 先写内容再清理行尾，避免整行先擦除产生空白闪烁。
                buffer.append(f"\033[{index + 1};1H{RESET}{style}{text}\033[K{RESET}")
        if buffer:
            self.term.write("".join(buffer))
            self.term.flush()
        self._last_frame = frame
        self._last_frame_size = (cols, rows)
        self._last_render_state = render_state

    def show_help_modal(self) -> None:
        """显示按键帮助浮层"""
        help_lines = [
            "↓ / ↑ 或 j / k：向下 / 向上滚动 1 行",
            "Space / PgDown：向下翻页",
            "b / PgUp：向上翻页",
            "d / u：向下 / 向上翻半屏",
            "g / Home：本章开头；G / End：本章末尾",
            "h / l：上一章 / 下一章",
            "t：查看并搜索目录",
            "w：切换列宽 (65/80/100)，按窗口自动适配",
            "i：切换段落首行全角缩进",
            "z：切换沉浸模式（隐藏顶栏和底栏）",
            "a：加入 / 移出本地书架",
            "c：切换下载书源（换源重下）",
            "r：重新拉取本章正文",
            "q / Esc：退出阅读并保存断点",
        ]
        offset = 0
        previous = None
        while True:
            cols, rows = self.term.get_size()
            cols, rows = max(1, cols), max(1, rows)
            width, height = cols - 1, max(1, rows - 2)
            engine = TextLayoutEngine(max(2, width))
            lines = [line for entry in help_lines for line in engine.wrap_paragraph(entry)]
            offset = min(offset, max(0, len(lines) - height))
            state = (cols, rows, offset)
            if state != previous:
                visible = [" 快捷键帮助"] + lines[offset:offset + max(0, rows - 2)]
                visible += [""] * (max(1, rows - 1) - len(visible))
                if rows > 1:
                    visible.append(" ↑/↓ 翻阅帮助；其他键关闭")
                self.term.write("".join(
                    f"\033[{index + 1};1H{RESET}{BG_BLUE}{FG_WHITE}{truncate_to_width(text, width)}\033[K{RESET}"
                    for index, text in enumerate(visible)
                ))
                self.term.flush()
                previous = state
            key = self.term.read_key(0.1)
            if key in (KEY_DOWN, 'j', KEY_PGDN):
                offset = min(max(0, len(lines) - height), offset + (height if key == KEY_PGDN else 1))
            elif key in (KEY_UP, 'k', KEY_PGUP):
                offset = max(0, offset - (height if key == KEY_PGUP else 1))
            elif key:
                break
        self._last_frame = None
        self.render()

    def _idle_timeout(self) -> float:
        timeout = 2.0
        if self._get_download_status() is not None:
            timeout = min(timeout, 0.25)
        if self.toast_message and time.time() < self.toast_time:
            timeout = min(timeout, max(0.05, self.toast_time - time.time()))
        if self.highlight_line is not None:
            timeout = min(timeout, max(0.05, self.highlight_until - time.monotonic()))
        if self._progress_dirty:
            timeout = min(timeout, 0.8)
        return timeout

    def run(self) -> None:
        """主阅读事件循环"""
        try:
            self.load_current_chapter(reset_offset=(self.line_offset == 0))

            while True:
                self.render()
                key = self.term.read_key(self._idle_timeout())
                if not key:
                    self._flush_progress_if_dirty()
                    continue
                if (
                    self._progress_dirty
                    and time.monotonic() - self._last_save_time >= 5.0
                    and not getattr(self.term, "has_pending_input", lambda: False)()
                ):
                    self._flush_progress_if_dirty()

                cols, rows = self.term.get_size()
                reserved_rows = 0 if self.zen_mode else (2 if rows > 1 else 1)
                content_rows = max(1, rows - reserved_rows)
                max_offset = max(0, len(self.formatted_lines) - content_rows)

                # 退出阅读
                if key in ('q', KEY_ESC):
                    break

                # 方向键只滚动正文，到边界后保持当前章节。
                elif key in ('j', KEY_DOWN):
                    if self.line_offset < max_offset:
                        self.line_offset += 1
                        self._mark_progress_dirty()

                # 上滚单行
                elif key in ('k', KEY_UP):
                    if self.line_offset > 0:
                        self.line_offset -= 1
                        self._mark_progress_dirty()

                # 向下翻页 (Space / PageDown)
                elif key == 'd':
                    self.scroll_half_page(1)

                # 向上半屏
                elif key == 'u':
                    self.scroll_half_page(-1)

                # 向下翻页 (Space / PageDown)
                elif key in (' ', KEY_PGDN):
                    if self.line_offset < max_offset:
                        # 保留 2 行上下文
                        step = max(1, content_rows - 2)
                        self.line_offset = min(max_offset, self.line_offset + step)
                        self._mark_progress_dirty()

                # 向上翻页 (b / PageUp)
                elif key in ('b', KEY_PGUP):
                    if self.line_offset > 0:
                        step = max(1, content_rows - 2)
                        self.line_offset = max(0, self.line_offset - step)
                        self._mark_progress_dirty()

                # 跳到本章开头
                elif key in ('g', KEY_HOME):
                    self.line_offset = 0
                    self._mark_progress_dirty()

                # 跳到本章结尾
                elif key in ('G', KEY_END):
                    self.line_offset = max_offset
                    self._mark_progress_dirty()

                # h / l 在章节间前后移动，方向键始终只控制正文滚动。
                elif key in ('h', '['):
                    if self.chapter_index > 0:
                        self.chapter_index -= 1
                        self.show_toast(f"切换至: 第 {self.chapter_index + 1} 章")
                        self.load_current_chapter(reset_offset=True)
                    else:
                        self.show_toast("已经是第一章了")

                # 切下一章
                elif key in ('l', ']'):
                    if self.chapter_index < len(self.chapters) - 1:
                        self.chapter_index += 1
                        self.show_toast(f"切换至: 第 {self.chapter_index + 1} 章")
                        self.load_current_chapter(reset_offset=True)
                    else:
                        self.show_toast("已经是最新章节了")

                # 切换宽度
                elif key == 'w':
                    self.width_idx = (self.width_idx + 1) % len(self.WIDTH_PRESETS)
                    self._update_layout(cols)
                    self.show_toast(f"排版列宽: {self.WIDTH_PRESETS[self.width_idx]}，当前窗口使用 {self.layout_engine.content_width} 列")
                    self.line_offset = min(self.line_offset, max(0, len(self.formatted_lines) - content_rows))
                    self.save_current_progress()

                # 切换段首缩进
                elif key == 'i':
                    self.layout_engine.indent_paragraphs = not self.layout_engine.indent_paragraphs
                    self._update_layout(cols, force=True)
                    state_label = "开启" if self.layout_engine.indent_paragraphs else "关闭"
                    self.show_toast(f"段首缩进已{state_label}")
                    self.line_offset = min(self.line_offset, max(0, len(self.formatted_lines) - content_rows))
                    self.save_current_progress()

                # 切换沉浸模式
                elif key == 'z':
                    self.zen_mode = not self.zen_mode
                    self._last_frame = None
                    self.show_toast("已进入沉浸阅读（按 [z] 恢复状态栏）" if self.zen_mode else "已恢复状态栏")

                # 加入/移出书架
                elif key == 'a':
                    if self.storage.is_in_shelf(self.book.book_id):
                        self.storage.remove_from_shelf(self.book.book_id)
                        self.show_toast("已从书架移除")
                    else:
                        self.storage.add_to_shelf(self.book)
                        self.save_current_progress()
                        self.show_toast("已成功加入书架 ★")

                # 重新加载
                elif key == 'r':
                    if not self.chapters:
                        continue
                    self.show_toast("重新加载当前章...")
                    cur_ch = self.chapters[self.chapter_index]
                    cache_file = self.storage.cache_dir / self.book.book_id / f"{cur_ch.item_id}.txt"
                    if cache_file.exists():
                        cache_file.unlink(missing_ok=True)
                    self.load_current_chapter(reset_offset=False)

                # 切换书源（换源）
                elif key == 'c':
                    if self.on_switch_source:
                        switched = self.on_switch_source(self.book)
                        self._last_frame = None
                        if switched:
                            new_book, new_chapters = switched
                            self.book = new_book
                            self.chapters = new_chapters
                            self.chapter_index = min(self.chapter_index, max(0, len(new_chapters) - 1))
                            self.load_current_chapter(reset_offset=False)
                            self.show_toast(f"已切换书源: {new_book.source_name}")
                    else:
                        self.show_toast("当前模式不支持换源")

                # 打开目录
                elif key == 't':
                    toc = TOCView(self.term, self.chapters, self.chapter_index)
                    chosen_idx = toc.run()
                    self._last_frame = None
                    if chosen_idx is not None and chosen_idx != self.chapter_index:
                        self.chapter_index = chosen_idx
                        self.show_toast(f"跳转至: 第 {self.chapter_index + 1} 章")
                        self.load_current_chapter(reset_offset=True)

                # 帮助
                elif key in ('?', '/'):
                    self.show_help_modal()
        finally:
            # q/Esc、Ctrl-C、异常退出都先保存本地断点进度。
            self.save_current_progress()
