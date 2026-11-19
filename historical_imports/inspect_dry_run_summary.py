
from pathlib import Path
from openpyxl import load_workbook
from collections import Counter, defaultdict

FILE = Path(__file__).parent / "historical_import_review.xlsx"

wb = load_workbook(FILE, data_only=True)
ws = wb["Extracted Transactions"]

headers = [cell.value for cell in ws[1]]
records = [
    dict(zip(headers, row))
    for row in ws.iter_rows(min_row=2, values_only=True)
]

def show_counts(label, field):
    counts = Counter(str(r[field]).strip() if r[field] is not None else "[BLANK]"
                     for r in records)
    print(f"\n=== {label} ===")
    for value, count in counts.most_common():
        print(f"{count:4} | {value}")

show_counts("PURPOSE", "Purpose")
show_counts("TAKEN BY", "Taken By")
show_counts("PRODUCTS", "Excel Product")
show_counts("PACK SIZES", "Pack Size")
show_counts("REMARKS", "Remarks")
show_counts("PAYMENT METHODS", "Payment Method")

print("\n=== MISSING IMPORTANT VALUES ===")
for field in [
    "Transaction Date",
    "Excel Product",
    "Pack Size",
    "Quantity",
    "Unit Price",
    "Total Amount",
]:
    missing = [
        r["Excel Row"] for r in records
        if r[field] is None or str(r[field]).strip() == ""
    ]
    print(f"{field}: {len(missing)} missing | Rows: {missing[:30]}")

wb.close()
