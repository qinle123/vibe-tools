from __future__ import annotations
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup, Tag

from .models import Book, Chapter, SourceBook
from .storage import StorageManager

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_DATA_DIR = Path(__file__).resolve().parent / "data"
BUILTIN_SOURCES_FILE = _DATA_DIR / "book_sources.json"


def _decode_html(raw: bytes, content_type: str = "") -> str:
    """Decode HTML bytes using HTTP header, meta charset, or UTF-8/GB18030 fallback."""
    match = re.search(r"charset=([a-zA-Z0-9_-]+)", content_type, re.IGNORECASE)
    if match:
        enc = match.group(1).strip().strip("\"'")
        try:
            return raw.decode(enc, errors="replace")
        except LookupError:
            pass

    head = raw[:4096].decode("ascii", errors="ignore")
    meta_match = re.search(r'charset=["\']?([a-zA-Z0-9_-]+)', head, re.IGNORECASE)
    if meta_match:
        enc = meta_match.group(1).strip()
        try:
            return raw.decode(enc, errors="replace")
        except LookupError:
            pass

    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _split_selector_and_js(expr: str) -> Tuple[str, str, str]:
    """Split 'css@attr@js:...' into (css_selector, attr_name, js_expr)."""
    if not expr:
        return "", "", ""
    js_part = ""
    if "@js:" in expr:
        expr, js_part = expr.split("@js:", 1)
    attr_part = ""
    if "@" in expr:
        expr, attr_part = expr.rsplit("@", 1)
    return expr.strip(), attr_part.strip(), js_part.strip()


def _apply_simple_js(value: str, js_expr: str) -> str:
    """Apply common so-novel @js transforms without a JS engine."""
    if not js_expr or not value:
        return value
    # e.g. r=r.replace(/^\[[^\]]*\]/,'') or r.replace(/[^：]*：/,'')
    for m in re.finditer(r"r\.replace\(/(.+?)/([gimsuy]*),\s*['\"](.*?)['\"]\)", js_expr):
        pattern, flags_str, repl = m.group(1), m.group(2), m.group(3)
        flags = re.IGNORECASE if "i" in flags_str else 0
        try:
            value = re.sub(pattern, repl, value, count=0 if "g" in flags_str else 1, flags=flags)
        except re.error:
            pass
    # e.g. r='http://www.mcxs.la'+r
    prefix_m = re.search(r"r\s*=\s*['\"]([^'\"]+)['\"]\s*\+\s*r", js_expr)
    if prefix_m and not value.startswith("http"):
        value = prefix_m.group(1) + value
    return value.strip()


def _extract_text(root: Tag, expr: str) -> str:
    """Extract text or attribute from a BeautifulSoup Tag using a so-novel rule expression."""
    selector, attr, js_expr = _split_selector_and_js(expr)
    if not selector:
        return ""
    try:
        el = root.select_one(selector)
    except Exception:
        return ""
    if el is None:
        return ""
    if attr:
        val = str(el.get(attr, "") or "")
    else:
        val = el.get_text(" ", strip=True)
    return _apply_simple_js(val, js_expr).strip()


def _extract_href(root: Tag, expr: str, base_url: str) -> str:
    """Extract an absolute URL from a BeautifulSoup Tag."""
    selector, attr, _ = _split_selector_and_js(expr)
    if not selector:
        return ""
    try:
        el = root.select_one(selector)
    except Exception:
        return ""
    if el is None:
        return ""
    href = str(el.get(attr or "href", "") or "").strip()
    if not href or href.startswith("javascript:"):
        return ""
    return urllib.parse.urljoin(base_url, href)


def _parse_post_data(template: str, keyword: str) -> Dict[str, str]:
    """Parse so-novel POST data template like '{searchkey: %s, searchtype: all}'."""
    body = template.strip()
    if body.startswith("{") and body.endswith("}"):
        body = body[1:-1]
    result: Dict[str, str] = {}
    for pair in body.split(","):
        if ":" not in pair:
            continue
        k, v = pair.split(":", 1)
        key = k.strip().strip("\"'")
        val = v.strip().strip("\"'")
        if "%s" in val:
            val = val.replace("%s", keyword)
        result[key] = val
    return result


def _normalize_text(s: str) -> str:
    return re.sub(r"[\s·•:：\-_《》()（）\[\]【】]", "", s or "").lower()


def score_match(item: SourceBook, target_title: str, target_author: str = "") -> int:
    """Rank how well a SourceBook matches target title and author (higher is better)."""
    n_title = _normalize_text(item.title)
    n_target = _normalize_text(target_title)
    n_author = _normalize_text(item.author)
    n_target_author = _normalize_text(target_author)

    score = 0
    if n_target:
        if n_title == n_target:
            score += 120
        elif n_target in n_title or n_title in n_target:
            score += 30
    if n_target_author and n_author:
        if n_author == n_target_author:
            score += 80
        elif n_target_author in n_author or n_author in n_target_author:
            score += 25
    return score


@dataclass
class DownloadTask:
    """Tracks a background or foreground book download task."""
    book_id: str
    source_name: str
    source_url: str = ""
    status: str = "fetching_toc"  # fetching_toc | downloading | done | error | cancelled
    done: int = 0
    total: int = 0
    failed: int = 0
    current_chapter: str = ""
    error: str = ""
    chapters: List[Chapter] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    first_chapter_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _persist_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def is_active(self) -> bool:
        return self.status in ("fetching_toc", "downloading") and not self.cancel_event.is_set()

    @property
    def percent(self) -> int:
        if self.total <= 0:
            return 0
        return min(100, int(self.done / self.total * 100))


class SourceManager:
    """so-novel 书源规则引擎与多线程下载器"""

    def __init__(
        self,
        rules_path: Optional[Path] = None,
        user_rules_path: Optional[Path] = None,
        timeout: int = 12,
        retries: int = 2,
    ):
        self.timeout = timeout
        self.retries = retries
        self.rules: List[Dict[str, Any]] = self._load_rules(rules_path, user_rules_path)
        self._downloads: Dict[str, DownloadTask] = {}
        self._downloads_lock = threading.Lock()
        self._procs_lock = threading.Lock()
        self._active_procs: Dict[int, List[subprocess.Popen]] = {}
        self._thread_cancel = threading.local()

    def _current_cancel_event(self, cancel_event: Optional[threading.Event] = None) -> Optional[threading.Event]:
        if cancel_event is not None:
            return cancel_event
        return getattr(self._thread_cancel, "event", None)

    @staticmethod
    def _load_rules(
        rules_path: Optional[Path],
        user_rules_path: Optional[Path],
    ) -> List[Dict[str, Any]]:
        path = rules_path or BUILTIN_SOURCES_FILE
        rules: List[Dict[str, Any]] = []
        if path.exists():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        rules.extend(r for r in data if not r.get("disabled"))
            except Exception:
                pass
        extra = user_rules_path or (Path.home() / ".fanqie_reader" / "sources.json")
        if extra.exists():
            try:
                with open(extra, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        by_name = {r.get("name"): r for r in rules if r.get("name")}
                        for r in data:
                            if r.get("disabled"):
                                by_name.pop(r.get("name"), None)
                            elif r.get("name"):
                                by_name[r["name"]] = r
                        rules = list(by_name.values())
            except Exception:
                pass
        return rules

    def get_rule_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        for r in self.rules:
            if r.get("name") == name:
                return r
        return None

    @staticmethod
    def _use_curl(rule: Dict[str, Any]) -> bool:
        return str(rule.get("httpClient", "") or "").lower() == "curl"

    def _register_proc(self, cancel_event: Optional[threading.Event], proc: subprocess.Popen) -> None:
        if cancel_event is None:
            return
        key = id(cancel_event)
        with self._procs_lock:
            self._active_procs.setdefault(key, []).append(proc)

    def _unregister_proc(self, cancel_event: Optional[threading.Event], proc: subprocess.Popen) -> None:
        if cancel_event is None:
            return
        key = id(cancel_event)
        with self._procs_lock:
            procs = self._active_procs.get(key)
            if procs:
                try:
                    procs.remove(proc)
                except ValueError:
                    pass
                if not procs:
                    self._active_procs.pop(key, None)

    def _kill_procs(self, cancel_event: Optional[threading.Event]) -> None:
        if cancel_event is None:
            return
        key = id(cancel_event)
        with self._procs_lock:
            procs = list(self._active_procs.get(key, ()))
        for proc in procs:
            try:
                proc.terminate()
            except OSError:
                pass

    @staticmethod
    def _wait_retry(delay: float, cancel_event: Optional[threading.Event]) -> bool:
        """Sleep before retry; returns True if cancelled."""
        if cancel_event is not None:
            return cancel_event.wait(delay)
        time.sleep(delay)
        return False

    def _curl_request(
        self,
        url: str,
        method: str = "GET",
        form_data: Optional[Dict[str, str]] = None,
        referer: str = "",
        cookies: str = "",
        timeout: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
        retries: Optional[int] = None,
    ) -> Tuple[str, str]:
        """Perform HTTP request via system curl (supports HTTP/2 & browser-like TLS)."""
        curl_bin = shutil.which("curl")
        if not curl_bin:
            raise RuntimeError("系统未找到 curl 命令")

        req_timeout = timeout or self.timeout
        max_attempts = retries if retries is not None else self.retries
        cmd: List[str] = [
            curl_bin,
            "-sS",
            "-L",
            "--max-time",
            str(req_timeout),
            "-A",
            DEFAULT_HEADERS["User-Agent"],
            "-H",
            f"Accept: {DEFAULT_HEADERS['Accept']}",
            "-H",
            f"Accept-Language: {DEFAULT_HEADERS['Accept-Language']}",
            "-w",
            "\n%{http_code}\t%{url_effective}",
        ]
        if referer:
            cmd.extend(["-e", referer])
        if cookies:
            cmd.extend(["-H", f"Cookie: {cookies}"])
        if method.upper() == "POST":
            cmd.extend(["-X", "POST", "--data", urllib.parse.urlencode(form_data or {})])
        cmd.append(url)

        last_err: Optional[Exception] = None
        for attempt in range(max_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("已取消请求")
            try:
                if cancel_event is None:
                    proc = subprocess.run(cmd, capture_output=True, timeout=req_timeout + 5)
                    returncode = proc.returncode
                    raw = proc.stdout
                    stderr_bytes = proc.stderr
                else:
                    popen = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self._register_proc(cancel_event, popen)
                    try:
                        if cancel_event.is_set():
                            try:
                                popen.terminate()
                            except OSError:
                                pass
                        raw, stderr_bytes = popen.communicate(timeout=req_timeout + 5)
                        returncode = popen.returncode
                    except subprocess.TimeoutExpired:
                        popen.kill()
                        popen.communicate()
                        raise
                    finally:
                        self._unregister_proc(cancel_event, popen)
                    if cancel_event.is_set():
                        raise RuntimeError("已取消请求")

                if returncode != 0:
                    err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(err_msg or f"curl exit {returncode}")
                sep_idx = raw.rfind(b"\n")
                if sep_idx == -1:
                    raise RuntimeError("curl 输出格式异常")
                body_bytes = raw[:sep_idx]
                meta = raw[sep_idx + 1 :].decode("utf-8", errors="replace").strip()
                status_str, _, final_url = meta.partition("\t")
                status_code = int(status_str) if status_str.isdigit() else 0
                if status_code >= 400:
                    raise RuntimeError(f"HTTP Error {status_code}")
                return _decode_html(body_bytes), (final_url or url)
            except Exception as e:
                last_err = e
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("已取消请求")
                if attempt + 1 < max_attempts and self._wait_retry(0.3 * (attempt + 1), cancel_event):
                    raise RuntimeError("已取消请求")
        raise RuntimeError(f"curl请求失败 ({url}): {last_err}")

    def _http_get(
        self,
        url: str,
        referer: str = "",
        cookies: str = "",
        timeout: Optional[int] = None,
        use_curl: bool = False,
        cancel_event: Optional[threading.Event] = None,
        retries: Optional[int] = None,
    ) -> Tuple[str, str]:
        """Perform HTTP GET and return (decoded_html, final_url)."""
        if use_curl:
            return self._curl_request(
                url,
                method="GET",
                referer=referer,
                cookies=cookies,
                timeout=timeout,
                cancel_event=cancel_event,
                retries=retries,
            )

        headers = dict(DEFAULT_HEADERS)
        if referer:
            headers["Referer"] = referer
        if cookies:
            headers["Cookie"] = cookies

        req_timeout = timeout or self.timeout
        max_attempts = retries if retries is not None else self.retries
        last_err: Optional[Exception] = None
        for attempt in range(max_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("已取消请求")
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    raw = resp.read()
                    ct = resp.headers.get("Content-Type", "")
                    return _decode_html(raw, ct), resp.geturl()
            except urllib.error.HTTPError as e:
                if e.code == 403 and shutil.which("curl"):
                    return self._curl_request(
                        url,
                        method="GET",
                        referer=referer,
                        cookies=cookies,
                        timeout=timeout,
                        cancel_event=cancel_event,
                        retries=retries,
                    )
                last_err = e
                if attempt + 1 < max_attempts and self._wait_retry(0.3 * (attempt + 1), cancel_event):
                    raise RuntimeError("已取消请求")
            except Exception as e:
                last_err = e
                if attempt + 1 < max_attempts and self._wait_retry(0.3 * (attempt + 1), cancel_event):
                    raise RuntimeError("已取消请求")
        raise RuntimeError(f"请求失败 ({url}): {last_err}")

    def _http_post(
        self,
        url: str,
        form_data: Dict[str, str],
        referer: str = "",
        cookies: str = "",
        timeout: Optional[int] = None,
        use_curl: bool = False,
        cancel_event: Optional[threading.Event] = None,
        retries: Optional[int] = None,
    ) -> Tuple[str, str]:
        """Perform HTTP POST and return (decoded_html, final_url)."""
        if use_curl:
            return self._curl_request(
                url,
                method="POST",
                form_data=form_data,
                referer=referer,
                cookies=cookies,
                timeout=timeout,
                cancel_event=cancel_event,
                retries=retries,
            )

        headers = dict(DEFAULT_HEADERS)
        if referer:
            headers["Referer"] = referer
        if cookies:
            headers["Cookie"] = cookies
        headers["Content-Type"] = "application/x-www-form-urlencoded"

        encoded = urllib.parse.urlencode(form_data).encode("utf-8")
        req_timeout = timeout or self.timeout
        max_attempts = retries if retries is not None else self.retries
        last_err: Optional[Exception] = None
        for attempt in range(max_attempts):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("已取消请求")
            try:
                req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    raw = resp.read()
                    ct = resp.headers.get("Content-Type", "")
                    return _decode_html(raw, ct), resp.geturl()
            except urllib.error.HTTPError as e:
                if e.code == 403 and shutil.which("curl"):
                    return self._curl_request(
                        url,
                        method="POST",
                        form_data=form_data,
                        referer=referer,
                        cookies=cookies,
                        timeout=timeout,
                        cancel_event=cancel_event,
                        retries=retries,
                    )
                last_err = e
                if attempt + 1 < max_attempts and self._wait_retry(0.3 * (attempt + 1), cancel_event):
                    raise RuntimeError("已取消请求")
            except Exception as e:
                last_err = e
                if attempt + 1 < max_attempts and self._wait_retry(0.3 * (attempt + 1), cancel_event):
                    raise RuntimeError("已取消请求")
        raise RuntimeError(f"POST请求失败 ({url}): {last_err}")

    # ------------------ 搜索 ------------------

    def search_source(
        self,
        rule: Dict[str, Any],
        keyword: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> List[SourceBook]:
        """Search a single so-novel source rule."""
        cancel_event = self._current_cancel_event(cancel_event)
        search_cfg = rule.get("search")
        if not search_cfg or not keyword.strip():
            return []
        if cancel_event is not None and cancel_event.is_set():
            return []

        base_url = rule.get("url", "")
        method = str(search_cfg.get("method", "get")).lower()
        search_url = str(search_cfg.get("url", ""))
        cookies = str(search_cfg.get("cookies", "") or "")
        timeout = int(search_cfg.get("timeout", self.timeout) or self.timeout)
        timeout = min(timeout, 8)
        use_curl = self._use_curl(rule)

        if method == "post":
            data_tpl = str(search_cfg.get("data", "{searchkey: %s}"))
            form = _parse_post_data(data_tpl, keyword.strip())
            html, final_url = self._http_post(
                search_url,
                form,
                referer=base_url,
                cookies=cookies,
                timeout=timeout,
                use_curl=use_curl,
                cancel_event=cancel_event,
                retries=1,
            )
        else:
            q_enc = urllib.parse.quote(keyword.strip())
            target_url = search_url.replace("%s", q_enc)
            html, final_url = self._http_get(
                target_url,
                referer=base_url,
                cookies=cookies,
                timeout=timeout,
                use_curl=use_curl,
                cancel_event=cancel_event,
                retries=1,
            )

        soup = BeautifulSoup(html, "html.parser")
        result_sel = str(search_cfg.get("result", ""))
        if not result_sel:
            return []
        try:
            rows = soup.select(result_sel)
        except Exception:
            return []

        results: List[SourceBook] = []
        for row in rows:
            title = _extract_text(row, str(search_cfg.get("bookName", "")))
            book_url = _extract_href(row, str(search_cfg.get("bookName", "")), final_url or base_url)
            if not title or not book_url:
                continue
            author = _extract_text(row, str(search_cfg.get("author", "")))
            # Strip common "作者：" prefixes
            author = re.sub(r"^(?:作者|作\s*者)[：:\s]*", "", author).strip()
            latest = _extract_text(row, str(search_cfg.get("latestChapter", "")))
            updated = _extract_text(row, str(search_cfg.get("lastUpdateTime", "")))
            category = _extract_text(row, str(search_cfg.get("category", "")))
            intro = _extract_text(row, str(search_cfg.get("intro", "")))

            results.append(SourceBook(
                source_name=str(rule.get("name", "")),
                source_base_url=base_url,
                book_url=book_url,
                title=title,
                author=author,
                category=category,
                latest_chapter=latest,
                last_update_time=updated,
                intro=intro,
            ))
        return results

    def search_all(
        self,
        keyword: str,
        target_title: str = "",
        target_author: str = "",
        max_workers: int = 12,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
        on_results: Optional[Callable[[List[SourceBook], int, int, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> List[SourceBook]:
        """Search all enabled sources concurrently, emitting hits as each site finishes."""
        searchable = [r for r in self.rules if r.get("search")]
        if not searchable or not keyword.strip():
            return []

        rank_title = target_title or keyword.strip()
        all_hits: List[SourceBook] = []
        total = len(searchable)
        done = 0
        pool = ThreadPoolExecutor(max_workers=min(max_workers, total))
        cancelled = False
        try:
            futures = {
                pool.submit(self.search_source, r, keyword, cancel_event): r
                for r in searchable
            }
            for fut in as_completed(futures):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                rule = futures[fut]
                src_name = str(rule.get("name", ""))
                done += 1
                hits: List[SourceBook] = []
                try:
                    hits = fut.result()
                    for item in hits:
                        item.match_score = score_match(item, rank_title, target_author)
                    all_hits.extend(hits)
                except Exception:
                    pass
                is_cancelled = cancel_event is not None and cancel_event.is_set()
                if hits and on_results and not is_cancelled:
                    on_results(list(hits), done, total, src_name)
                if on_progress and not is_cancelled:
                    on_progress(done, total, src_name)
        finally:
            if cancelled or (cancel_event is not None and cancel_event.is_set()):
                self._kill_procs(cancel_event)
                pool.shutdown(wait=False, cancel_futures=True)
            else:
                pool.shutdown(wait=True)

        if cancelled or (cancel_event is not None and cancel_event.is_set()):
            return []

        all_hits.sort(key=lambda x: x.match_score, reverse=True)
        return all_hits

    # ------------------ 目录解析 ------------------

    def _extract_book_id(self, rule: Dict[str, Any], book_url: str) -> str:
        """Extract book_id from book_url using rule['book']['url'] regex."""
        book_cfg = rule.get("book", {})
        book_url_re = str(book_cfg.get("url", "") or "").split("@js:")[0].strip()
        if book_url_re:
            m = re.search(book_url_re, book_url)
            if m and m.groups():
                return m.group(1)
        return ""

    def _resolve_toc_entry(self, rule: Dict[str, Any], book_url: str) -> Tuple[str, str]:
        """Resolve (toc_url, base_uri) following so-novel book.url / toc.url / toc.baseUri."""
        toc_cfg = rule.get("toc", {})
        base_uri = str(toc_cfg.get("baseUri", "") or "")
        toc_url_tpl = str(toc_cfg.get("url", "") or "")
        book_id = self._extract_book_id(rule, book_url)

        if book_id and base_uri and "%s" in base_uri:
            base_uri = base_uri.replace("%s", book_id)
        if book_id and toc_url_tpl and "%s" in toc_url_tpl:
            toc_url = toc_url_tpl.replace("%s", book_id)
        elif toc_url_tpl and "%s" not in toc_url_tpl:
            toc_url = toc_url_tpl
        else:
            toc_url = book_url

        return toc_url, base_uri or toc_url

    def _parse_52bqg_like_toc(self, html: str, base_url: str) -> List[Tuple[str, str]]:
        """Handle 52bqg/snxsw style hidden-li & read_tz(id) JS TOC without a JS engine."""
        pre = max([int(m) for m in re.findall(r"li:nth-child\((\d+)\)\s*\{\s*display\s*:\s*none", html)] or [0])
        post = max([int(m) for m in re.findall(r"li:nth-last-child\((\d+)\)\s*\{\s*display\s*:\s*none", html)] or [0])
        bid_counts: Dict[str, int] = {}
        for bid in re.findall(r"/book_(\d+)/", html):
            bid_counts[bid] = bid_counts.get(bid, 0) + 1
        best_bid = max(bid_counts, key=lambda k: bid_counts[k]) if bid_counts else ""

        soup = BeautifulSoup(html, "html.parser")
        uls = soup.select("ul.section-list")
        if not uls:
            return []
        best_ul = max(uls, key=lambda u: len(u.find_all("li")))
        lis = best_ul.find_all("li")
        if pre or post:
            lis = lis[pre : max(pre, len(lis) - post)]

        entries: List[Tuple[str, str]] = []
        for li in lis:
            a = li.find("a")
            if not a:
                continue
            title = a.get_text(strip=True)
            href = str(a.get("href", "") or "").strip()
            onclick = str(a.get("onclick", "") or "")
            if not href and onclick:
                m = re.search(r"read_tz\((\d+)\)", onclick)
                if m and best_bid:
                    parsed = urllib.parse.urlparse(base_url)
                    origin = f"{parsed.scheme}://{parsed.netloc}"
                    href = f"{origin}/book_{best_bid}/{m.group(1)}.html"
            if href and title:
                entries.append((title, urllib.parse.urljoin(base_url, href)))
        return entries

    def fetch_toc(
        self,
        rule: Dict[str, Any],
        book_url: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> List[Chapter]:
        """Fetch full table of contents for a book from a source rule."""
        cancel_event = self._current_cancel_event(cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            return []
        toc_cfg = rule.get("toc", {})
        item_sel = str(toc_cfg.get("item", "") or "")
        next_sel = str(toc_cfg.get("nextPage", "") or "")
        cookies = str(rule.get("search", {}).get("cookies", "") or "")
        base_referer = str(book_url or rule.get("url", ""))
        use_curl = self._use_curl(rule)

        toc_url, base_uri = self._resolve_toc_entry(rule, book_url)
        toc_method = str(toc_cfg.get("method", "get") or "get").lower()
        if toc_method == "post":
            book_id = self._extract_book_id(rule, book_url)
            data_tpl = str(toc_cfg.get("data", "") or "{bid: %s}")
            form = _parse_post_data(data_tpl, book_id)
            html, final_url = self._http_post(
                toc_url,
                form,
                referer=base_referer,
                cookies=cookies,
                use_curl=use_curl,
                cancel_event=cancel_event,
            )
        else:
            html, final_url = self._http_get(
                toc_url,
                referer=base_referer,
                cookies=cookies,
                use_curl=use_curl,
                cancel_event=cancel_event,
            )
        effective_base = base_uri if base_uri != toc_url else (final_url or toc_url)

        page_urls: List[str] = [toc_url]
        first_soup = BeautifulSoup(html, "html.parser")

        # Check pagination
        if next_sel:
            try:
                opts = first_soup.select(next_sel)
                if opts and opts[0].name == "option":
                    for opt in opts:
                        val = str(opt.get("value", "") or "").strip()
                        if val:
                            u = urllib.parse.urljoin(effective_base, val)
                            if u not in page_urls:
                                page_urls.append(u)
            except Exception:
                pass

        raw_entries: List[Tuple[str, str]] = []
        visited = set()

        def _extract_page(page_html: str, page_url: str) -> Optional[str]:
            if "read_tz(" in page_html and "section-list" in page_html:
                raw_entries.extend(self._parse_52bqg_like_toc(page_html, effective_base))
            else:
                soup = BeautifulSoup(page_html, "html.parser")
                if item_sel:
                    try:
                        for a in soup.select(item_sel):
                            title = a.get_text(" ", strip=True)
                            href = str(a.get("href", "") or "").strip()
                            if title and href and not href.startswith("javascript:"):
                                raw_entries.append((title, urllib.parse.urljoin(effective_base, href)))
                    except Exception:
                        pass
                if next_sel:
                    try:
                        nxt = soup.select_one(next_sel)
                        if nxt and nxt.name != "option":
                            href = str(nxt.get("href", "") or "").strip()
                            if href and not href.startswith("javascript:"):
                                return urllib.parse.urljoin(effective_base, href)
                    except Exception:
                        pass
            return None

        if len(page_urls) > 1:
            # All pagination URLs extracted upfront (e.g. select > option)
            for idx_p, purl in enumerate(page_urls[:100]):
                if cancel_event is not None and cancel_event.is_set():
                    return []
                if purl in visited:
                    continue
                visited.add(purl)
                phtml = html if idx_p == 0 else self._http_get(
                    purl, referer=toc_url, cookies=cookies, use_curl=use_curl, cancel_event=cancel_event
                )[0]
                _extract_page(phtml, purl)
        else:
            cur_url: Optional[str] = toc_url
            cur_html = html
            for _ in range(100):
                if cancel_event is not None and cancel_event.is_set():
                    return []
                if not cur_url or cur_url in visited:
                    break
                visited.add(cur_url)
                nxt_url = _extract_page(cur_html, cur_url)
                if not nxt_url or nxt_url in visited:
                    break
                cur_url = nxt_url
                cur_html, _ = self._http_get(
                    cur_url, referer=toc_url, cookies=cookies, use_curl=use_curl, cancel_event=cancel_event
                )

        if toc_cfg.get("isDesc"):
            raw_entries.reverse()

        # Deduplicate while preserving order
        seen_urls = set()
        chapters: List[Chapter] = []
        for title, ch_url in raw_entries:
            if ch_url in seen_urls:
                continue
            seen_urls.add(ch_url)
            idx = len(chapters)
            chapters.append(Chapter(
                item_id=f"ch_{idx:05d}",
                title=title,
                index=idx,
                source_url=ch_url,
            ))
        return chapters

    # ------------------ 章节正文抓取 ------------------

    def _clean_chapter_html(self, content_el: Tag, ch_cfg: Dict[str, Any]) -> str:
        """Clean chapter HTML element into newline-separated paragraphs."""
        filter_tag = str(ch_cfg.get("filterTag", "") or "")
        if filter_tag:
            for sel in filter_tag.split(","):
                sel = sel.strip()
                if not sel:
                    continue
                try:
                    for bad in content_el.select(sel):
                        bad.decompose()
                except Exception:
                    pass

        for br in content_el.find_all("br"):
            br.replace_with("\n")

        if ch_cfg.get("paragraphTagClosed"):
            p_tags = content_el.find_all("p")
            if p_tags:
                raw_text = "\n".join(p.get_text(" ", strip=True) for p in p_tags)
            else:
                raw_text = content_el.get_text("\n")
        else:
            raw_text = content_el.get_text("\n")

        raw_text = raw_text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")

        filter_txt = str(ch_cfg.get("filterTxt", "") or "")
        if filter_txt:
            try:
                raw_text = re.sub(filter_txt, "", raw_text, flags=re.MULTILINE)
            except re.error:
                pass

        paragraphs = [line.strip() for line in raw_text.split("\n") if line.strip()]
        return "\n".join(paragraphs)

    def fetch_chapter_content(
        self,
        rule: Dict[str, Any],
        chapter_url: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[str, str]:
        """Fetch and clean a single chapter (handling multi-page chapters)."""
        cancel_event = self._current_cancel_event(cancel_event)
        ch_cfg = rule.get("chapter", {})
        title_sel = str(ch_cfg.get("title", "") or "")
        content_sel = str(ch_cfg.get("content", "") or "")
        next_sel = str(ch_cfg.get("nextPage", "") or "")
        cookies = str(rule.get("search", {}).get("cookies", "") or "")
        referer = str(rule.get("url", "") or chapter_url)
        timeout = int(ch_cfg.get("timeout", self.timeout) or self.timeout)
        timeout = min(timeout, 15)
        use_curl = self._use_curl(rule)

        visited = set()
        cur_url: Optional[str] = chapter_url
        chapter_title = ""
        parts: List[str] = []

        for _ in range(12):
            if cancel_event is not None and cancel_event.is_set():
                return chapter_title, ""
            if not cur_url or cur_url in visited:
                break
            visited.add(cur_url)
            html, final_url = self._http_get(
                cur_url,
                referer=referer,
                cookies=cookies,
                timeout=timeout,
                use_curl=use_curl,
                cancel_event=cancel_event,
            )
            soup = BeautifulSoup(html, "html.parser")

            if not chapter_title and title_sel:
                chapter_title = _extract_text(soup, title_sel)

            if content_sel:
                try:
                    c_el = soup.select_one(content_sel)
                except Exception:
                    c_el = None
                if c_el is not None:
                    cleaned = self._clean_chapter_html(c_el, ch_cfg)
                    if cleaned:
                        parts.append(cleaned)

            if not next_sel:
                break
            nxt_href = _extract_href(soup, next_sel, final_url or cur_url)
            if not nxt_href or nxt_href in visited:
                break
            # Some sites point nextPage to the next chapter instead of sub-page (e.g. _2.html vs next id)
            cur_base = cur_url.rsplit("/", 1)[-1].split(".")[0].split("_")[0]
            nxt_base = nxt_href.rsplit("/", 1)[-1].split(".")[0].split("_")[0]
            if cur_base != nxt_base and "_" not in nxt_href.rsplit("/", 1)[-1]:
                break
            cur_url = nxt_href

        return chapter_title, "\n".join(parts)

    # ------------------ 全书下载与分章落盘 ------------------

    def download_book(
        self,
        source_book: SourceBook,
        storage: StorageManager,
        book: Book,
        progress_cb: Optional[Callable[[int, int, str, int], None]] = None,
        max_workers: int = 6,
        cancel_event: Optional[threading.Event] = None,
        persist_lock: Optional[threading.Lock] = None,
        priority_index: int = 0,
        on_toc_ready: Optional[Callable[[List[Chapter]], None]] = None,
        on_first_chapter_ready: Optional[Callable[[List[Chapter]], None]] = None,
    ) -> List[Chapter]:
        """Download full book from a source, split by chapters, and persist locally."""
        rule = self.get_rule_by_name(source_book.source_name)
        if not rule:
            raise RuntimeError(f"未找到书源规则: {source_book.source_name}")

        prev_cancel = getattr(self._thread_cancel, "event", None)
        self._thread_cancel.event = cancel_event
        try:
            chapters = self.fetch_toc(rule, source_book.book_url)
        finally:
            self._thread_cancel.event = prev_cancel
        if cancel_event and cancel_event.is_set():
            return []
        if not chapters:
            raise RuntimeError(f"书源 [{source_book.source_name}] 未解析到章节目录")

        def _persist_initial() -> bool:
            if cancel_event and cancel_event.is_set():
                return False
            # 换源或重新下载时清空旧章节缓存，避免残留混杂
            storage.clear_book_cache(book.book_id)

            book.chapter_total = len(chapters)
            book.source_name = source_book.source_name
            book.source_url = source_book.book_url
            if not book.author and source_book.author:
                book.author = source_book.author
            if not book.abstract and source_book.intro:
                book.abstract = source_book.intro

            storage.save_chapters_meta(book.book_id, chapters)
            storage.add_to_shelf(book)
            return True

        if persist_lock is not None:
            with persist_lock:
                if not _persist_initial():
                    return []
        elif not _persist_initial():
            return []

        if on_toc_ready and not (cancel_event and cancel_event.is_set()):
            on_toc_ready(chapters)

        total = len(chapters)
        done = 0
        failed = 0
        saved_any = False
        target_finished = False
        first_ready_fired = False
        start_idx = max(0, min(priority_index, total - 1)) if total > 0 else 0
        ordered_chapters = chapters[start_idx:] + chapters[:start_idx] if start_idx > 0 else chapters
        target_chapter = ordered_chapters[0] if ordered_chapters else None
        if progress_cb:
            progress_cb(0, total, ordered_chapters[0].title, 0)

        def _download_one(ch: Chapter) -> Tuple[Chapter, str, str]:
            if cancel_event and cancel_event.is_set():
                return ch, ch.title, ""
            prev_ev = getattr(self._thread_cancel, "event", None)
            self._thread_cancel.event = cancel_event
            try:
                title, content = self.fetch_chapter_content(rule, ch.source_url)
            finally:
                self._thread_cancel.event = prev_ev
            return ch, (title or ch.title), content

        pool = ThreadPoolExecutor(max_workers=min(max_workers, max(1, total)))
        cancelled = False
        try:
            futures = {pool.submit(_download_one, ch): ch for ch in ordered_chapters}
            for fut in as_completed(futures):
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    break
                ch = futures[fut]
                done += 1
                saved_ok = False
                try:
                    _, ch_title, content = fut.result()
                    if cancel_event and cancel_event.is_set():
                        cancelled = True
                        break
                    if content.strip():
                        if persist_lock is not None:
                            with persist_lock:
                                if cancel_event and cancel_event.is_set():
                                    cancelled = True
                                    break
                                storage.save_chapter_cache(book.book_id, ch.item_id, ch_title, content)
                                saved_ok = True
                        else:
                            storage.save_chapter_cache(book.book_id, ch.item_id, ch_title, content)
                            saved_ok = True
                    else:
                        failed += 1
                except Exception:
                    if cancel_event and cancel_event.is_set():
                        cancelled = True
                        break
                    failed += 1
                if saved_ok:
                    saved_any = True
                if ch is target_chapter:
                    target_finished = True
                if progress_cb and not (cancel_event and cancel_event.is_set()):
                    progress_cb(done, total, ch.title, failed)
                # 优先等待目标章节落盘后再进入阅读；若目标章节失败，则回退为任意首个成功章节
                should_signal_ready = (
                    (ch is target_chapter and saved_ok)
                    or (target_finished and saved_any)
                )
                if should_signal_ready and not first_ready_fired and not (cancel_event and cancel_event.is_set()):
                    first_ready_fired = True
                    if on_first_chapter_ready:
                        on_first_chapter_ready(chapters)
        finally:
            if cancelled or (cancel_event and cancel_event.is_set()):
                self._kill_procs(cancel_event)
                pool.shutdown(wait=False, cancel_futures=True)
            else:
                pool.shutdown(wait=True)

        if not cancelled and not (cancel_event and cancel_event.is_set()) and total > 0 and failed == total:
            raise RuntimeError(f"书源 [{source_book.source_name}] 全部章节下载失败，请换源重试")

        return chapters

    def cancel_search(self, cancel_event: Optional[threading.Event]) -> None:
        """Abort an in-progress search and terminate any running curl subprocesses."""
        if cancel_event is None:
            return
        cancel_event.set()
        self._kill_procs(cancel_event)

    def has_active_downloads(self) -> bool:
        """Thread-safe check for any active download task."""
        with self._downloads_lock:
            tasks = list(self._downloads.values())
        return any(task.is_active for task in tasks)

    def cancel_download(self, book_id: str) -> Optional[DownloadTask]:
        """Abort a single active download task and terminate its subprocesses."""
        with self._downloads_lock:
            task = self._downloads.get(book_id)
        if task:
            with task._lock:
                if task.status in ("fetching_toc", "downloading"):
                    task.cancel_event.set()
                    task.status = "cancelled"
            self._kill_procs(task.cancel_event)
            with task._persist_lock:
                pass
            task.done_event.set()
        return task

    def get_download_task(self, book_id: str) -> Optional[DownloadTask]:
        with self._downloads_lock:
            return self._downloads.get(book_id)

    def start_download(
        self,
        source_book: SourceBook,
        storage: StorageManager,
        book: Book,
        max_workers: int = 6,
        priority_index: int = 0,
    ) -> DownloadTask:
        """Start (or return active) background download task for a book."""
        stale_task: Optional[DownloadTask] = None
        with self._downloads_lock:
            existing = self._downloads.get(book.book_id)
            if existing is not None:
                with existing._lock:
                    existing_active = existing.is_active
                    same_source = (
                        existing.source_name == source_book.source_name
                        and existing.source_url == source_book.book_url
                    )
                    if existing_active and same_source:
                        return existing
                    if existing_active:
                        existing.cancel_event.set()
                        existing.status = "cancelled"
                        stale_task = existing
            task = DownloadTask(
                book_id=book.book_id,
                source_name=source_book.source_name,
                source_url=source_book.book_url,
            )
            self._downloads[book.book_id] = task

        if stale_task is not None:
            self._kill_procs(stale_task.cancel_event)
            with stale_task._persist_lock:
                pass
            stale_task.done_event.set()

        def _worker() -> None:
            def _on_toc_ready(chapters: List[Chapter]) -> None:
                with task._lock:
                    if task.cancel_event.is_set():
                        return
                    task.chapters = chapters
                    task.total = len(chapters)
                    task.status = "downloading"

            def _on_first_chapter_ready(chapters: List[Chapter]) -> None:
                with task._lock:
                    if task.cancel_event.is_set():
                        return
                    if not task.chapters:
                        task.chapters = chapters
                    task.first_chapter_event.set()

            def _on_progress(done: int, total: int, ch_title: str, failed: int) -> None:
                with task._lock:
                    if task.cancel_event.is_set():
                        return
                    task.status = "downloading"
                    task.done = done
                    task.total = total
                    task.current_chapter = ch_title
                    task.failed = failed

            try:
                chapters = self.download_book(
                    source_book,
                    storage,
                    book,
                    progress_cb=_on_progress,
                    max_workers=max_workers,
                    cancel_event=task.cancel_event,
                    persist_lock=task._persist_lock,
                    priority_index=priority_index,
                    on_toc_ready=_on_toc_ready,
                    on_first_chapter_ready=_on_first_chapter_ready,
                )
                with task._lock:
                    if task.cancel_event.is_set():
                        task.status = "cancelled"
                    else:
                        task.chapters = chapters
                        task.status = "done"
            except Exception as exc:
                with task._lock:
                    if task.cancel_event.is_set():
                        task.status = "cancelled"
                    else:
                        task.error = str(exc)
                        task.status = "error"
            finally:
                task.done_event.set()

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return task

    def cancel_all_downloads(self) -> None:
        """Signal all active background downloads to stop cleanly on app exit."""
        with self._downloads_lock:
            tasks = list(self._downloads.values())
        for task in tasks:
            with task._lock:
                if task.status in ("fetching_toc", "downloading"):
                    task.cancel_event.set()
                    task.status = "cancelled"
            self._kill_procs(task.cancel_event)
            with task._persist_lock:
                pass
            task.done_event.set()
