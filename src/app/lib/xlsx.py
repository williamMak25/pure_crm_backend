"""Excel (.xlsx) downloads of a table: a bold header row, money and date formats, an optional totals row."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from litestar import Response
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MONEY_FORMAT = "#,##0.00"
DATE_FORMAT = "dd mmm yyyy"
DATETIME_FORMAT = "dd mmm yyyy hh:mm"
HEADER_FILL = PatternFill("solid", fgColor="F3F4F6")


@dataclass
class Column:
    title: str
    kind: str = "text"
    """`text`, `money`, `number`, `date` or `datetime` (in the company's time zone)."""
    width: int = 16
    total: bool = False
    """Sum this column in a totals row."""


def _cell(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None)  # Excel has no time zones
    return value


def workbook(sheet: str, columns: Sequence[Column], rows: Iterable[Sequence[Any]], title: str | None = None) -> bytes:
    book = Workbook()
    ws = book.active
    ws.title = sheet[:31]
    start = 1
    if title:
        ws.cell(row=1, column=1, value=title).font = Font(bold=True, size=13)
        start = 3
    for index, column in enumerate(columns, 1):
        header = ws.cell(row=start, column=index, value=column.title)
        header.font, header.fill = Font(bold=True), HEADER_FILL
        ws.column_dimensions[get_column_letter(index)].width = column.width
    count = 0
    for count, values in enumerate(rows, 1):
        for index, (column, value) in enumerate(zip(columns, values, strict=True), 1):
            cell = ws.cell(row=start + count, column=index, value=_cell(value))
            if column.kind == "money":
                cell.number_format = MONEY_FORMAT
            elif column.kind in ("date", "datetime"):
                cell.number_format = DATE_FORMAT if column.kind == "date" else DATETIME_FORMAT
    if count and any(c.total for c in columns):
        last, total_row = start + count, start + count + 1
        ws.cell(row=total_row, column=1, value="Total").font = Font(bold=True)
        for index, column in enumerate(columns, 1):
            if column.total:
                letter = get_column_letter(index)
                cell = ws.cell(row=total_row, column=index, value=f"=SUM({letter}{start + 1}:{letter}{last})")
                cell.font, cell.number_format = Font(bold=True), MONEY_FORMAT if column.kind == "money" else "0.0"
    ws.freeze_panes = ws.cell(row=start + 1, column=1)
    ws.auto_filter.ref = f"A{start}:{get_column_letter(len(columns))}{start + max(count, 1)}"
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def download(content: bytes, filename: str) -> Response[bytes]:
    return Response(
        content,
        media_type=XLSX,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )
