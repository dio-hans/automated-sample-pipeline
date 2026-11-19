
from pathlib import Path
from openpyxl import load_workbook, Workbook
from openpyxl.styles import Font, PatternFill, Alignment

SOURCE = Path.home() / "Downloads" / "nonda_debtor_imports.xlsx"
OUTPUT = Path(__file__).parent / "historical_import_review.xlsx"

SHEET_NAME = "ITEMS TAKEN"

# These columns contain information merged across transaction rows.
# We carry their merged value down to the relevant rows.
INHERITED_COLUMNS = {
    1,   # A - transaction date
    9,   # I - payment date
    12,  # L - remarks
    13,  # M - purpose
    14,  # N - taken by / customer mapping
    15,  # O - payment method
}

def get_merged_value(ws, row, col, merged_lookup):
    """Read merged values without repeating merged cash payments."""
    cell = ws.cell(row=row, column=col)

    if cell.value is not None:
        return cell.value

    if col not in INHERITED_COLUMNS:
        return None

    merged_range = merged_lookup.get((row, col))
    if merged_range:
        return ws.cell(
            merged_range.min_row,
            merged_range.min_col
        ).value

    return None


def build_report():
    if not SOURCE.exists():
        raise FileNotFoundError(f"Workbook not found: {SOURCE}")

    source_wb = load_workbook(
        SOURCE,
        data_only=True,
        read_only=False,
    )

    if SHEET_NAME not in source_wb.sheetnames:
        raise ValueError(f"Sheet not found: {SHEET_NAME}")

    ws = source_wb[SHEET_NAME]

    merged_lookup = {}

    for merged_range in ws.merged_cells.ranges:
        min_col, min_row, max_col, max_row = merged_range.bounds

        for row in range(min_row, max_row + 1):
            for col in range(min_col, max_col + 1):
                merged_lookup[(row, col)] = merged_range

    output_wb = Workbook()

    transactions = output_wb.active
    transactions.title = "Extracted Transactions"

    headers = [
        "Excel Row",
        "Transaction Date",
        "Excel Product",
        "Pack Size",
        "Quantity",
        "Returns",
        "Unit Price",
        "Total Amount",
        "Cash Paid - Original Cell Only",
        "Payment Date",
        "Weekly Total - Excluded",
        "Outstanding Balance",
        "Remarks",
        "Purpose",
        "Taken By",
        "Payment Method",
    ]

    transactions.append(headers)

    # Record transaction rows without changing the source workbook.
    transaction_count = 0

    for row in range(2, ws.max_row + 1):
        product = ws.cell(row, 2).value
        pack_size = ws.cell(row, 3).value
        quantity = ws.cell(row, 4).value

        if all(value is None for value in (product, pack_size, quantity)):
            continue

        values = [
            row,
            get_merged_value(ws, row, 1, merged_lookup),
            product,
            pack_size,
            quantity,
            ws.cell(row, 5).value,
            ws.cell(row, 6).value,
            ws.cell(row, 7).value,
            ws.cell(row, 8).value,
            get_merged_value(ws, row, 9, merged_lookup),
            ws.cell(row, 10).value,
            ws.cell(row, 11).value,
            get_merged_value(ws, row, 12, merged_lookup),
            get_merged_value(ws, row, 13, merged_lookup),
            get_merged_value(ws, row, 14, merged_lookup),
            get_merged_value(ws, row, 15, merged_lookup),
        ]

        transactions.append(values)
        transaction_count += 1

    # Keep merged cash payments separate.
    # A merged payment is one payment for a group, not one payment per row.
    payments = output_wb.create_sheet("Merged Cash Payments")

    payments.append([
        "Excel Range",
        "First Row",
        "Last Row",
        "Original Payment Value",
        "Rows Covered",
    ])

    merged_payment_count = 0

    for merged_range in ws.merged_cells.ranges:
        min_col, min_row, max_col, max_row = merged_range.bounds

        if min_col == 8 and max_col == 8:
            payment_value = ws.cell(min_row, 8).value

            if payment_value is not None:
                payments.append([
                    str(merged_range),
                    min_row,
                    max_row,
                    payment_value,
                    max_row - min_row + 1,
                ])
                merged_payment_count += 1

    # Basic formatting.
    for sheet in output_wb.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill(
                "solid",
                fgColor="59452F",
            )
            cell.alignment = Alignment(wrap_text=True)

        for column_cells in sheet.columns:
            letter = column_cells[0].column_letter
            sheet.column_dimensions[letter].width = min(
                max(
                    len(str(cell.value or ""))
                    for cell in column_cells
                ) + 3,
                35,
            )

    output_wb.save(OUTPUT)
    source_wb.close()

    print("\n========== DRY-RUN EXTRACTION ==========")
    print(f"Transaction rows extracted: {transaction_count}")
    print(f"Merged cash payment groups: {merged_payment_count}")
    print(f"Output: {OUTPUT}")
    print("Database records created: 0")
    print("Original workbook modified: No")


if __name__ == "__main__":
    build_report()
