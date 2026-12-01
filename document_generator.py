from pathlib import Path
from typing import Any, Dict, List

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def _sanitize_sheet_title(title: str) -> str:
    sanitized = title.replace("/", "_").replace("\\", "_").replace("[", "_").replace("]", "_").replace("*", "_").replace("?", "_").replace(":", "_")
    if len(sanitized) > 31:
        sanitized = sanitized[:28] + "..."
    return sanitized


def _set_header_style(cell):
    cell.font = Font(bold=True)
    cell.alignment = Alignment(horizontal="center", vertical="center")


def _auto_size_columns(ws):
    for col in ws.columns:
        max_length = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            try:
                value = str(cell.value or "")
            except Exception:
                value = ""
            max_length = max(max_length, len(value))
        ws.column_dimensions[col_letter].width = min(max(max_length + 2, 12), 50)


def create_table_sheet(wb: Workbook, table_name: str, columns: List[Dict[str, Any]]) -> None:
    sheet_title = _sanitize_sheet_title(table_name)
    if sheet_title in wb.sheetnames:
        sheet_title = f"{sheet_title}_1"
    ws = wb.create_sheet(title=sheet_title)
    header = [
        "Column Name",
        "Data Type",
        "Nullable",
        "PK",
        "FK",
        "Referenced Table",
        "Referenced Column",
        "Default",
        "Description",
    ]
    ws.append([f"Table Documentation - {table_name}"] + [""] * (len(header) - 1))
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(header))
    ws.append(header)

    title_fill = PatternFill(fill_type="solid", fgColor="1F4E78")
    header_fill = PatternFill(fill_type="solid", fgColor="FFD966")
    row_fills = [
        PatternFill(fill_type="solid", fgColor="DDEBF7"),
        PatternFill(fill_type="solid", fgColor="FFFFFF"),
    ]
    grid_side = Side(style="thin", color="9ECAE1")
    header_bottom = Side(style="medium", color="C9A227")

    title_cell = ws["A1"]
    title_cell.fill = title_fill
    title_cell.font = Font(bold=True, color="FFFFFF", size=14)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    for cell in ws[2]:
        cell.fill = header_fill
        cell.font = Font(bold=True, color="7F6000")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(
            left=grid_side,
            right=grid_side,
            top=grid_side,
            bottom=header_bottom,
        )

    for c in sorted(columns, key=lambda item: item.get("ordinal_position", 0)):
        fk = c.get("foreign_key") or {}
        ws.append(
            [
                c.get("column_name"),
                c.get("data_type"),
                "YES" if c.get("is_nullable") else "NO",
                "YES" if c.get("is_primary") else "",
                (fk.get("constraint_name") or "YES") if fk else "",
                fk.get("referenced_table", "") if fk else "",
                fk.get("referenced_column", "") if fk else "",
                c.get("column_default") if c.get("column_default") is not None else "",
                "",
            ]
        )

    for row in ws.iter_rows(min_row=3, max_col=len(header)):
        fill = row_fills[(row[0].row - 3) % len(row_fills)]
        for cell in row:
            cell.fill = fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = Border(
                left=grid_side,
                right=grid_side,
                top=grid_side,
                bottom=grid_side,
            )

    widths = [26, 24, 12, 10, 26, 28, 28, 28, 50]
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.row_dimensions[1].height = 25
    ws.row_dimensions[2].height = 22
    ws.freeze_panes = "A3"
    if ws.max_row >= 3:
        last_column = get_column_letter(len(header))
        ws.auto_filter.ref = f"A2:{last_column}{ws.max_row}"


def create_table_index_sheet(wb: Workbook, schema_map: Dict[str, List[Dict[str, Any]]]) -> None:
    ws = wb.create_sheet(title="Table_Index")
    header = ["Table Name", "Columns", "Primary Key", "Foreign Keys", "Status"]
    ws.append(header)
    for cell in ws[1]:
        _set_header_style(cell)
    for table_name, columns in schema_map.items():
        pk_columns = [c["column_name"] for c in columns if c.get("is_primary")]
        fk_columns = [c["column_name"] for c in columns if c.get("foreign_key")]
        ws.append([
            table_name,
            len(columns),
            ", ".join(pk_columns) if pk_columns else "-",
            ", ".join(fk_columns) if fk_columns else "-",
            "Processed",
        ])
    ws.freeze_panes = "A2"
    _auto_size_columns(ws)


def create_table_relationships_sheet(wb: Workbook, schema_map: Dict[str, List[Dict[str, Any]]]) -> None:
    ws = wb.create_sheet(title="Table_Relationships")
    header = ["Source Table", "Source Column", "Target Table", "Target Column", "Constraint Name"]
    ws.append(header)
    for cell in ws[1]:
        _set_header_style(cell)
    for table_name, columns in schema_map.items():
        for column in columns:
            fk = column.get("foreign_key")
            if fk:
                ws.append([
                    table_name,
                    column.get("column_name"),
                    fk.get("referenced_table", ""),
                    fk.get("referenced_column", ""),
                    fk.get("constraint_name", ""),
                ])
    ws.freeze_panes = "A2"
    _auto_size_columns(ws)


def create_readme_sheet(wb: Workbook, connection_name: str, tables: List[str]) -> None:
    ws = wb.create_sheet(title="README")
    lines = [
        f"Database Schema Documentation",
        f"Connection: {connection_name}",
        "",
        "This workbook contains generated schema documentation for the selected tables.",
        "",
        "Included tables:",
    ]
    for line in lines:
        ws.append([line])
    for table_name in tables:
        ws.append([f"- {table_name}"])
    ws.freeze_panes = "A1"
    _auto_size_columns(ws)


def generate_excel_documentation(
    schema_map: Dict[str, List[Dict[str, Any]]],
    output_path: Path,
    connection_name: str,
) -> None:
    wb = Workbook()
    default_sheet = wb.active
    wb.remove(default_sheet)
    for table_name, columns in schema_map.items():
        create_table_sheet(wb, table_name, columns)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)
