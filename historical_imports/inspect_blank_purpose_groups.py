
from pathlib import Path
from collections import defaultdict
from openpyxl import load_workbook

FILE = Path(__file__).parent / "historical_import_review.xlsx"

wb = load_workbook(FILE, data_only=True)
ws = wb["Extracted Transactions"]

headers = [cell.value for cell in ws[1]]
records = [
    dict(zip(headers, row))
    for row in ws.iter_rows(min_row=2, values_only=True)
]

groups = defaultdict(list)

def clean(value):
    if value is None or str(value).strip() == "":
        return "[BLANK]"
    return str(value).strip()

for record in records:
    if clean(record.get("Purpose")) == "[BLANK]":
        key = (
            clean(record.get("Excel Product")),
            clean(record.get("Pack Size")),
            clean(record.get("Remarks")),
        )
        groups[key].append(record)

print("\n=== BLANK PURPOSE: PRODUCT + SIZE + REMARKS ===")
print(f"Total rows: {sum(len(rows) for rows in groups.values())}")
print(f"Distinct groups: {len(groups)}")

for (product, size, remarks), rows in sorted(
    groups.items(),
    key=lambda item: (-len(item[1]), item[0])
):
    excel_rows = [r["Excel Row"] for r in rows]
    print(
        f"\n{len(rows):3} | {product} | {size} | {remarks}"
        f"\n    Excel rows: {excel_rows}"
    )

wb.close()
