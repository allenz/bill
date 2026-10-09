"""Convert the review_doc table's TIFF files to browser-viewable PDFs,
saving each next to its original (the same file with a .pdf suffix) and
recording it in review_doc.pdf_path. The original TIFFs are left in place.

PDFs are the browser-ready format: the built-in PDF viewer displays
multi-page documents inline, while browsers can't display TIFF at all. A
multi-page TIFF becomes a multi-page PDF, page for page.

Conversion is incremental: a row is skipped when its pdf_path is set and
the file exists, so a rerun (after db.py download_review_docs() has added
new files) converts only the new ones.

Usage:
  python tiff_to_pdf.py             # every TIFF row that needs converting
  python tiff_to_pdf.py DOC_ID ...  # only these doc_ids
"""
import sys
from pathlib import Path

import img2pdf
import pikepdf
from PIL import Image
from sqlalchemy import or_
from sqlmodel import Session, col, create_engine, select

from config import DATABASE_URL, warn
from models import ReviewDoc


def _page_count_tiff(src: Path) -> int:
  """Number of frames in a (possibly multi-page) TIFF."""
  with Image.open(src) as im:
    n = 1
    try:
      while True:
        im.seek(im.tell() + 1)
        n += 1
    except EOFError:
      pass
    return n


def _page_count_pdf(dst: Path) -> int:
  """Number of pages in a PDF (pikepdf, installed with img2pdf)."""
  with pikepdf.open(dst) as pdf:
    return len(pdf.pages)


def _convert_pillow(src: Path, dst: Path) -> None:
  """Pillow fallback: re-encode every page and save them as one PDF.
  Bilevel ('1'), grayscale ('L') and RGB pages are kept as-is (PDF
  supports all three); any other mode (palette, CMYK, ...) is converted
  to RGB."""
  with Image.open(src) as im:
    pages = []
    while True:
      mode = im.mode if im.mode in ('1', 'L', 'RGB') else 'RGB'
      page = im if im.mode == mode else im.convert(mode)
      pages.append(page.copy())
      try:
        im.seek(im.tell() + 1)
      except EOFError:
        break
    pages[0].save(dst, 'PDF', save_all=True, append_images=pages[1:])


def convert_tiff(src: Path, dst: Path) -> int:
  """Convert the (possibly multi-page) TIFF at src to the PDF at dst and
  return its page count.

  img2pdf goes first: it embeds the pages losslessly (the scanned Group
  4 / CCITT pages stay CCITTFax streams in the PDF) and turns a
  multi-page TIFF into a multi-page PDF. A TIFF it can't embed (an
  unsupported compression or mode) falls back to _convert_pillow(), which
  re-encodes each page. The result's page count is checked against the
  source's, so a silently truncated conversion can't slip through."""
  expected = _page_count_tiff(src)
  try:
    with open(dst, 'wb') as out:
      img2pdf.convert(str(src), outputstream=out)
  except Exception as e:
    warn(f'tiff_to_pdf: img2pdf failed on {src.name} ({e!r}); '
         f'falling back to Pillow')
    _convert_pillow(src, dst)
  got = _page_count_pdf(dst)
  if got != expected:
    raise RuntimeError(f'{src.name}: {expected} TIFF page(s) but the PDF '
                       f'has {got}')
  return got


def main():
  doc_ids = sys.argv[1:]

  engine = create_engine(DATABASE_URL)
  session = Session(engine)

  if doc_ids:
    rows = [session.get(ReviewDoc, d) for d in doc_ids]
    for d, row in zip(doc_ids, rows):
      if row is None:
        print(f'{d}: no such doc')
  else:
    # Every downloaded TIFF that still has no PDF: file_name ends in
    # .tif/.tiff (doc_type does not track the format) and path is set.
    rows = session.exec(
        select(ReviewDoc)
        .where(col(ReviewDoc.path).is_not(None))
        .where(or_(col(ReviewDoc.file_name).like(r'%\.tif'),
                   col(ReviewDoc.file_name).like(r'%\.tiff')))
    ).all()

  converted = skipped = failed = 0
  for doc in rows:
    name = doc.file_name or ''
    if not name.lower().endswith(('.tif', '.tiff')):
      print(f'{doc.doc_id}: not a TIFF ({name!r}), skipping')
      continue
    src = Path(doc.path) if doc.path else None
    if src is None or not src.is_file():
      print(f'{doc.doc_id}: {name!r} not downloaded yet, skipping')
      continue
    dst = src.with_suffix('.pdf')
    if doc.pdf_path == str(dst) and dst.is_file():
      skipped += 1
      continue
    try:
      pages = convert_tiff(src, dst)
    except Exception as e:
      failed += 1
      warn(f'tiff_to_pdf: {doc.doc_id} ({name}) failed: {e!r}')
      print(f'{doc.doc_id}: FAILED ({e!r}), continuing')
      continue
    doc.pdf_path = str(dst)
    session.add(doc)
    session.commit()  # per row, so an interrupted run resumes
    converted += 1
    print(f'{doc.doc_id}: {pages} page(s) -> {dst}')

  print(f'tiff_to_pdf: {converted} converted, {skipped} already done, '
        f'{failed} failed')


if __name__ == '__main__':
  main()
