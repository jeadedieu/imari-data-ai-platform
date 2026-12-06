"""
Render the fictional corpus (corpus/source/*.md) into PDFs (corpus/pdf/), so ingestion works on
real PDF files: page numbers, line breaks and text extraction, as with documents from a website.

  python -m corpus.build_pdfs

Output is deterministic (reportlab "invariant" mode): rebuilding unchanged sources gives
byte-identical PDFs, so ingestion (which skips unchanged files by SHA-256) doesn't redo work.
"""
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

HERE = Path(__file__).parent
STYLES = getSampleStyleSheet()
BODY = ParagraphStyle("body", parent=STYLES["BodyText"], fontSize=10.5, leading=14, spaceAfter=6)
ITEM = ParagraphStyle("item", parent=BODY, leftIndent=14)
BANNER = ParagraphStyle("banner", parent=BODY, textColor="#b45309", fontName="Helvetica-Bold")


def render(md: Path, pdf: Path) -> None:
    doc_id = md.stem.split("_")[0]
    story = []
    for line in md.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("# "):
            story += [Paragraph(escape(line[2:]), STYLES["Title"]), Spacer(1, 4)]
        elif line.startswith("## "):
            story += [Spacer(1, 6), Paragraph(escape(line[3:]), STYLES["Heading2"])]
        elif line.startswith("FICTIONAL"):
            story.append(Paragraph(escape(line), BANNER))
        elif line[:2].rstrip(".").isdigit() and ". " in line[:4]:
            story.append(Paragraph(escape(line), ITEM))
        else:
            story.append(Paragraph(escape(line), BODY))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.drawString(2 * cm, 1.2 * cm, f"{doc_id} - fictional document for the Imari portfolio project")
        canvas.drawRightString(A4[0] - 2 * cm, 1.2 * cm, f"Page {document.page}")
        canvas.restoreState()

    SimpleDocTemplate(str(pdf), pagesize=A4, title=md.stem, author="Imari (fictional)", invariant=1,
                      leftMargin=2.2 * cm, rightMargin=2.2 * cm, topMargin=2 * cm, bottomMargin=2 * cm
                      ).build(story, onFirstPage=footer, onLaterPages=footer)


if __name__ == "__main__":
    (HERE / "pdf").mkdir(exist_ok=True)
    for md in sorted((HERE / "source").glob("*.md")):
        render(md, HERE / "pdf" / f"{md.stem}.pdf")
        print(f"built pdf/{md.stem}.pdf")
