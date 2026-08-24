import sys

import pymupdf as fitz
from PIL import Image as PILImage
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Static
from textual_image.widget import AutoImage


class PdshlApp(App):
    """Phase 2: static image display + j/k/g page navigation.

    Goto-mode typing is shown in the status bar itself (not a separate
    Input widget) to avoid layout changes that were interfering with the
    kitty-protocol image overlay redrawing correctly.
    """

    BINDINGS = [
        Binding("j", "next_page", "Next page"),
        Binding("k", "prev_page", "Prev page"),
        Binding("g", "start_goto", "Go to page"),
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
        self.mode = "normal"  # "normal" or "goto"
        self.goto_buffer = ""

    def compose(self) -> ComposeResult:
        yield AutoImage(id="page-image")
        yield Static(id="status")

    def on_mount(self) -> None:
        self.doc = fitz.open(self.pdf_path)
        self.num_pages = self.doc.page_count
        self.render_page()

    def render_page(self) -> None:
        page = self.doc[self.page_index]
        matrix = fitz.Matrix(1.5, 1.5)
        pix = page.get_pixmap(matrix=matrix)
        img = PILImage.frombytes("RGB", [pix.width, pix.height], pix.samples)

        image_widget = self.query_one("#page-image", AutoImage)
        image_widget.image = img

        self.show_normal_status()

    def show_normal_status(self) -> None:
        status = self.query_one("#status", Static)
        status.update(
            f"{self.pdf_path} — page {self.page_index + 1}/{self.num_pages}   "
            f"(j/k page, g goto, q quit)"
        )

    def show_goto_status(self) -> None:
        status = self.query_one("#status", Static)
        status.update(f"Go to page: {self.goto_buffer}_")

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
        self.goto_buffer = ""
        self.show_goto_status()

    def on_key(self, event) -> None:
        if self.mode != "goto":
            return  # let normal BINDINGS (j/k/g/q) handle the key as usual

        key = event.key
        event.stop()  # swallow this key so it never reaches j/k/g bindings

        if key == "enter":
            value = self.goto_buffer
            self.mode = "normal"
            if value.isdigit():
                target = int(value) - 1
                if 0 <= target < self.num_pages:
                    self.page_index = target
            self.render_page()

        elif key == "escape":
            self.mode = "normal"
            self.render_page()

        elif key == "backspace":
            self.goto_buffer = self.goto_buffer[:-1]
            self.show_goto_status()

        elif len(key) == 1 and key.isdigit():
            self.goto_buffer += key
            self.show_goto_status()


def main():
    if len(sys.argv) != 2:
        print("Usage: python3 -m src.pdshl.app path/to/file.pdf")
        sys.exit(1)

    app = PdshlApp(sys.argv[1])
    app.run()


if __name__ == "__main__":
    main()
