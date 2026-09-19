import pytest
import os
from pdshl.app import PdshlApp

@pytest.mark.asyncio
async def test_messy_scanned_pdf():
    path = "/tmp/messy_pdfs/scanned.pdf"
    app = PdshlApp(pdf_path=path)
    async with app.run_test():
        assert app.num_pages == 1
        img = app.get_rendered_page(0)
        assert img is not None
        assert img.size[0] > 0
        app.run_search("Invoice", start_page=0)

@pytest.mark.asyncio
async def test_messy_large_pdf():
    path = "/tmp/messy_pdfs/large.pdf"
    app = PdshlApp(pdf_path=path)
    async with app.run_test():
        assert app.num_pages == 200
        app.page_index = 150
        app.render_page()
        app.run_search("Page number 180", start_page=0)
        assert app.page_index == 179

@pytest.mark.asyncio
async def test_messy_form_pdf():
    path = "/tmp/messy_pdfs/form.pdf"
    app = PdshlApp(pdf_path=path)
    async with app.run_test():
        assert app.num_pages == 1
        app.run_search("Application Form", start_page=0)
