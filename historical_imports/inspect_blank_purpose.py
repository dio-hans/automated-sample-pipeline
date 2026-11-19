from pathlib import Path
from collections import Counter, defaultdict
from openpyxl import load_workbook

FILE = Path(__file__).parent / "historical_import_review.xlsx"

wb = load_workbook(FILE, data_only=True)
ws = wb["Extracted Transactions"]

headers = [cell.value for cell in ws[1]]

records = [
    dict(zip(headers, row))
    for row in ws.iter_rows(min_row=2, values_only=True)
]

blank_records = [
    r for r in records
    if not str(r.get("Purpose") or "").strip()
]

print(f"\nBLANK PURPOSE ROWS: {len(blank_records)}")

groups = defaultdict(list)

for r in blank_records:
    product = str(r.get("Excel Product") or "[BLANK]").strip()
    remarks = str(r.get("Remarks") or "[BLANK]").strip()
    groups[(product, remarks)].append(r["Excel Row"])

print("\n=== PRODUCT + REMARKS GROUPS ===")

for (product, remarks), rows in sorted(
    groups.items(),
    key=lambda item: (-len(item[1]), item[0][0])
):
    print(
        f"{len(rows):3} | {product} | {remarks} "
        f"| Excel rows: {rows[:15]}"
    )

print("\n=== BLANK PURPOSE ROWS WITH UNUSUAL PRODUCTS ===")

for r in blank_records:
    product = str(r.get("Excel Product") or "").strip().lower()

    if any(term in product for term in [
        "sample", "coffee", "shake", "mocha",
        "oreo", "cappuccino", "total", "gift"
    ]):
        print(
            f"Row {r['Excel Row']} | "
            f"Product: {r.get('Excel Product')} | "
            f"Size: {r.get('Pack Size')} | "
            f"Qty: {r.get('Quantity')} | "
            f"Total: {r.get('Total Amount')} | "
            f"Remarks: {r.get('Remarks')} | "
            f"Taken by: {r.get('Taken By')}"
        )

wb.close()