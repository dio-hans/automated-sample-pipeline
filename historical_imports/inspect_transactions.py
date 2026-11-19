
from pathlib import Path
from openpyxl import load_workbook

FILE = Path.home() / "Downloads" / "nonda_debtor_imports.xlsx"

wb = load_workbook(FILE, data_only=True)
ws = wb["ITEMS TAKEN"]

def merged_value(row, col):
    cell = ws.cell(row, col)

    for merged in ws.merged_cells.ranges:
        if cell.coordinate in merged:
            min_col, min_row, _, _ = merged.bounds
            return ws.cell(min_row, min_col).value

    return cell.value

print("\n========== ALL CASH PAID ENTRIES ==========")

for row in range(2, ws.max_row + 1):
    payment = ws.cell(row, 8).value

    if payment is not None:
        print(f"\nExcel row: {row}")
        print("Date:", merged_value(row, 1))
        print("Product:", ws.cell(row, 2).value)
        print("Size:", ws.cell(row, 3).value)
        print("Quantity:", ws.cell(row, 4).value)
        print("Total:", ws.cell(row, 7).value)
        print("Cash paid:", payment)
        print("Payment date:", merged_value(row, 9))
        print("Purpose:", merged_value(row, 13))
        print("Taken by:", merged_value(row, 14))
        print("Payment method:", merged_value(row, 15))

wb.close()
print("\nInspection complete. Workbook unchanged.")
