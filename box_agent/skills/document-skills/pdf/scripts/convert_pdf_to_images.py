import os
import sys


# Converts each page of a PDF to a PNG image.
#
# PyMuPDF ships with the managed desktop Python; pdf2image (which also needs
# Poppler's pdftoppm) is only used when PyMuPDF is unavailable.

DPI = 200


def _pymupdf():
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf
    return pymupdf


def _pages(pdf_path):
    try:
        pymupdf = _pymupdf()
    except ImportError:
        from pdf2image import convert_from_path

        yield from convert_from_path(pdf_path, dpi=DPI)
        return
    from PIL import Image

    with pymupdf.open(pdf_path) as document:
        for page in document:
            # Render the whole MediaBox like pdf2image does by default:
            # fill_pdf_form_with_annotations.py maps image boxes against the
            # MediaBox size, so a CropBox-clipped image would shift fields.
            # The change stays in memory; the source PDF is not written.
            if page.cropbox != page.mediabox:
                page.set_cropbox(page.mediabox)
            pixmap = page.get_pixmap(dpi=DPI, alpha=False)
            yield Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)


def convert(pdf_path, output_dir, max_dim=1000):
    count = 0
    for i, image in enumerate(_pages(pdf_path)):
        # Scale image if needed to keep width/height under `max_dim`
        width, height = image.size
        if width > max_dim or height > max_dim:
            scale_factor = min(max_dim / width, max_dim / height)
            new_width = int(width * scale_factor)
            new_height = int(height * scale_factor)
            image = image.resize((new_width, new_height))

        image_path = os.path.join(output_dir, f"page_{i+1}.png")
        image.save(image_path)
        print(f"Saved page {i+1} as {image_path} (size: {image.size})")
        count += 1

    print(f"Converted {count} pages to PNG images")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("Usage: convert_pdf_to_images.py [input pdf] [output directory]")
        sys.exit(1)
    pdf_path = sys.argv[1]
    output_directory = sys.argv[2]
    convert(pdf_path, output_directory)
