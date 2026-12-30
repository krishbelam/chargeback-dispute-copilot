"""Write sample PDFs for the demo. Usage: python scripts/make_samples.py"""

from pathlib import Path

from fpdf import FPDF


def write_pdf(path: Path, title: str, lines: list[str]) -> None:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(0, 12, title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=12)
    for line in lines:
        pdf.cell(0, 9, line, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(path))


if __name__ == "__main__":
    folder = Path(__file__).resolve().parents[1] / "samples"
    # DSP-1004 is the demo dispute whose proof of delivery is still missing.
    delivered = ["Date: 2026-01-15", "City: Leeds", "Signed by: A. Example"]
    write_pdf(
        folder / "proof-of-delivery-ORD-1004.pdf",
        "Proof of delivery",
        ["Order: ORD-1004", *delivered],
    )
    write_pdf(
        folder / "proof-of-delivery-wrong-order.pdf",
        "Proof of delivery",
        ["Order: ORD-9999", *delivered],
    )
