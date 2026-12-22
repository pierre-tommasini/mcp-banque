"""Fabricates fictitious PDF statements at run time (reportlab, tests only).

Every operation is invented. Nothing here is ever a real statement, and no PDF file is
tracked by git: the tests write these files under `tmp_path`.
"""

from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.lib.pdfencrypt import StandardEncryption
from reportlab.pdfgen import canvas

OPERATIONS: list[tuple[str, str, str]] = [
    ("2026-11-02", "Commerce Exemple 01", "-12.50"),
    ("2026-11-04", "Commerce Exemple 02", "-48.90"),
    ("2026-11-05", "Societe Fictive Salaire", "1500.00"),
    ("2026-11-09", "Commerce Exemple 03", "-7.25"),
    ("2026-11-12", "Entreprise Imaginaire Loyer", "-640.00"),
    ("2026-11-17", "Commerce Exemple 04", "-33.10"),
    ("2026-11-21", "Societe Fictive Remboursement", "85.40"),
    ("2026-11-28", "Commerce Exemple 05", "-19.99"),
]

_COLUMNS = (60, 140, 400, 520)  # x of the vertical lines: date | label | amount
_ROW_HEIGHT = 36


def _draw_table(pdf: canvas.Canvas, rows: list[tuple[str, ...]], top: float) -> None:
    """Draw a ruled table: ruled lines let pdfplumber find its rows and cells."""
    bottom = top - _ROW_HEIGHT * len(rows)
    for index in range(len(rows) + 1):
        y = top - index * _ROW_HEIGHT
        pdf.line(_COLUMNS[0], y, _COLUMNS[-1], y)
    for x in _COLUMNS:
        pdf.line(x, top, x, bottom)
    pdf.setFont("Helvetica", 10)
    for index, row in enumerate(rows):
        y = top - index * _ROW_HEIGHT
        for column, cell in enumerate(row):
            for line_number, line in enumerate(cell.split("\n")):
                pdf.drawString(_COLUMNS[column] + 6, y - 14 - 12 * line_number, line)


def _header(pdf: canvas.Canvas, title: str) -> float:
    pdf.setFont("Helvetica-Bold", 14)
    pdf.drawString(60, 800, title)
    return 760


def simple_table_statement(path: Path) -> None:
    """One page: a title and a ruled table of the eight operations."""
    pdf = canvas.Canvas(str(path), pagesize=A4)
    top = _header(pdf, "Releve fictif - Banque Exemple")
    _draw_table(pdf, [("Date", "Libelle", "Montant"), *OPERATIONS], top)
    pdf.save()


def multi_page_statement(path: Path) -> None:
    """Three pages (3, 3 and 2 operations); each label spans two lines."""
    pdf = canvas.Canvas(str(path), pagesize=A4)
    chunks = [OPERATIONS[0:3], OPERATIONS[3:6], OPERATIONS[6:8]]
    for number, chunk in enumerate(chunks, start=1):
        top = _header(pdf, f"Releve fictif - page {number}")
        rows = [("Date", "Libelle", "Montant")]
        for day, label, amount in chunk:
            rows.append((day, f"{label}\nReference fictive {day}", amount))
        _draw_table(pdf, rows, top)
        pdf.showPage()
    pdf.save()


def scanned_like_statement(path: Path) -> None:
    """One page holding a rectangle and no text at all."""
    pdf = canvas.Canvas(str(path), pagesize=A4)
    pdf.rect(60, 400, 400, 300, fill=1)
    pdf.save()


def encrypted_statement(path: Path) -> None:
    """A one-page statement protected by a user password."""
    pdf = canvas.Canvas(
        str(path), pagesize=A4, encrypt=StandardEncryption("mot-de-passe-fictif")
    )
    _header(pdf, "Releve fictif chiffre")
    pdf.save()
