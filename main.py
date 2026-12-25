from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.robotparser import RobotFileParser

from PySide6.QtCore import QStandardPaths, QThread, QTimer, QUrl, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtWebEngineCore import QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView
# 我在这里修改一下做了修改测试

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_ROBOTS_BYTES = 1024 * 1024
IMAGE_SUFFIXES = {
    ".avif",
    ".bmp",
    ".gif",
    ".ico",
    ".jpeg",
    ".jpg",
    ".png",
    ".svg",
    ".tif",
    ".tiff",
    ".webp",
}
TRACKING_HOSTS = (
    "bat.bing.com",
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "hm.baidu.com",
    "cnzz.com",
    "facebook.com",
)


def normalize_page_url(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("请输入网页 URL。")
    if "://" not in value:
        value = "https://" + value

    parts = urllib.parse.urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise ValueError("只支持 http 和 https 网页地址。")
    if parts.username or parts.password:
        raise ValueError("URL 中不能包含用户名或密码。")
    try:
        parts.port
    except ValueError as exc:
        raise ValueError("URL 中的端口无效。") from exc

    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc, parts.path or "/", parts.query, "")
    )


def normalize_image_url(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None

    parts = urllib.parse.urlsplit(value)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return None
    if parts.username or parts.password:
        return None
    try:
        parts.port
    except ValueError:
        return None

    host = (parts.hostname or "").lower()
    path_lower = parts.path.lower()
    if any(host == h or host.endswith("." + h) for h in TRACKING_HOSTS):
        return None
    if "/action/" in path_lower or "pixel" in path_lower or "beacon" in path_lower:
        return None

    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc, parts.path, parts.query, "")
    )


def origin_for(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def read_robots(origin: str) -> RobotFileParser:
    robots_url = urllib.parse.urljoin(origin, "/robots.txt")
    parser = RobotFileParser()
    parser.set_url(robots_url)
    request = urllib.request.Request(
        robots_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/plain,*/*;q=0.8",
        },
    )

    # robots.txt 允许跟随 301/302
    opener = urllib.request.build_opener()

    try:
        with opener.open(request, timeout=12) as response:
            content = response.read(MAX_ROBOTS_BYTES + 1)
            if len(content) > MAX_ROBOTS_BYTES:
                raise RuntimeError("robots.txt 超过 1 MiB，已停止访问该网站。")
    except urllib.error.HTTPError as exc:
        # 按照常见实践：403/404 等 4xx（429 除外）视为无 robots 限制
        if 400 <= exc.code < 500 and exc.code != 429:
            parser.parse([])
            return parser
        raise RuntimeError(
            f"robots.txt 返回 HTTP {exc.code}，已停止访问该网站。"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            f"无法读取 robots.txt，已按安全策略停止：{exc}"
        ) from exc

    parser.parse(content.decode("utf-8", errors="replace").splitlines())
    return parser


def safe_filename(url: str, content_type: str) -> str:
    filename = Path(
        urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    ).name
    suffix = Path(filename).suffix
    if not suffix:
        mime = content_type.split(";", 1)[0].strip().lower()
        suffix = mimetypes.guess_extension(mime) or ".img"
        filename = (filename or "image") + suffix

    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename).rstrip(". ")
    if not filename or filename in {".", ".."}:
        filename = "image" + suffix
    stem = Path(filename).stem.upper()
    if stem in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(
        r"(COM|LPT)[1-9]", stem
    ):
        filename = "_" + filename
    return filename[:180]


def existing_image_hashes(folder: Path) -> set[str]:
    hashes: set[str] = set()
    for path in folder.iterdir():
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        try:
            digest = hashlib.sha256()
            with path.open("rb") as file:
                for block in iter(lambda: file.read(128 * 1024), b""):
                    digest.update(block)
            hashes.add(digest.hexdigest())
        except OSError as exc:
            raise OSError(
                f"无法检查已有图片 {path.name}：{exc}"
            ) from exc
    return hashes


class RobotsCheckThread(QThread):
    checked = Signal(bool, str, str)

    def __init__(self, page_url: str):
        super().__init__()
        self.page_url = page_url

    def run(self) -> None:
        try:
            parser = read_robots(origin_for(self.page_url))
            if self.isInterruptionRequested():
                self.checked.emit(False, self.page_url, "已取消。")
            elif parser.can_fetch(USER_AGENT, self.page_url):
                self.checked.emit(True, self.page_url, "")
            else:
                self.checked.emit(
                    False, self.page_url, "robots.txt 禁止抓取此网页。"
                )
        except Exception as exc:
            self.checked.emit(False, self.page_url, str(exc))


class ImageDownloadThread(QThread):
    progress = Signal(int, int, str, str)
    completed = Signal(int, int, int, bool, str)

    def __init__(self, urls: list[str], folder: Path, page_url: str):
        super().__init__()
        self.urls = urls
        self.folder = folder
        self.page_url = page_url
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def _robots_delay(
        self,
        parser: RobotFileParser,
        origin: str,
        last_request: dict[str, float],
    ) -> float:
        delay = parser.crawl_delay(USER_AGENT) or 0
        request_rate = parser.request_rate(USER_AGENT)
        if request_rate and request_rate.requests:
            delay = max(delay, request_rate.seconds / request_rate.requests)
        return max(0, delay - (time.monotonic() - last_request.get(origin, 0)))

    def _fetch_image(
        self, url: str, opener: urllib.request.OpenerDirector
    ) -> tuple[bytes, str]:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": self.page_url,
                "Accept": (
                    "image/avif,image/webp,image/apng,image/svg+xml,"
                    "image/*,*/*;q=0.8"
                ),
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
        with opener.open(request, timeout=20) as response:
            content_type = response.headers.get("Content-Type", "")
            ct = content_type.split(";", 1)[0].strip().lower()
            suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()

            if not (
                ct.startswith("image/")
                or (ct in {"", "application/octet-stream"} and suffix in IMAGE_SUFFIXES)
            ):
                raise ValueError(
                    f"服务器响应不是图片（Content-Type={content_type!r}）"
                )

            length = response.headers.get("Content-Length")
            if length:
                try:
                    if int(length) > MAX_IMAGE_BYTES:
                        raise ValueError("图片超过 30 MiB，已跳过。")
                except ValueError:
                    pass

            data = bytearray()
            while not self.cancel_event.is_set():
                block = response.read(64 * 1024)
                if not block:
                    break
                data.extend(block)
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("图片超过 30 MiB，已跳过。")

        if self.cancel_event.is_set():
            return b"", content_type
        return bytes(data), content_type

    def _save_image(
        self,
        url: str,
        content_type: str,
        data: bytes,
        known_hashes: set[str],
        existing_names: set[str],
    ) -> tuple[bool, bool]:
        content_hash = hashlib.sha256(data).hexdigest()
        if content_hash in known_hashes:
            return False, True

        base_name = safe_filename(url, content_type)
        stem, suffix = os.path.splitext(base_name)
        filename = base_name
        sequence = 2
        while filename.casefold() in existing_names or (
            self.folder / filename
        ).exists():
            filename = f"{stem}_{sequence}{suffix}"
            sequence += 1

        temporary = self.folder / (
            f".{filename}.{threading.get_ident()}.part"
        )
        try:
            with temporary.open("wb") as file:
                file.write(data)
            temporary.replace(self.folder / filename)
        except OSError:
            temporary.unlink(missing_ok=True)
            raise

        existing_names.add(filename.casefold())
        known_hashes.add(content_hash)
        return True, False

    def run(self) -> None:
        saved = duplicates = failed = 0
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            known_hashes = existing_image_hashes(self.folder)
            existing_names = {
                path.name.casefold() for path in self.folder.iterdir()
            }
        except OSError as exc:
            self.completed.emit(
                0, 0, len(self.urls), self.cancel_event.is_set(), str(exc)
            )
            return

        robots: dict[str, RobotFileParser | None] = {}
        robots_errors: dict[str, str] = {}
        last_request: dict[str, float] = {}

        # 图片 CDN 可能 302 跳转，必须跟随重定向
        opener = urllib.request.build_opener()

        for index, url in enumerate(self.urls, start=1):
            if self.cancel_event.is_set():
                break

            status = "下载中"
            try:
                origin = origin_for(url)
                if origin not in robots:
                    try:
                        robots[origin] = read_robots(origin)
                    except Exception as exc:
                        robots[origin] = None
                        robots_errors[origin] = str(exc)

                parser = robots[origin]
                if parser is None:
                    raise RuntimeError(robots_errors[origin])
                if not parser.can_fetch(USER_AGENT, url):
                    failed += 1
                    status = "robots.txt 禁止"
                    print(f"[robots禁止] {url}", flush=True)
                else:
                    delay = self._robots_delay(parser, origin, last_request)
                    if delay and self.cancel_event.wait(delay):
                        break
                    if self.cancel_event.is_set():
                        break

                    data, content_type = self._fetch_image(url, opener)
                    last_request[origin] = time.monotonic()
                    if self.cancel_event.is_set():
                        break
                    was_saved, was_duplicate = self._save_image(
                        url,
                        content_type,
                        data,
                        known_hashes,
                        existing_names,
                    )
                    if was_saved:
                        saved += 1
                        status = "已保存"
                        print(f"[已保存] {url}", flush=True)
                    elif was_duplicate:
                        duplicates += 1
                        status = "内容重复，已跳过"
            except Exception as exc:
                failed += 1
                status = str(exc)
                print(f"[下载失败] {url} -> {exc}", flush=True)

            self.progress.emit(index, len(self.urls), url, status)

        self.completed.emit(
            saved, duplicates, failed, self.cancel_event.is_set(), ""
        )


class ImageDownloaderWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("动态网页图片下载器")
        self.resize(1100, 780)

        self.stage = "idle"
        self.cancel_requested = False
        self.page_url = ""
        self.discovered: list[str] = []
        self.discovered_set: set[str] = set()
        self.scroll_steps = 0
        self.stable_bottom_steps = 0
        self.bottom_hits = 0
        self.previous_height = 0
        self.robots_thread: RobotsCheckThread | None = None
        self.download_thread: ImageDownloadThread | None = None
        self.worker_threads: list[QThread] = []

        profile = QWebEngineProfile.defaultProfile()
        profile.setHttpUserAgent(USER_AGENT)
        self.web_view = QWebEngineView()
        self.web_view.loadFinished.connect(self.on_page_loaded)

        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("https://example.com/gallery")
        downloads = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DownloadLocation
        )
        if not downloads:
            home = QStandardPaths.writableLocation(
                QStandardPaths.StandardLocation.HomeLocation
            )
            downloads = str(Path(home) / "Downloads")
        self.folder_input = QLineEdit(
            str(Path(downloads) / "ImageDownloader")
        )
        self.folder_input.setReadOnly(True)

        self.limit_input = QSpinBox()
        self.limit_input.setRange(1, 5000)
        self.limit_input.setValue(200)
        self.start_button = QPushButton("开始")
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setEnabled(False)
        self.folder_button = QPushButton("选择…")
        self.status_label = QLabel("输入单页 URL 开始抓取。")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)

        form = QFormLayout()
        form.addRow("网页 URL：", self.url_input)

        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder_input, 1)
        folder_row.addWidget(self.folder_button)
        form.addRow("保存到：", folder_row)
        form.addRow("下载上限：", self.limit_input)

        buttons = QHBoxLayout()
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.cancel_button)

        layout = QVBoxLayout()
        layout.addLayout(form)
        layout.addLayout(buttons)
        layout.addWidget(self.status_label)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.web_view, 1)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.start_button.clicked.connect(self.start)
        self.cancel_button.clicked.connect(self.cancel)
        self.folder_button.clicked.connect(self.choose_folder)
        self.scroll_timer = QTimer(self)
        self.scroll_timer.setSingleShot(True)
        self.scroll_timer.timeout.connect(self.scroll_and_collect)

    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "选择图片保存目录", self.folder_input.text()
        )
        if folder:
            self.folder_input.setText(folder)

    def set_busy(self, busy: bool) -> None:
        self.start_button.setEnabled(not busy)
        self.cancel_button.setEnabled(busy)
        self.url_input.setEnabled(not busy)
        self.limit_input.setEnabled(not busy)
        self.folder_button.setEnabled(not busy)

    def start(self) -> None:
        try:
            self.page_url = normalize_page_url(self.url_input.text())
        except ValueError as exc:
            QMessageBox.warning(self, "URL 无效", str(exc))
            return

        self.discovered.clear()
        self.discovered_set.clear()
        self.scroll_steps = 0
        self.stable_bottom_steps = 0
        self.bottom_hits = 0
        self.previous_height = 0
        self.cancel_requested = False
        self.stage = "checking"
        self.set_busy(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setText("正在检查网页 robots.txt…")

        worker = RobotsCheckThread(self.page_url)
        self.robots_thread = worker
        self.worker_threads.append(worker)
        worker.checked.connect(self.on_robots_checked)
        worker.finished.connect(
            lambda worker=worker: self.clear_robots_thread(worker)
        )
        worker.start()

    def clear_robots_thread(self, worker: QThread) -> None:
        if self.robots_thread is worker:
            self.robots_thread = None
        if worker in self.worker_threads:
            self.worker_threads.remove(worker)

    def on_robots_checked(
        self, allowed: bool, url: str, error: str
    ) -> None:
        if self.stage != "checking":
            return
        if self.cancel_requested:
            self.finish("已取消。")
            return
        if not allowed:
            self.finish(error or "网页抓取未获许可。")
            return

        self.stage = "loading"
        self.status_label.setText("robots.txt 允许访问，正在加载网页…")
        self.web_view.setUrl(QUrl(url))

    def on_page_loaded(self, ok: bool) -> None:
        if self.stage != "loading":
            return
        if not ok:
            self.finish("网页加载失败。")
            return

        self.stage = "crawling"
        self.status_label.setText("页面加载完成，准备开始滚动…")
        QTimer.singleShot(1200, self.scroll_and_collect)

    def scroll_and_collect(self) -> None:
        if self.stage != "crawling":
            return

        script = """
(() => {
  try {
    const found = new Set();
    const add = value => {
      if (!value) return;
      try {
        const url = new URL(value, document.baseURI);
        if (url.protocol === "http:" || url.protocol === "https:") {
          url.hash = "";
          found.add(url.href);
        }
      } catch (_) {}
    };
    const addSrcset = value => {
      if (value) {
        value.split(",").forEach(candidate =>
          add(candidate.trim().split(/\\s+/)[0])
        );
      }
    };
    document.querySelectorAll("img").forEach(img => {
      add(img.currentSrc || img.src);
      ["data-src", "data-original", "data-lazy-src", "data-original-src"]
        .forEach(name => add(img.getAttribute(name)));
      addSrcset(img.getAttribute("srcset"));
      addSrcset(img.getAttribute("data-srcset"));
    });
    document.querySelectorAll("source[srcset]").forEach(node =>
      addSrcset(node.getAttribute("srcset"))
    );
    document.querySelectorAll("[style]").forEach(node => {
      const style = node.getAttribute("style") || "";
      for (const match of style.matchAll(/url\\(\\s*['"]?([^'")]+)['"]?\\s*\\)/gi)) {
        add(match[1]);
      }
    });
    const bodyHeight = document.body ? document.body.scrollHeight : 0;
    const docHeight = document.documentElement ? document.documentElement.scrollHeight : 0;
    const height = Math.max(bodyHeight, docHeight);
    const y = window.scrollY;
    const viewport = window.innerHeight;
    window.scrollBy(0, Math.max(400, viewport * 0.8));
    return JSON.stringify({
      urls: Array.from(found),
      height,
      y,
      viewport,
      readyState: document.readyState,
      title: document.title
    });
  } catch (e) {
    return JSON.stringify({ error: String(e) });
  }
})()
"""
        self.web_view.page().runJavaScript(script, self.on_scroll_result)

    def on_scroll_result(self, result: object) -> None:
        if self.stage != "crawling":
            return

        result_data = result
        if isinstance(result_data, str):
            if not result_data:
                self.scroll_steps += 1
                if self.scroll_steps >= 45:
                    self.begin_downloads()
                else:
                    self.scroll_timer.start(600)
                return
            try:
                result_data = json.loads(result_data)
            except Exception as exc:
                print(f"[JS解析失败] {exc}", flush=True)
                return

        if not isinstance(result_data, dict):
            return

        if "error" in result_data:
            self.finish(f"页面脚本错误：{result_data['error']}")
            return

        added = 0
        for raw_url in result_data.get("urls", []):
            url = normalize_image_url(raw_url)
            if url and url not in self.discovered_set:
                self.discovered_set.add(url)
                self.discovered.append(url)
                added += 1

        self.scroll_steps += 1
        height = int(result_data.get("height", 0) or 0)
        y = float(result_data.get("y", 0) or 0)
        viewport = int(result_data.get("viewport", 0) or 0)
        at_bottom = (y + viewport) >= (height - 4)

        if at_bottom and height == self.previous_height and added == 0:
            self.stable_bottom_steps += 1
        else:
            self.stable_bottom_steps = 0

        if at_bottom:
            self.bottom_hits += 1
        else:
            self.bottom_hits = 0

        self.previous_height = height

        self.status_label.setText(
            f"正在滚动页面… 第 {self.scroll_steps} 步，已发现 {len(self.discovered)} 张图片"
        )
        print(
            f"[滚动] step={self.scroll_steps}, y={int(y)}/{height}, "
            f"added={added}, total={len(self.discovered)}, "
            f"bottom_hits={self.bottom_hits}",
            flush=True,
        )

        if (
            self.scroll_steps >= 45
            or self.stable_bottom_steps >= 3
            or self.bottom_hits >= 8
        ):
            self.begin_downloads()
        else:
            self.scroll_timer.start(600)

    def begin_downloads(self) -> None:
        if self.stage != "crawling":
            return

        urls = self.discovered[: self.limit_input.value()]
        if not urls:
            self.finish("页面中没有发现可下载的图片。")
            return

        self.stage = "downloading"
        self.progress_bar.setRange(0, len(urls))
        self.progress_bar.setValue(0)
        self.status_label.setText(
            f"发现 {len(self.discovered)} 张图片，准备下载前 {len(urls)} 张…"
        )

        worker = ImageDownloadThread(
            urls, Path(self.folder_input.text()), self.page_url
        )
        self.download_thread = worker
        self.worker_threads.append(worker)
        worker.progress.connect(self.on_download_progress)
        worker.completed.connect(self.on_download_completed)
        worker.finished.connect(
            lambda worker=worker: self.clear_download_thread(worker)
        )
        worker.start()

    def on_download_progress(
        self, index: int, total: int, url: str, status: str
    ) -> None:
        self.progress_bar.setValue(index)
        filename = Path(urllib.parse.urlsplit(url).path).name or url
        self.status_label.setText(
            f"{index}/{total}  {filename} — {status}"
        )

    def on_download_completed(
        self,
        saved: int,
        duplicates: int,
        failed: int,
        cancelled: bool,
        error: str,
    ) -> None:
        if error:
            message = f"下载失败：{error}"
        elif cancelled:
            message = (
                f"已取消。已保存 {saved} 张，重复跳过 {duplicates} 张。"
            )
        else:
            message = (
                f"完成：保存 {saved} 张，重复跳过 {duplicates} 张，"
                f"跳过或失败 {failed} 张。"
            )
        self.finish(message)

    def clear_download_thread(self, worker: QThread) -> None:
        if self.download_thread is worker:
            self.download_thread = None
        if worker in self.worker_threads:
            self.worker_threads.remove(worker)

    def cancel(self) -> None:
        if self.stage == "checking":
            self.cancel_requested = True
            if self.robots_thread and self.robots_thread.isRunning():
                self.robots_thread.requestInterruption()
            self.cancel_button.setEnabled(False)
            self.status_label.setText("正在取消 robots.txt 检查…")
        elif self.stage in {"loading", "crawling"}:
            self.scroll_timer.stop()
            self.web_view.stop()
            self.finish("已取消。")
        elif self.stage == "downloading" and self.download_thread:
            self.download_thread.cancel()
            self.cancel_button.setEnabled(False)
            self.status_label.setText("正在取消…")

    def finish(self, message: str) -> None:
        self.stage = "idle"
        self.cancel_requested = False
        self.scroll_timer.stop()
        self.set_busy(False)
        if self.progress_bar.maximum() == 0:
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(0)
        self.status_label.setText(message)

    def closeEvent(self, event) -> None:
        self.scroll_timer.stop()
        self.web_view.stop()
        for worker in list(self.worker_threads):
            if isinstance(worker, ImageDownloadThread):
                worker.cancel()
            elif isinstance(worker, RobotsCheckThread):
                worker.requestInterruption()
            worker.wait()
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    window = ImageDownloaderWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())