import os
import sys
import threading
import queue
import time

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

import pymupdf as fitz
from PIL import Image as PILImage, ImageDraw
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Static
from textual_image.widget import AutoImage


ZOOM = 1.5


class ReloadHandler(FileSystemEventHandler):
    """Watches the PDF's parent directory (not the file itself — some
    editors save by deleting and recreating a file, which would otherwise
    make a direct file-watch lose track of it once the original file
    disappears). Debounces rapid-fire events into a single reload, so a
    burst of filesystem activity from one save doesn't trigger repeated
    reloads."""

    DEBOUNCE_SECONDS = 0.3

    def __init__(self, app, filename):
        self.app = app
        self.filename = filename
        self._timer = None

    def on_any_event(self, event):
        if event.is_directory:
            return
        if os.path.basename(event.src_path) != self.filename:
            return  # some other file in the same directory changed, ignore

        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(self.DEBOUNCE_SECONDS, self._trigger_reload)
        self._timer.daemon = True
        self._timer.start()

    def _trigger_reload(self):
        # This runs on the debounce timer's own thread, not the main app
        # thread — call_from_thread hands the actual reload work back to
        # Textual's event loop, where it's safe to touch UI widgets.
        self.app.call_from_thread(self.app.reload_document)


class PdshlApp(App):
    """Phase 6: watches the PDF file on disk and automatically reloads +
    re-renders when it changes, on top of Phase 4's background prerendering."""

    BINDINGS = [
        Binding("j", "next_page", "Next page"),
        Binding("k", "prev_page", "Prev page"),
        Binding("g", "start_goto", "Go to page"),
        Binding("slash", "start_search", "Search"),
        Binding("n", "search_next", "Next match"),
        Binding("escape", "clear_highlight", "Back to plain page"),
        Binding("q", "quit", "Quit"),
    ]

    CSS = """
    #status {
        dock: bottom;
        height: 1;
        background: $panel;
    }
    """

    def __init__(self, pdf_path: str):
        super().__init__()
        self.pdf_path = pdf_path
        self.doc = None
        self.page_index = 0
        self.num_pages = 0
        self.mode = "normal"  # "normal", "goto", or "search"
        self.input_buffer = ""
        self.last_search = ""
        self.highlight_page = None
        self.highlight_rects = []

        # --- Phase 4 concurrency state ---
        # Only one thread is ever allowed to call into the MuPDF document at
        # once (its C internals aren't guaranteed safe for simultaneous
        # calls from multiple threads) — this lock enforces that, whether
        # the call comes from the main thread (a synchronous render) or the
        # background worker (a prerender).
        self.doc_lock = threading.Lock()

        # Rendered-page cache: page index -> PIL Image (unmodified, no
        # search highlight baked in — that's applied fresh each render).
        self.image_cache = {}
        self.cache_lock = threading.Lock()

        # Background worker reads page indices from this queue and
        # prerenders them into image_cache.
        self.render_queue = queue.Queue()
        self.worker_thread = None

        # --- Phase 6 hot-reload state ---
        self.observer = None
        self.last_reload_time = 0.0
        # Minimum time between two actual reloads. If a single external
        # write generates more than one filesystem event further apart
        # than the debounce window can fully collapse, two near-
        # simultaneous image transmissions to the terminal can collide
        # and corrupt the kitty-protocol display (seen as a black page).
        # This cooldown drops a reload that arrives too soon after the
        # last one, so only a single clean re-render happens per change.
        self.RELOAD_COOLDOWN = 1.0

    def compose(self) -> ComposeResult:
        yield AutoImage(id="page-image")
        yield Static(id="status")

    def on_mount(self) -> None:
        self.doc = fitz.open(self.pdf_path)
        self.num_pages = self.doc.page_count

        self.worker_thread = threading.Thread(
            target=self._prerender_worker, daemon=True
        )
        self.worker_thread.start()

        self._start_watching()

        self.render_page()

    def _start_watching(self) -> None:
        watch_dir = os.path.dirname(os.path.abspath(self.pdf_path)) or "."
        filename = os.path.basename(self.pdf_path)

        handler = ReloadHandler(self, filename)
        self.observer = Observer()
        self.observer.schedule(handler, watch_dir, recursive=False)
        self.observer.daemon = True
        self.observer.start()

    def reload_document(self) -> None:
        """Called (via call_from_thread) when the watched PDF file changes
        on disk. Reopens it, clears the now-possibly-stale render cache,
        and re-renders whatever page the user is currently looking at."""
        now = time.time()
        if now - self.last_reload_time < self.RELOAD_COOLDOWN:
            return  # too soon after the last reload, skip to avoid overlapping image transmissions
        self.last_reload_time = now

        with self.doc_lock:
            try:
                new_doc = fitz.open(self.pdf_path)
            except Exception:
                return  # file might be mid-write (editor still saving); ignore, try again next event
            old_doc = self.doc
            self.doc = new_doc
            self.num_pages = new_doc.page_count
            old_doc.close()

        with self.cache_lock:
            self.image_cache.clear()  # old cached pages may no longer match the new content

        if self.page_index >= self.num_pages:
            self.page_index = max(0, self.num_pages - 1)

        self.highlight_page = None
        self.highlight_rects = []

        self.render_page()
        self.show_normal_status("file changed on disk — reloaded")

    def _prerender_worker(self) -> None:
        """Runs forever on a background thread. Pulls page indices off
        render_queue and renders them into image_cache, so they're already
        available by the time the user navigates there."""
        while True:
            idx = self.render_queue.get()
            with self.cache_lock:
                if idx in self.image_cache:
                    continue  # someone already rendered this, skip
            try:
                with self.doc_lock:
                    page = self.doc[idx]
                    pix = page.get_pixmap(matrix=fitz.Matrix(ZOOM, ZOOM))
                    img = PILImage.frombytes(
                        "RGB", [pix.width, pix.height], pix.samples
                    )
                with self.cache_lock:
                    self.image_cache[idx] = img
            except Exception:
                pass  # a failed prerender just means a normal-speed render
                # will happen later when the user actually gets there

    def get_rendered_page(self, idx: int) -> PILImage.Image:
        """Return the plain rendered image for a page — from cache if a
        background prerender already finished it, otherwise render it
        synchronously right now (and cache the result)."""
        with self.cache_lock:
            cached = self.image_cache.get(idx)
        if cached is not None:
            return (
                cached.copy()
            )  # copy so highlight-drawing never mutates the cached version

        with self.doc_lock:
            page = self.doc[idx]
            pix = page.get_pixmap(matrix=fitz.Matrix(ZOOM, ZOOM))
            img = PILImage.frombytes("RGB", [pix.width, pix.height], pix.samples)

        with self.cache_lock:
            self.image_cache[idx] = img
        return img.copy()

    def queue_prerender_neighbors(self) -> None:
        """Ask the background worker to prerender the pages just before and
        after the current one, if they aren't already cached."""
        for neighbor in (self.page_index + 1, self.page_index - 1):
            if 0 <= neighbor < self.num_pages:
                with self.cache_lock:
                    already_cached = neighbor in self.image_cache
                if not already_cached:
                    self.render_queue.put(neighbor)

    def render_page(self) -> None:
        img = self.get_rendered_page(self.page_index)

        if self.highlight_page == self.page_index and self.highlight_rects:
            draw = ImageDraw.Draw(img, "RGBA")
            for rect in self.highlight_rects:
                box = (rect.x0 * ZOOM, rect.y0 * ZOOM, rect.x1 * ZOOM, rect.y1 * ZOOM)
                draw.rectangle(
                    box, fill=(255, 255, 0, 90), outline=(255, 165, 0, 255), width=2
                )

        image_widget = self.query_one("#page-image", AutoImage)
        image_widget.image = img

        self.show_normal_status()
        self.queue_prerender_neighbors()

    def show_normal_status(self, message: str = "") -> None:
        status = self.query_one("#status", Static)
        base = (
            f"{self.pdf_path} — page {self.page_index + 1}/{self.num_pages}   "
            f"(j/k page, g goto, / search, n next-match, q quit)"
        )
        status.update(f"{message}   {base}" if message else base)

    def show_input_status(self, label: str) -> None:
        status = self.query_one("#status", Static)
        status.update(f"{label}: {self.input_buffer}_")

    def action_next_page(self) -> None:
        if self.mode != "normal":
            return
        if self.page_index < self.num_pages - 1:
            self.page_index += 1
            self.render_page()

    def action_prev_page(self) -> None:
        if self.mode != "normal":
            return
        if self.page_index > 0:
            self.page_index -= 1
            self.render_page()

    def action_start_goto(self) -> None:
        if self.mode != "normal":
            return
        self.mode = "goto"
        self.input_buffer = ""
        self.show_input_status("Go to page")

    def action_start_search(self) -> None:
        if self.mode != "normal":
            return
        self.mode = "search"
        self.input_buffer = ""
        self.show_input_status("Search")

    def action_search_next(self) -> None:
        if self.mode != "normal" or not self.last_search:
            return
        self.run_search(self.last_search, start_page=self.page_index + 1)

    def action_clear_highlight(self) -> None:
        if self.mode != "normal":
            return
        self.highlight_page = None
        self.highlight_rects = []
        self.render_page()

    def run_search(self, term: str, start_page: int) -> None:
        term_lower = term.lower()
        for offset in range(self.num_pages):
            idx = (start_page + offset) % self.num_pages
            with self.doc_lock:
                page_text = self.doc[idx].get_text()
            if term_lower in page_text.lower():
                self.page_index = idx
                with self.doc_lock:
                    self.highlight_rects = self.doc[idx].search_for(term)
                self.highlight_page = idx
                self.render_page()
                self.show_normal_status(f"found '{term}'")
                return
        self.highlight_page = None
        self.highlight_rects = []
        self.render_page()
        self.show_normal_status(f"no match for '{term}'")

    def on_key(self, event) -> None:
        if self.mode not in ("goto", "search"):
            return

        key = event.key
        event.stop()

        if key == "enter":
            value = self.input_buffer
            mode = self.mode
            self.mode = "normal"

            if mode == "goto":
                if value.isdigit():
                    target = int(value) - 1
                    if 0 <= target < self.num_pages:
                        self.page_index = target
                self.render_page()

            elif mode == "search":
                if value:
                    self.last_search = value
                    self.run_search(value, start_page=self.page_index)
                else:
                    self.render_page()

        elif key == "escape":
            self.mode = "normal"
            self.render_page()

        elif key == "backspace":
            self.input_buffer = self.input_buffer[:-1]
            label = "Go to page" if self.mode == "goto" else "Search"
            self.show_input_status(label)

        elif key == "space":
            if self.mode == "goto":
                return
            self.input_buffer += " "
            label = "Go to page" if self.mode == "goto" else "Search"
            self.show_input_status(label)

        elif len(key) == 1:
            if self.mode == "goto" and not key.isdigit():
                return
            self.input_buffer += key
            label = "Go to page" if self.mode == "goto" else "Search"
            self.show_input_status(label)


def main():
    if len(sys.argv) != 2:
        print("Usage: python3 -m src.pdshl.app path/to/file.pdf")
        sys.exit(1)

    app = PdshlApp(sys.argv[1])
    app.run()


if __name__ == "__main__":
    main()
