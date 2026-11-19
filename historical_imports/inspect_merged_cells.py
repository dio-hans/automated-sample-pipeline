
from pathlib import Path
from openpyxl import load_workbook

FILE = Path.home() / "Downloads" / "nonda_debtor_imports.xlsx"

wb = load_workbook(FILE, data_only=True)
ws = wb["ITEMS TAKEN"]

print("\n========== MERGED CELL INSPECTION ==========")
print(f"Total merged ranges: {len(ws.merged_cells.ranges)}\n")

for merged_range in ws.merged_cells.ranges:
    min_col, min_row, max_col, max_row = merged_range.bounds

    top_left = ws.cell(min_row, min_col).value
    column = ws.cell(min_row, min_col).column_letter

    print(
        f"{merged_range} | "
        f"Value: {top_left!r} | "
        f"Rows: {min_row}-{max_row} | "
        f"Column: {column}"
    )

wb.close()  
print("\nInspection complete. Original workbook unchanged.")