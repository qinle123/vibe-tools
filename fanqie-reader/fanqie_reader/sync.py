from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .models import ShelfItem
from .storage import StorageManager


@dataclass
class SyncResult:
    """Summary of a bookshelf and reading progress sync run."""

    new_books: int = 0
    failed_books: int = 0
    merged_books: int = 0
    downloaded_progress: int = 0
    uploaded_progress: int = 0


def _norm_meta(text: str) -> str:
    return re.sub(r"[\s·•:：\-_《》()（）\[\]【】，,。.!！?？]", "", text or "").lower()


def _auto_merge_matching_books(storage: StorageManager, cloud_ids_set: set[str]) -> int:
    """Merge local_* books into matching cloud shelf books by normalized title (+author)."""
    items = storage.load_shelf()
    cloud_items: List[ShelfItem] = [
        it for it in items
        if not it.book.book_id.startswith("local_")
        and (it.book.book_id in cloud_ids_set or it.is_cloud_book())
    ]
    local_items: List[ShelfItem] = [
        it for it in items if it.book.book_id.startswith("local_")
    ]
    if not cloud_items or not local_items:
        return 0

    merged = 0
    for loc in local_items:
        loc_title = _norm_meta(loc.book.title)
        if not loc_title:
            continue
        loc_author = _norm_meta(loc.book.author)

        match_target: Optional[ShelfItem] = None
        for cld in cloud_items:
            cld_title = _norm_meta(cld.book.title)
            if cld_title != loc_title:
                continue
            cld_author = _norm_meta(cld.book.author)
            if loc_author and cld_author:
                if loc_author != cld_author and loc_author not in cld_author and cld_author not in loc_author:
                    continue
            match_target = cld
            break

        if match_target and storage.merge_books(loc.book.book_id, match_target.book.book_id):
            merged += 1
    return merged


def upload_item_progress(api: Any, cookie_header: str, item: ShelfItem) -> bool:
    """Upload a single cloud shelf book's local reading progress to Fanqie."""
    if not cookie_header or not item.is_cloud_book():
        return False
    if item.last_read_time <= 0:
        return False
    if not hasattr(api, "update_cloud_progress"):
        return False

    book_id = item.book.book_id
    item_id = item.last_chapter_id
    ch_index = item.last_chapter_index

    if hasattr(api, "resolve_official_chapter"):
        resolved = api.resolve_official_chapter(
            book_id=book_id,
            chapter_index=item.last_chapter_index,
            chapter_title=item.last_chapter_title,
            current_item_id=item.last_chapter_id,
        )
        if not resolved:
            return False
        item_id, ch_index = resolved
    elif not (item_id and str(item_id).isdigit()):
        return False

    try:
        return bool(
            api.update_cloud_progress(
                cookie_header=cookie_header,
                book_id=book_id,
                item_id=item_id,
                chapter_index=ch_index,
                read_timestamp=item.last_read_time,
                genre_type=item.book.media_genre,
            )
        )
    except Exception:
        return False


def sync_bookshelf(
    api: Any,
    storage: StorageManager,
    cookie_header: str,
    on_fetch_progress: Optional[Callable[[int, int], None]] = None,
) -> SyncResult:
    """Sync cloud bookshelf metadata and bidirectional reading progress."""
    result = SyncResult()
    cloud_books = api.get_cloud_bookshelf(cookie_header)
    cloud_progress = api.get_cloud_progress(cookie_header)
    storage.apply_cloud_shelf_order(cloud_books)

    pos_map: Dict[str, Dict[str, Any]] = {
        str(p.get("book_id")): p for p in cloud_progress if p.get("book_id")
    }

    shelf_items = storage.load_shelf()
    existing_ids = {it.book.book_id for it in shelf_items}
    cloud_ids = list(
        dict.fromkeys(
            str(r.get("book_id", "")) for r in cloud_books if str(r.get("book_id", ""))
        )
    )
    cloud_ids_set = set(cloud_ids)
    cloud_times: Dict[str, float] = {}
    for row in cloud_books:
        book_id = str(row.get("book_id", ""))
        if book_id:
            cloud_times[book_id] = max(
                cloud_times.get(book_id, 0.0),
                float(row.get("last_operate_time", 0) or 0),
            )

    to_fetch_ids = [book_id for book_id in cloud_ids if book_id not in existing_ids]
    total_to_fetch = len(to_fetch_ids)
    if total_to_fetch > 0:
        completed_count = 0
        with ThreadPoolExecutor(max_workers=8) as executor:
            future_to_id = {
                executor.submit(api.get_book_info, bid): bid for bid in to_fetch_ids
            }
            for future in as_completed(future_to_id):
                completed_count += 1
                try:
                    book = future.result()
                    storage.add_to_shelf(
                        book,
                        added_at=cloud_times.get(book.book_id),
                        in_cloud_shelf=True,
                    )
                    result.new_books += 1
                except Exception:
                    result.failed_books += 1
                if on_fetch_progress:
                    on_fetch_progress(completed_count, total_to_fetch)

    result.merged_books = _auto_merge_matching_books(storage, cloud_ids_set)

    # Align progress: download newer cloud progress; upload newer local progress for cloud shelf books only.
    latest_items = {it.book.book_id: it for it in storage.load_shelf()}
    for b_id, item in latest_items.items():
        p_info = pos_map.get(b_id)
        in_remote_shelf = b_id in cloud_ids_set

        if in_remote_shelf:
            c_time = float(p_info.get("read_timestamp", 0) or 0) if p_info else 0.0
            c_item_id = str(p_info.get("item_id", "")) if p_info else ""
            if (
                item.last_read_time > c_time
                and item.last_read_time > 0
                and (item.last_chapter_id or item.last_chapter_index > 0 or item.last_chapter_title)
            ):
                if upload_item_progress(api, cookie_header, item):
                    result.uploaded_progress += 1
                continue

        if not p_info:
            continue

        c_item_id = str(p_info.get("item_id", ""))
        if not c_item_id:
            continue
        c_index = int(p_info.get("index", 0) or 0)
        c_time = float(p_info.get("read_timestamp", 0) or 0)

        chapters = storage.get_chapters_meta(b_id)
        if chapters:
            matched_index = next(
                (i for i, ch in enumerate(chapters) if ch.item_id == c_item_id),
                None,
            )
            if matched_index is not None:
                c_index = matched_index
        ch_title = f"第 {c_index + 1} 章"
        if chapters and 0 <= c_index < len(chapters):
            ch_title = chapters[c_index].title

        if storage.update_cloud_progress(b_id, c_index, c_item_id, ch_title, c_time):
            result.downloaded_progress += 1

    return result
