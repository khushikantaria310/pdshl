import os
import pymupdf as fitz
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from PIL import Image as PILImage, ImageDraw

def create_messy_pdfs(output_dir="/tmp/messy_pdfs"):
    os.makedirs(output_dir, exist_ok=True)
    
    # 1. Scanned-like PDF (page contains a raw image, no searchable text)
    scanned_pdf_path = os.path.join(output_dir, "scanned.pdf")
    img = PILImage.new("RGB", (600, 800), color=(240, 240, 240))
    draw = ImageDraw.Draw(img)
    draw.rectangle([100, 100, 500, 300], fill=(200, 220, 255))
    draw.text((120, 150), "Scanned Invoice #9988", fill=(0, 0, 0))
    img_path = os.path.join(output_dir, "temp_scan.png")
    img.save(img_path)
    
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    page.insert_image(page.rect, filename=img_path)
    doc.save(scanned_pdf_path)
    doc.close()
    
    # 2. Form PDF with interactive/form fields or text boxes
    form_pdf_path = os.path.join(output_dir, "form.pdf")
    c = canvas.Canvas(form_pdf_path, pagesize=letter)
    c.drawString(100, 750, "Application Form")
    c.drawString(100, 700, "Name: ______________________")
    c.drawString(100, 650, "Date: ______________________")
    c.save()
    
    # 3. Large page count PDF (e.g. 200 pages)
    large_pdf_path = os.path.join(output_dir, "large.pdf")
    c = canvas.Canvas(large_pdf_path, pagesize=letter)
    for i in range(1, 201):
        c.drawString(100, 750, f"Page number {i} of the huge document.")
        c.showPage()
    c.save()
    
    print(f"Created messy test PDFs in {output_dir}")

if __name__ == "__main__":
    create_messy_pdfs()
