import os
import sys
import shutil
import subprocess
import threading
import queue
import time
import asyncio

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

import pymupdf as fitz
from PIL import Image as PILImage, ImageDraw, ImageOps
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import ScrollableContainer
from textual.widgets import Static, ListView, ListItem, Label
from textual_image.widget import AutoImage
from textual_image._terminal import get_cell_size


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
    """A terminal PDF viewer with file-manager-style picking, table of
    contents navigation, search+highlight, hot reload, prerendering, zoom,
    color inversion, animated transitions, and highlight-saving."""

    BINDINGS = [
        Binding("j", "next_page", "Next page"),
        Binding("k", "prev_page", "Prev page"),
        Binding("g", "start_goto", "Go to page"),
        Binding("slash", "start_search", "Search"),
        Binding("n", "search_next", "Next match"),
        Binding("escape", "clear_highlight", "Back to plain page"),
        Binding("i", "toggle_invert", "Invert colors"),
        Binding("h", "save_highlight", "Save highlight"),
        Binding("y", "copy_text", "Copy page/match text"),
        Binding("f", "cycle_view_mode", "Fit mode"),
        Binding("ctrl+u", "scroll_page_up", "Scroll up", show=False),
        Binding("ctrl+d", "scroll_page_down", "Scroll down", show=False),
        Binding("o", "toggle_toc", "Table of contents"),
        Binding("q", "quit", "Quit"),
    ]

    CSS = """
    Screen {
        align: center middle;
    }
    #page-scroll {
        width: 100%;
        height: 1fr;
        align: center top;
    }
    #status {
        dock: bottom;
        height: 1;
        background: $panel;
    }
    #file-list, #toc-list {
        display: none;
    }
    #file-list.-visible, #toc-list.-visible {
        display: block;
    }
    #page-scroll.-hidden {
        display: none;
    }
    """

    def __init__(self, pdf_path: str = None, start_dir: str = None):
        super().__init__()
        self.pdf_path = pdf_path
        self.start_dir = start_dir
        self.picker_files = []  # populated when starting in picker mode
        self.toc_entries = []  # populated when the TOC panel is opened
        self.doc = None
        self.page_index = 0
        self.num_pages = 0
        self.mode = "normal"  # "normal", "goto", "search", "picker", or "toc"
        self.input_buffer = ""
        self.last_search = ""
        self.highlight_page = None
        self.highlight_rects = []
        self.view_mode = "fit-page"
        self._last_displayed_page = None

        # Cache of fitz.TextPage objects built by running Tesseract OCR on
        # a page's rendered image — only populated for pages that have no
        # real embedded text (e.g. scanned/photographed pages), and only
        # the first time each such page is actually searched, since OCR is
        # far slower than PyMuPDF's native text lookup and we don't want
        # to pay that cost for pages nobody ever searches.
        self.ocr_textpage_cache = {}
        self.ocr_unavailable = False  # set True if tesseract isn't installed

        # --- Phase 7 polish state ---
        self.zoom = 1.5
        self.invert_colors = False
        self._zoom_timer = None
        self._animating = False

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
        yield ScrollableContainer(
            AutoImage(id="page-image"),
            id="page-scroll",
        )
        yield ListView(id="file-list")
        yield ListView(id="toc-list")
        yield Static(id="status")

    def on_mount(self) -> None:
        if self.pdf_path is None:
            self._enter_picker_mode()
        else:
            self._open_document_and_start()

    def _open_document_and_start(self) -> None:
        """The real startup logic: open the PDF, spin up the background
        renderer and file watcher, and show the first page. Runs either
        directly on app startup (a file was given on the command line),
        or after the user picks a file from the picker screen."""
        self.doc = fitz.open(self.pdf_path)
        self.num_pages = self.doc.page_count

        self.worker_thread = threading.Thread(
            target=self._prerender_worker, daemon=True
        )
        self.worker_thread.start()

        self._start_watching()

        self.mode = "normal"
        self.render_page()

    def _enter_picker_mode(self) -> None:
        """No specific PDF was given — show every .pdf file in start_dir as
        a selectable list, file-manager style, instead of opening a reader
        with nothing to show."""
        self.mode = "picker"

        try:
            names = sorted(
                f for f in os.listdir(self.start_dir) if f.lower().endswith(".pdf")
            )
        except OSError as e:
            self.exit(message=f"Couldn't read directory '{self.start_dir}': {e}")
            return

        self.picker_files = [os.path.join(self.start_dir, name) for name in names]

        file_list = self.query_one("#file-list", ListView)
        if not names:
            file_list.append(ListItem(Label("(no PDF files found in this folder)")))
        else:
            for name in names:
                file_list.append(ListItem(Label(name)))

        self.query_one("#page-scroll", ScrollableContainer).add_class("-hidden")
        file_list.add_class("-visible")
        if names:
            file_list.index = (
                0  # highlight the first item by default, like a real file picker
            )
        file_list.focus()

        status = self.query_one("#status", Static)
        status.update(
            f"{self.start_dir} — {len(names)} PDF(s) found   "
            f"(↑/↓ move, Enter open, q quit)"
        )

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Fires when Enter is pressed on a focused ListView item — used by
        BOTH the file picker and the table-of-contents list, distinguished
        by which mode we're currently in."""
        if self.mode == "picker":
            if not self.picker_files:
                return  # the "(no PDF files found)" placeholder has no real file behind it
            index = event.list_view.index
            self.pdf_path = self.picker_files[index]

            file_list = self.query_one("#file-list", ListView)
            file_list.remove_class("-visible")
            self.query_one("#page-scroll", ScrollableContainer).remove_class("-hidden")

            self._open_document_and_start()

        elif self.mode == "toc":
            index = event.list_view.index
            target_page = self.toc_entries[index][2] - 1  # TOC pages are 1-indexed
            if 0 <= target_page < self.num_pages:
                self.page_index = target_page
            self._exit_toc_mode()

    def action_toggle_toc(self) -> None:
        if self.mode == "normal":
            self._enter_toc_mode()
        elif self.mode == "toc":
            self._exit_toc_mode()

    def _enter_toc_mode(self) -> None:
        """Show the PDF's built-in outline/bookmarks (if it has one) as a
        full-screen selectable list — same 'hide the image, show a list'
        pattern as the file picker, since showing a list widget alongside
        the live kitty image caused redraw glitches in earlier testing."""
        with self.doc_lock:
            toc = self.doc.get_toc()

        if not toc:
            self.show_normal_status("this PDF has no table of contents")
            return

        self.toc_entries = toc
        self.mode = "toc"

        toc_list = self.query_one("#toc-list", ListView)
        toc_list.clear()
        for level, title, page_num in toc:
            indent = "  " * (level - 1)
            toc_list.append(ListItem(Label(f"{indent}{title}  (p.{page_num})")))

        self.query_one("#page-scroll", ScrollableContainer).add_class("-hidden")
        toc_list.add_class("-visible")
        toc_list.index = 0  # highlight the first entry by default
        toc_list.focus()

        status = self.query_one("#status", Static)
        status.update(
            f"Table of contents ({len(toc)} entries) — ↑/↓ move, Enter jump, Escape/o close"
        )

    def _exit_toc_mode(self) -> None:
        toc_list = self.query_one("#toc-list", ListView)
        toc_list.remove_class("-visible")
        self.query_one("#page-scroll", ScrollableContainer).remove_class("-hidden")
        self.mode = "normal"
        self.render_page()

    def on_unmount(self) -> None:
        """Called when the app is closing. Stops the file-watcher thread
        cleanly — without this, it's a daemon thread that would otherwise
        keep running (and could fire a reload against an already-closed
        UI) until the whole process exits."""
        if self.observer is not None:
            self.observer.stop()
            self.observer.join(timeout=1)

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
                    pix = page.get_pixmap(matrix=fitz.Matrix(self.zoom, self.zoom))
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
            pix = page.get_pixmap(matrix=fitz.Matrix(self.zoom, self.zoom))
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

        if self.invert_colors:
            img = ImageOps.invert(img)

        if self.highlight_page == self.page_index and self.highlight_rects:
            draw = ImageDraw.Draw(img, "RGBA")
            for rect in self.highlight_rects:
                box = (
                    rect.x0 * self.zoom,
                    rect.y0 * self.zoom,
                    rect.x1 * self.zoom,
                    rect.y1 * self.zoom,
                )
                draw.rectangle(
                    box, fill=(255, 255, 0, 90), outline=(255, 165, 0, 255), width=2
                )

        image_widget = self.query_one("#page-image", AutoImage)
        image_widget.image = img
        self._resize_image_widget(image_widget, img.width, img.height)
        page_scroll = self.query_one("#page-scroll", ScrollableContainer)
        if self._last_displayed_page != self.page_index:
            page_scroll.scroll_to(x=0, y=0, animate=False)
            self._last_displayed_page = self.page_index
        page_scroll.focus()

        self.show_normal_status()
        self.queue_prerender_neighbors()

    def _resize_image_widget(
        self, image_widget: AutoImage, pixel_width: int, pixel_height: int
    ) -> None:
        """Size the image for the active view mode without distorting it."""
        cell = get_cell_size()
        wanted_width = max(1, pixel_width / cell.width)
        wanted_height = max(1, pixel_height / cell.height)
        available_width = max(1, self.size.width)
        available_height = max(1, self.size.height - 1)  # leave room for status
        if self.view_mode == "fit-page":
            scale = min(
                available_width / wanted_width,
                available_height / wanted_height,
            )
            scale *= self.zoom / 1.5
        elif self.view_mode == "fit-width":
            scale = (available_width / wanted_width) * (self.zoom / 1.5)
        else:  # actual size
            scale = 1.0
        image_widget.styles.width = max(1, round(wanted_width * scale))
        image_widget.styles.height = max(1, round(wanted_height * scale))

    def show_normal_status(self, message: str = "") -> None:
        status = self.query_one("#status", Static)
        invert_flag = " [inverted]" if self.invert_colors else ""
        base = (
            f"{self.pdf_path} — page {self.page_index + 1}/{self.num_pages}   "
            f"{self.view_mode} · zoom {self.zoom:.2f}x{invert_flag}   "
            f"(j/k page, Ctrl+u/d scroll, f view, +/- zoom, g goto, / search, n match, i invert, h save, y copy, o toc, q quit)"
        )
        status.update(f"{message}   {base}" if message else base)

    def show_input_status(self, label: str) -> None:
        status = self.query_one("#status", Static)
        status.update(f"{label}: {self.input_buffer}_")

    async def action_next_page(self) -> None:
        if self.mode != "normal" or self._animating:
            return
        if self.page_index < self.num_pages - 1:
            await self._animate_and_switch(
                self.page_index, self.page_index + 1, reverse=False
            )

    async def action_prev_page(self) -> None:
        if self.mode != "normal" or self._animating:
            return
        if self.page_index > 0:
            await self._animate_and_switch(
                self.page_index, self.page_index - 1, reverse=True
            )

    async def _animate_and_switch(
        self, old_idx: int, new_idx: int, reverse: bool
    ) -> None:
        """Slide from the current page to the target page, gallery-swipe
        style: stitch both pages side by side into one wide image, then
        rapidly display shifting crops of that combined image, so it looks
        like the new page slides in while the old one slides out — no
        fading, just repositioning, closer to how a phone photo gallery
        swipes than a crossfade.

        Only the raw page images are animated (no search highlight/invert
        applied mid-swipe, to keep this simple) — the final render_page()
        call at the end applies those correctly on the settled page."""
        self._animating = True
        try:
            old_img = self.get_rendered_page(old_idx)
            new_img = self.get_rendered_page(new_idx)

            if self.invert_colors:
                old_img = ImageOps.invert(old_img)
                new_img = ImageOps.invert(new_img)

            if old_img.size != new_img.size:
                # Unusual (pages normally share the same size) — skip the
                # animation rather than risk a distorted-looking slide.
                self.page_index = new_idx
                self.render_page()
                return

            w, h = old_img.size
            canvas = PILImage.new("RGB", (w * 2, h))
            if not reverse:
                canvas.paste(old_img, (0, 0))
                canvas.paste(new_img, (w, 0))
            else:
                canvas.paste(new_img, (0, 0))
                canvas.paste(old_img, (w, 0))

            image_widget = self.query_one("#page-image", AutoImage)
            frame_count = 8
            for i in range(1, frame_count + 1):
                frac = i / frame_count
                x = int(frac * w) if not reverse else int(w - frac * w)
                image_widget.image = canvas.crop((x, 0, x + w, h))
                await asyncio.sleep(0.02)

            self.page_index = new_idx
            self.render_page()
        finally:
            self._animating = False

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

    def run_search(self, term: str, start_page: int) -> None:
        """Kicks off the search on a background thread so a page that
        needs OCR (see _run_search_blocking) doesn't freeze the UI for
        the few seconds Tesseract takes to run."""
        self.show_normal_status(f"searching for '{term}'...")
        threading.Thread(
            target=self._run_search_blocking,
            args=(term, start_page),
            daemon=True,
        ).start()

    def _run_search_blocking(self, term: str, start_page: int) -> None:
        self.last_search = term
        found_page = None
        found_rects = []

        search_order = list(range(start_page, self.num_pages)) + list(
            range(0, start_page)
        )
        for idx in search_order:
            with self.doc_lock:
                if idx in self.ocr_textpage_cache:
                    # Already OCR'd this page in an earlier search — reuse
                    # both the cached Page object and its TextPage. PyMuPDF
                    # only keeps a WEAK reference from TextPage back to its
                    # parent Page, and two separate self.doc[idx] fetches
                    # for the same index are never considered equal, so we
                    # must keep reusing this exact Page object rather than
                    # re-fetching — otherwise search_for() raises once the
                    # original Page object is garbage collected.
                    page, textpage = self.ocr_textpage_cache[idx]
                    rects = page.search_for(term, textpage=textpage)
                else:
                    page = self.doc[idx]
                    rects = page.search_for(term)
                    has_native_text = bool(page.get_text().strip())

                    if not rects and not has_native_text and not self.ocr_unavailable:
                        # No embedded text at all — likely a scanned image
                        # rather than real text, so normal search can never
                        # find anything here. Fall back to OCR.
                        self.call_from_thread(
                            self.show_normal_status,
                            f"OCR-scanning page {idx + 1}...",
                        )
                        try:
                            # 200 DPI (PyMuPDF's default is a blurry 72)
                            # gives Tesseract enough pixel detail per
                            # character to meaningfully improve accuracy on
                            # photographed pages, at a still-reasonable
                            # OCR time cost per page.
                            textpage = page.get_textpage_ocr(
                                flags=0, full=True, dpi=200
                            )
                        except (RuntimeError, OSError):
                            # Most likely: the `tesseract` binary isn't on $PATH.
                            self.ocr_unavailable = True
                            self.call_from_thread(
                                self.show_normal_status,
                                "OCR unavailable — install tesseract to "
                                "search scanned pages",
                            )
                        else:
                            # Keep `page` alive in the cache alongside its
                            # textpage — see the comment above.
                            self.ocr_textpage_cache[idx] = (page, textpage)
                            rects = page.search_for(term, textpage=textpage)

            if rects:
                found_page = idx
                found_rects = rects
                break

        self.call_from_thread(
            self._finish_search, term, found_page, found_rects
        )

    def _finish_search(self, term: str, found_page, found_rects) -> None:
        """Runs back on the main thread once _run_search_blocking is done,
        so it can safely touch app/widget state."""
        if found_page is not None:
            self.page_index = found_page
            self.highlight_page = found_page
            self.highlight_rects = found_rects
            self.render_page()
            self.show_normal_status(f"found '{term}' on page {found_page + 1}")
        else:
            self.show_normal_status(f"'{term}' not found")

    def action_clear_highlight(self) -> None:
        if self.mode == "normal":
            if self.highlight_page is not None or self.highlight_rects:
                self.highlight_page = None
                self.highlight_rects = []
                self.render_page()
                self.show_normal_status("highlight cleared")

    def action_toggle_invert(self) -> None:
        if self.mode == "normal":
            self.invert_colors = not self.invert_colors
            self.render_page()

    def action_cycle_view_mode(self) -> None:
        if self.mode != "normal":
            return
        modes = ("fit-page", "fit-width", "actual-size")
        self.view_mode = modes[(modes.index(self.view_mode) + 1) % len(modes)]
        page_scroll = self.query_one("#page-scroll", ScrollableContainer)
        page_scroll.scroll_to(x=0, y=0, animate=False)
        self.render_page()

    def action_scroll_page_up(self) -> None:
        if self.mode != "normal":
            return
        page_scroll = self.query_one("#page-scroll", ScrollableContainer)
        page_scroll.scroll_to(
            y=max(0, page_scroll.scroll_y - max(1, page_scroll.size.height - 2)),
            animate=False,
        )

    def action_scroll_page_down(self) -> None:
        if self.mode != "normal":
            return
        page_scroll = self.query_one("#page-scroll", ScrollableContainer)
        page_scroll.scroll_to(
            y=page_scroll.scroll_y + max(1, page_scroll.size.height - 2),
            animate=False,
        )

    def action_zoom_in(self) -> None:
        if self.mode != "normal":
            return
        self.zoom = min(self.zoom + 0.25, 4.0)
        self._schedule_zoom_refresh()

    def action_zoom_out(self) -> None:
        if self.mode != "normal":
            return
        self.zoom = max(self.zoom - 0.25, 0.5)
        self._schedule_zoom_refresh()

    def _schedule_zoom_refresh(self) -> None:
        """Debounce rapid zoom keypresses so we don't hammer PyMuPDF with
        expensive high-res pixmap generation on every single keystroke."""
        if self._zoom_timer is not None:
            self._zoom_timer.cancel()
        self._zoom_timer = threading.Timer(0.25, self._apply_zoom_refresh)
        self._zoom_timer.daemon = True
        self._zoom_timer.start()
        self.show_normal_status(f"zoom {self.zoom:.2f}x")

    def _apply_zoom_refresh(self) -> None:
        with self.cache_lock:
            self.image_cache.clear()  # zoom level changed, cached images are wrong size
        self.call_from_thread(self.render_page)

    def action_save_highlight(self) -> None:
        if self.mode != "normal":
            return
        if self.highlight_page is None or not self.highlight_rects:
            self.show_normal_status("no active highlight to save")
            return

        base, ext = os.path.splitext(self.pdf_path)
        annotated_path = f"{base}_annotated{ext}"

        with self.doc_lock:
            # Open a separate handle to save annotated copy without touching original
            save_doc = fitz.open(self.pdf_path)
            page = save_doc[self.highlight_page]
            for rect in self.highlight_rects:
                annot = page.add_highlight_annot(rect)
                annot.update()
            save_doc.save(annotated_path)
            save_doc.close()

        self.show_normal_status(f"saved highlight to {os.path.basename(annotated_path)}")

    def action_copy_text(self) -> None:
        """Copies text to the system clipboard: the current search match's
        text if one is active on this page, otherwise the whole page's
        text (reusing an already-OCR'd text layer for a scanned page, so
        this also works on pages you've previously searched)."""
        if self.mode != "normal" or self.doc is None:
            return

        with self.doc_lock:
            page = self.doc[self.page_index]

            if self.highlight_page == self.page_index and self.highlight_rects:
                parts = [page.get_textbox(rect) for rect in self.highlight_rects]
                text = " ".join(part.strip() for part in parts if part.strip())
                label = "highlighted match"
            else:
                cached = self.ocr_textpage_cache.get(self.page_index)
                if cached is not None:
                    _, textpage = cached
                    text = page.get_text(textpage=textpage)
                else:
                    text = page.get_text()
                label = f"page {self.page_index + 1} text"

        text = text.strip()
        if not text:
            self.show_normal_status("nothing to copy")
            return

        if self._copy_to_clipboard(text):
            self.show_normal_status(f"copied {label} to clipboard")
        else:
            self.show_normal_status(
                "clipboard copy failed — install wl-clipboard (or xclip)"
            )

    @staticmethod
    def _copy_to_clipboard(text: str) -> bool:
        """Tries wl-copy first (the right tool on Wayland/Hyprland setups),
        falling back to xclip for X11 systems. Returns False rather than
        raising if neither is installed, so a missing clipboard tool is
        just a status message, not a crash."""
        for command in (["wl-copy"], ["xclip", "-selection", "clipboard"]):
            if shutil.which(command[0]) is None:
                continue
            try:
                subprocess.run(
                    command, input=text.encode("utf-8"), check=True, timeout=5
                )
                return True
            except (subprocess.SubprocessError, OSError):
                continue
        return False

    def on_key(self, event) -> None:
        """Global key handler for character-based zoom keys (+ and -), which
        are reported inconsistently across terminals and key names, as well
        as text input handling for goto and search modes."""
        char = event.character
        key = event.key

        if self.mode == "normal":
            if char in ("+", "=") or key in (
                "plus",
                "shift+plus",
                "equals_sign",
                "shift+equals_sign",
                "kp_add",
            ):
                self.action_zoom_in()
                event.prevent_default()
            elif char == "-" or key in ("minus", "shift+minus", "kp_subtract"):
                self.action_zoom_out()
                event.prevent_default()
            return

        # --- Input modes (goto and search) ---
        if self.mode in ("goto", "search"):
            if key == "enter":
                query = self.input_buffer
                self.input_buffer = ""
                if self.mode == "goto":
                    self.mode = "normal"
                    try:
                        target = int(query) - 1
                        if 0 <= target < self.num_pages:
                            self.page_index = target
                            self.render_page()
                        else:
                            self.show_normal_status("page out of range")
                    except ValueError:
                        self.show_normal_status("invalid page number")
                elif self.mode == "search":
                    self.mode = "normal"
                    if query:
                        self.run_search(query, start_page=self.page_index)
                    else:
                        self.render_page()

            elif key == "escape":
                self.mode = "normal"
                self.input_buffer = ""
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
    if len(sys.argv) > 2:
        print("Usage: pdshl [path/to/file.pdf | path/to/folder]")
        sys.exit(1)

    target = sys.argv[1] if len(sys.argv) == 2 else os.getcwd()

    if os.path.isdir(target):
        app = PdshlApp(start_dir=target)
    else:
        app = PdshlApp(pdf_path=target)

    app.run()


if __name__ == "__main__":
    main()
