import pymupdf as fitz  # PyMuPDF's newer import name (avoids a deprecation warning)

PDF_PATH = (
    "/home/khushi/Documents/bio1.pdf"  # change this to a real PDF you have lying around
)
OUTPUT_PATH = "phase0_output.png"
ZOOM = 1.5

# 1. Open the PDF
doc = fitz.open(PDF_PATH)

# 2. First sanity check: how many pages?
print(f"Opened '{PDF_PATH}' — {doc.page_count} page(s)")

# 3. Grab the first page
page = doc[0]

# 4. Render it to a pixmap (a grid of pixel colors) at the given zoom level
matrix = fitz.Matrix(ZOOM, ZOOM)
pix = page.get_pixmap(matrix=matrix)

# 5. Save the pixmap straight to a PNG file
pix.save(OUTPUT_PATH)

# 6. Second sanity check: confirm the dimensions look reasonable
print(f"Saved '{OUTPUT_PATH}' — {pix.width}x{pix.height} pixels")
