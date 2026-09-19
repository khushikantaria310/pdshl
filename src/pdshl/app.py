import os
import sys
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
from textual.widgets import Static, ListView, ListItem, Label
from textual_image.widget import AutoImage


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
        Binding("o", "toggle_toc", "Table of contents"),
        Binding("q", "quit", "Quit"),
    ]

    CSS = """
    Screen {
        align: center middle;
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
    #page-image.-hidden {
        display: none;
    }
    #page-image {
        width: auto;
        height: auto;
        content-align: center middle;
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
        yield AutoImage(id="page-image")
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

        self.query_one("#page-image", AutoImage).add_class("-hidden")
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
            self.query_one("#page-image", AutoImage).remove_class("-hidden")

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

        self.query_one("#page-image", AutoImage).add_class("-hidden")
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
        self.query_one("#page-image", AutoImage).remove_class("-hidden")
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

        self.show_normal_status()
        self.queue_prerender_neighbors()

    def show_normal_status(self, message: str = "") -> None:
        status = self.query_one("#status", Static)
        invert_flag = " [inverted]" if self.invert_colors else ""
        base = (
            f"{self.pdf_path} — page {self.page_index + 1}/{self.num_pages}   "
            f"zoom {self.zoom:.2f}x{invert_flag}   "
            f"(j/k page, g goto, / search, n next-match, +/- zoom, i invert, h save-highlight, o toc, q quit)"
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

    def action_clear_highlight(self) -> None:
        if self.mode == "toc":
            self._exit_toc_mode()
            return
        if self.mode != "normal":
            return
        self.highlight_page = None
        self.highlight_rects = []
        self.render_page()

    def action_zoom_in(self) -> None:
        if self.mode != "normal":
            return
        self.zoom = min(self.zoom + 0.25, 4.0)
        self.show_normal_status()  # instant feedback: status bar's zoom number updates right away
        self._schedule_zoom_rerender()

    def action_zoom_out(self) -> None:
        if self.mode != "normal":
            return
        self.zoom = max(self.zoom - 0.25, 0.5)
        self.show_normal_status()
        self._schedule_zoom_rerender()

    def action_toggle_invert(self) -> None:
        if self.mode != "normal":
            return
        self.invert_colors = not self.invert_colors
        self.render_page()  # invert is applied at display time, not cached, so no cache clear needed

    def _schedule_zoom_rerender(self) -> None:
        """Debounces zoom key presses: mashing +/- several times quickly
        used to trigger one full image re-render (and one kitty-protocol
        transmission) per keystroke, which could collide and flicker —
        the same underlying issue as the hot-reload flicker bug. This
        waits until presses stop for a moment, then does exactly one
        clean re-render at the final zoom level."""
        if self._zoom_timer is not None:
            self._zoom_timer.stop()
        self._zoom_timer = self.set_timer(0.15, self._do_zoom_rerender)

    def _do_zoom_rerender(self) -> None:
        """Every cached page image was rendered at an OLD zoom level, so
        it's now the wrong size/resolution — clear everything and let
        pages re-render fresh (current page immediately, neighbors via the
        background worker as usual)."""
        with self.cache_lock:
            self.image_cache.clear()
        self.render_page()

    def action_save_highlight(self) -> None:
        """Save the current search highlight as a REAL, permanent
        annotation — but always into a new copy of the file, never
        overwriting the original PDF you opened. Multiple saves in one
        session accumulate into the same '_annotated' copy, since the
        in-memory document keeps every annotation added so far."""
        if self.mode != "normal":
            return
        if self.highlight_page != self.page_index or not self.highlight_rects:
            self.show_normal_status("no active highlight to save")
            return

        with self.doc_lock:
            page = self.doc[self.page_index]
            for rect in self.highlight_rects:
                page.add_highlight_annot(rect)

            base, ext = os.path.splitext(self.pdf_path)
            annotated_path = f"{base}_annotated{ext}"
            try:
                self.doc.save(annotated_path)
            except Exception as e:
                self.show_normal_status(f"error saving: {e}")
                return

        self.show_normal_status(
            f"highlight saved to {os.path.basename(annotated_path)}"
        )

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
        # Zoom is handled here by checking the actual typed CHARACTER,
        # rather than via BINDINGS with a guessed key name. Different
        # terminals and keyboard protocols (kitty's enhanced protocol
        # included) report punctuation keys like '+'/'-' under
        # inconsistent internal names ("plus", "equal", "kp_add", etc.),
        # so matching the literal character the user typed is far more
        # reliable than guessing every possible name.
        if self.mode == "normal":
            char = getattr(event, "character", None)
            if char in ("+", "="):
                self.action_zoom_in()
                event.stop()
                return
            if char == "-":
                self.action_zoom_out()
                event.stop()
                return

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
