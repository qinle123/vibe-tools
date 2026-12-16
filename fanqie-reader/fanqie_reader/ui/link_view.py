from __future__ import annotations
from typing import List, Optional

from ..models import ShelfItem
from ..text_engine import (
    str_visual_width, truncate_to_width, pad_to_width,
    apply_line_edit, slice_input_window,
)
from .terminal import (
    TerminalApp,
    RESET, BOLD, INVERSE,
    FG_GREEN, FG_CYAN, FG_YELLOW, FG_WHITE, FG_GRAY,
    BG_BLUE,
    KEY_UP, KEY_DOWN, KEY_PGUP, KEY_PGDN, KEY_HOME, KEY_END,
    KEY_ENTER, KEY_ESC, KEY_BACKSPACE,
)


class LinkBookView:
    """书架关联/合并选择器：将不同书名的本地书与番茄云端书绑定为同一本书"""

    def __init__(
        self,
        term: TerminalApp,
        source_item: ShelfItem,
        candidates: List[ShelfItem],
        pick_cloud: bool = True,
    ):
        self.term = term
        self.source_item = source_item
        self.candidates = candidates
        self.pick_cloud = pick_cloud
        self.query: str = ""
        self.query_cursor: int = 0
        self.cursor_pos: int = 0
        self.top_offset: int = 0
        self._last_render_state = None

    def _filtered(self) -> List[ShelfItem]:
        q = self.query.strip().lower()
        if not q:
            return self.candidates
        return [
            it for it in self.candidates
            if q in it.book.title.lower() or q in (it.book.author or "").lower()
        ]

    def _adjust_scroll(self, list_height: int, total: int) -> None:
        if total <= 0:
            self.cursor_pos = 0
            self.top_offset = 0
            return
        self.cursor_pos = max(0, min(self.cursor_pos, total - 1))
        if self.cursor_pos < self.top_offset:
            self.top_offset = self.cursor_pos
        elif self.cursor_pos >= self.top_offset + list_height:
            self.top_offset = self.cursor_pos - list_height + 1

    def render(self) -> None:
        cols, rows = self.term.get_size()
        cols, rows = max(1, cols), max(1, rows)
        safe_width = max(1, cols - 1)
        items = self._filtered()
        list_height = max(1, rows - 4)
        self._adjust_scroll(list_height, len(items))

        state = (cols, rows, self.query, self.query_cursor, self.cursor_pos, self.top_offset, len(items))
        if self._last_render_state == state:
            return

        role = "番茄云端书籍" if self.pick_cloud else "本地下载书籍"
        title = f" 🔗 为《{self.source_item.book.title}》选择要关联的{role}"
        hint = f"匹配 {len(items)} 本 "
        gap = max(1, safe_width - str_visual_width(title) - str_visual_width(hint))
        header = title + (" " * gap) + hint

        buf = ["\033[H"]
        buf.append(f"\033[K{INVERSE}{BOLD}{pad_to_width(truncate_to_width(header, safe_width), safe_width)}{RESET}\n")

        q_prefix = " 🔍 过滤书名/作者: "
        q_tip = "[直接输入过滤 | Enter确认合并 | ESC取消]"
        avail_q = max(4, safe_width - str_visual_width(q_prefix) - str_visual_width(q_tip) - 1)
        q_val, q_cursor_offset = slice_input_window(self.query, self.query_cursor, avail_q)
        q_gap = max(1, safe_width - str_visual_width(q_prefix) - str_visual_width(q_val) - str_visual_width(q_tip))
        buf.append(f"\033[K{q_prefix}{FG_YELLOW}{BOLD}{q_val}{RESET}{' ' * q_gap}{FG_GRAY}{q_tip}{RESET}\n")
        buf.append(f"\033[K{FG_GRAY}{'─' * safe_width}{RESET}\n")

        visible = items[self.top_offset : self.top_offset + list_height]
        for idx in range(list_height):
            if idx < len(visible):
                real_idx = self.top_offset + idx
                it = visible[idx]
                tag = "[番茄]" if it.is_cloud_book() else "[本地]"
                author = f" · {it.book.author}" if it.book.author else ""
                ch_info = it.last_chapter_title or f"第 {it.last_chapter_index + 1} 章"
                line = f" {real_idx + 1:2d}. {tag} 《{it.book.title}》{author}  ({ch_info})"
                line = pad_to_width(truncate_to_width(line, safe_width), safe_width)
                if real_idx == self.cursor_pos:
                    buf.append(f"\033[K{BG_BLUE}{FG_WHITE}{BOLD}{line}{RESET}\n")
                else:
                    color = FG_CYAN if it.is_cloud_book() else FG_YELLOW
                    line = line.replace(tag, f"{color}{tag}{RESET}", 1)
                    buf.append(f"\033[K{line}\n")
            else:
                buf.append("\033[K\n")

        footer = " [↑/↓]选择  [Enter]确认关联并合并缓存与进度  [Backspace]删字  [ESC]取消 "
        buf.append(f"\033[K{INVERSE}{pad_to_width(truncate_to_width(footer, safe_width), safe_width)}{RESET}\033[J")
        self.term.write("".join(buf))
        cur_col = min(safe_width, 1 + str_visual_width(q_prefix) + q_cursor_offset)
        self.term.move_cursor(cur_col, 2)
        self.term.show_cursor()
        self.term.flush()
        self._last_render_state = state

    def run(self) -> Optional[ShelfItem]:
        self.term.clear_screen()
        try:
            while True:
                self.render()
                key = self.term.read_key(timeout=0.5, text_input=True)
                if not key:
                    continue
                items = self._filtered()
                if key == KEY_ESC:
                    return None
                if key == KEY_ENTER:
                    if items and 0 <= self.cursor_pos < len(items):
                        return items[self.cursor_pos]
                    return None
                if key == KEY_UP:
                    self.cursor_pos = max(0, self.cursor_pos - 1)
                elif key == KEY_DOWN:
                    if items:
                        self.cursor_pos = min(len(items) - 1, self.cursor_pos + 1)
                elif key == KEY_PGUP:
                    self.cursor_pos = max(0, self.cursor_pos - 10)
                elif key == KEY_PGDN:
                    if items:
                        self.cursor_pos = min(len(items) - 1, self.cursor_pos + 10)
                elif key == KEY_HOME:
                    self.cursor_pos = 0
                elif key == KEY_END:
                    if items:
                        self.cursor_pos = len(items) - 1
                else:
                    new_q, new_cur, handled = apply_line_edit(self.query, self.query_cursor, key)
                    if handled:
                        if new_q != self.query:
                            self.cursor_pos = 0
                            self.top_offset = 0
                        self.query = new_q
                        self.query_cursor = new_cur
        finally:
            self.term.hide_cursor()
