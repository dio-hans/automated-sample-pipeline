
from pathlib import Path
from openpyxl import load_workbook

WORKBOOK = Path.home() / "Downloads" / "nonda_debtor_imports.xlsx"

def inspect_workbook():
    if not WORKBOOK.exists():
        print(f"Workbook not found: {WORKBOOK}")
        return

    workbook = load_workbook(
        WORKBOOK,
        read_only=False,
        data_only=True
    )

    print("\n========== WORKBOOK INSPECTION ==========")
    print(f"File: {WORKBOOK.name}")
    print(f"Sheets: {workbook.sheetnames}")

    for sheet in workbook.worksheets:
        print(f"\n--- SHEET: {sheet.title} ---")
        print(f"Rows: {sheet.max_row}")
        print(f"Columns: {sheet.max_column}")
        print(f"Merged ranges: {len(sheet.merged_cells.ranges)}")

        print("\nHeadings / first row:")
        for cell in sheet[1]:
            if cell.value is not None:
                print(f"  {cell.coordinate}: {cell.value}")

        print("\nFirst 3 data rows:")
        for row in sheet.iter_rows(min_row=2, max_row=min(4, sheet.max_row),
                                   values_only=True):
            print(row)

    workbook.close()
    print("\nInspection complete. No workbook changes made.")


if __name__ == "__main__":
    inspect_workbook()
