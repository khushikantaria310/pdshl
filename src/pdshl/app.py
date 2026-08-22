import sys

import pymupdf as fitz
from PIL import Image as PILImage
from textual.app import App, ComposeResult
from textual_image.widget import AutoImage


class PdshlApp(App):
    """A bare-minimum viewer: renders page 0 of a PDF as a static image."""

    def __init__(self, pdf_path: str):
        super().__init__()
        self.pdf_path = pdf_path

    def compose(self) -> ComposeResult:
        yield AutoImage(id="page-image")

    def on_mount(self) -> None:
        doc = fitz.open(self.pdf_path)
        page = doc[0]

        matrix = fitz.Matrix(1.5, 1.5)
        pix = page.get_pixmap(matrix=matrix)

        img = PILImage.frombytes("RGB", [pix.width, pix.height], pix.samples)

        image_widget = self.query_one("#page-image", AutoImage)
        image_widget.image = img


def main():
    if len(sys.argv) != 2:
        print("Usage: python3 -m src.pdshl.app path/to/file.pdf")
        sys.exit(1)

    app = PdshlApp(sys.argv[1])
    app.run()


if __name__ == "__main__":
    main()
