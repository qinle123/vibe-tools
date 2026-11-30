from __future__ import annotations
import sys
import argparse
from typing import Optional

from .api import FanqieAPI
from .storage import StorageManager
from .auth import AuthManager
from .sources import SourceManager
from .sync import sync_bookshelf
from .ui.terminal import TerminalApp
from .ui.shelf_view import ShelfView
from .ui.search_view import SearchView
from .ui.reader_view import ReaderView
from .ui.login_view import LoginView
from .ui.download_view import DownloadView

__version__ = "0.1.1"

def headless_sync(api: FanqieAPI, storage: StorageManager, auth: AuthManager) -> None:
    """非交互式命令行书架与进度云端同步（并发极速拉取）"""
    if not auth.is_logged_in():
        print("提示：当前尚未登录番茄小说账号。")
        print("请运行 'fq login' 扫码登录或按 'fq login --cookie <cookie>' 导入账号。")
        return

    print(f"[*] 正在为用户 [{auth.get_display_name()}] 同步云端书架与阅读进度...")
    cookie_header = auth.get_cookie_header()
    try:
        def _on_progress(done: int, total: int) -> None:
            if done == 1:
                print(f"[*] 检测到 {total} 本手机端新增书籍，正在并发拉取元数据...")
            if done % 10 == 0 or done == total:
                print(f"    进度: {done}/{total}")

        res = sync_bookshelf(api, storage, cookie_header, on_fetch_progress=_on_progress)
        parts = [
            f"新增 {res.new_books} 本云端藏书",
            f"对齐 {res.downloaded_progress} 本手机进度",
            f"上传 {res.uploaded_progress} 本本地进度",
        ]
        if res.merged_books:
            parts.append(f"合并 {res.merged_books} 本同名本地书")
        if res.failed_books:
            parts.append(f"{res.failed_books} 本拉取失败")
        print(f"[✔] 同步成功！{'，'.join(parts)}。")
    except Exception as e:
        print(f"[✘] 同步失败: {e}")

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="fanqie",
        description="番茄小说 macOS 终端沉浸式命令行阅读器"
    )
    parser.add_argument("-v", "--version", action="version", version=f"fanqie-reader v{__version__}")
    
    subparsers = parser.add_subparsers(dest="command", help="子命令")

    # 搜索子命令
    search_parser = subparsers.add_parser("search", help="搜索小说")
    search_parser.add_argument("keyword", nargs="?", default="", help="小说关键词或作者")

    # 直接阅读子命令
    read_parser = subparsers.add_parser("read", help="直接阅读小说")
    read_parser.add_argument("book_id", help="番茄小说书籍 ID")

    # 查看书架
    shelf_parser = subparsers.add_parser("shelf", help="打开书架")

    # 登录子命令
    login_parser = subparsers.add_parser("login", help="番茄小说官方账号登录")
    login_parser.add_argument("--cookie", help="直接导入 Cookie 字符串进行登录")
    login_parser.add_argument("--logout", action="store_true", help="退出当前登录账号")
    login_parser.add_argument("--status", action="store_true", help="查看当前登录状态与用户信息")

    # 同步子命令
    sync_parser = subparsers.add_parser("sync", help="一键同步手机端书架与阅读进度")

    args = parser.parse_args()

    api = FanqieAPI()
    storage = StorageManager()
    auth = AuthManager()
    source_manager = SourceManager()

    # 处理纯命令行工具操作（无需占用全屏终端模式）
    if args.command == "login":
        if args.logout:
            auth.logout()
            print("[✔] 已成功注销当前账号。")
            return
        if args.status:
            if auth.is_logged_in():
                user = auth.fetch_user_profile() or {}
                print(f"[★] 登录状态: 已登录")
                print(f"    用户昵称: {user.get('user_name', '番茄读者')}")
                print(f"    用户 ID: {user.get('user_id', '未知')}")
            else:
                print("○ 当前未登录。运行 'fq login' 可扫码登录。")
            return
        if args.cookie:
            auth.set_cookie_str(args.cookie)
            user = auth.fetch_user_profile()
            print(f"[✔] Cookie 导入成功！当前用户: {auth.get_display_name()}")
            headless_sync(api, storage, auth)
            return

    if args.command == "sync":
        headless_sync(api, storage, auth)
        return

    # 全屏交互界面
    term = TerminalApp()

    try:
        term.enter_raw_mode()

        if args.command == "login":
            # 打开交互式扫码登录界面
            login_view = LoginView(term, auth)
            changed = login_view.run()
            if changed and auth.is_logged_in():
                # 登录成功，顺带打开书架
                shelf_view = ShelfView(term, api, storage, auth)
                shelf_view.sync_mobile()
                shelf_view.run()

        elif args.command == "search":
            search_view = SearchView(term, source_manager, storage, initial_query=args.keyword)
            chosen_book = search_view.run()
            if chosen_book:
                shelf_item = storage.get_shelf_item(chosen_book.book_id)
                if shelf_item:
                    shelf_view = ShelfView(term, api, storage, auth, source_manager=source_manager)
                    shelf_view._open_book_reader(shelf_item)
            else:
                shelf_view = ShelfView(term, api, storage, auth, source_manager=source_manager)
                shelf_view.run()

        elif args.command == "read":
            book_id = args.book_id
            shelf_item = storage.get_shelf_item(book_id)
            if not shelf_item:
                book = api.get_book_info(book_id)
                shelf_item = storage.add_to_shelf(book)

            shelf_view = ShelfView(term, api, storage, auth, source_manager=source_manager)
            shelf_view._open_book_reader(shelf_item)

        else:
            # 默认打开主书架界面
            shelf_view = ShelfView(term, api, storage, auth, source_manager=source_manager)
            shelf_view.run()

    except KeyboardInterrupt:
        pass
    finally:
        source_manager.cancel_all_downloads()
        term.restore_mode()

if __name__ == "__main__":
    main()
