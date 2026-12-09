
import os
import re
from datetime import datetime, date, time
from decimal import Decimal, InvalidOperation

import django
from openpyxl import load_workbook
from django.db import transaction
from django.utils import timezone
import sys
from pathlib import Path

import openpyxl

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault(
    "DJANGO_SETTINGS_MODULE",
    "sample_pipeline.settings"
)

django.setup()

from web.models import PackagedProduct, AccountHolder, PackRelease, PaymentReceipt


SOURCE = "historical_imports/historical_import_review.xlsx"
START_DATE = date(2026, 9, 1)
END_DATE = date(2026, 11, 17)

# Only mappings already confirmed against your local database.
ACCOUNT_NAMES = {

    # Mr Miiro
    "mark/mr.miiro": "Mr Tony Miiro",

    # Derrick
    "derick a": "Derrick Kasasa",

    # Reception entries
    "reception": "Jackie",
    "reception/joseph": "Jackie",
    "reception/dio": "Jackie",
    "reception/ pesh": "Jackie",
    "reception/pesh": "Jackie",
    "reception (pesh)": "Jackie",
    "reception(pesh)": "Jackie",
    "reception(pesh) derick": "Jackie",
    "reception/joshua": "Jackie",
    "reception/joan": "Jackie",
    "earnest": "Odongo",
    "mr. sharif": "Mr Nsamba Sharif",
    "ronald": "Ronald",
    "derrick jr": "Derrick Jr",
    "derick jr": "Derrick Jr",
    "mr ashiraf":"Mr Nsamba Sharif",
    "shantel": "Chantal",


    # Other confirmed accounts
    "jeedy": "Jayden",
    "philemon": "Philemon",
    "philemony": "philemon",
    "jackie": "Jackie",
    "derrick jr": "Derrick Jr",
    "sandra": "Sandra",
    "sandra(harriet)": "Hariet(events)",
    "mr tonny mi iiro": "Mr Tony Miiro",
    "mr tonny miiro": "Mr Tony Miiro",
    "mr miiro": "Mr Tony Miiro",
    "mr. miiro": "Mr Tony Miiro",
    "mr.miiro": "Mr Tony Miiro",
    "mr. tonny/nicolas": "Mr Tony Miiro",
    "mr.miiro": "Mr Tony Miiro",
    "mr miiro tony": "Mr Tony Miiro",
    "mark/mr.miiro": "Mr Tony Miiro",
    "mr. juuko": "Mr Brian Juuko",
    "pesh": "Patience",
    "mr. tonny": "Mr Tony Miiro",
    "chantal": "Chantal",
    "shantel": "Chantal",
    "madam faith": "faith",
    "mr. ashiraf": "Mr Nsamba Sharif",
    "ugaford": "UGAFORD",
    "chantal(ms sarah/herman": "Ms Sarah/Herman",
    "joseph(ms sarah)": "Joseph",
    "ambassador brix":"Ambassador Brix",
    "joseph(philemon)": "Joseph",
    "sandra(psfu)":"PSFU",
    "chantal(donela h.school)":"Donela H.School",
    "charity(merchant)":"Charity",
    "charity": "Charity",
    "namono jackie":"Jackie",
    "tricia":"tricia",
    "patience":"patience",
    "mr. brian sales": "Mr Brian Juuko",
    "alisha": "Alissa",
    "ms faith": "Faith",
    "diomede": "Muzamiru",
    "sharon": "Sharon",
    "jaki": "Jackie",
    "derick kasasa": "Derrick kasasa",
    "derick k": "Derrick kasasa",
    "mr tonny": "Mr Tony Miiro",
    "derrick to mr. sharif":"Mr Nsamba Sharif",
    "mr. sharif/derrick x2": "Mr Nsamba Sharif",
    "mr.miiro/ sharon": "Mr Tony Miiro",
    "recieption": "Jackie",
    "philmony": "Philemon",
    "joseph": "Joseph",
    "dan": "Dan",
    "derrick": "Derrick Kasasa",
    "odongo": "Odongo",
    "receiption": "Jackie",
    "philemond": "Philemon",
    "chantel": "Shantel",
    "joshua": "Joshua",
    "delivery by derrick": "Jackie",
    "derrick 1": "Derrick Kasasa",
    "joseph & derrick": "Derrick Kasasa",
    "dan customer": "Dan",
    "mr tonny to ivan kirunda delivered by joseph": "Ivan Kirunda",
    
}

# Excel product name + pack size -> existing database product ID.
# Add only mappings that have been confirmed.

PRODUCT_MAP = {
    # Excel product name: database product name

    "tendo": "Tendo",
    "tendoground": "Tendo",
    "tendobeans": "Tendo",
    "tendob": "Tendo",
    "tendog": "Tendo",

    # TENDO — beans
("tendobeans", "1kg"): 44,

# TENDO — ground
("tendog", "500g"): 43,
("tendoground", "500g"): 43,
("tendoground", "1kg"): 45,

# NTANDA 31 — beans
("ntandabeans", "1kg"): 35,
("ntanda 31 beans", "500g"): 33,
("ntanda31beans", "500g"): 33,
("natural(beans)", "50g"): 29,

# NTANDA 31 — ground
("ntanda 31 ground", "500g"): 34,
("ntanda31ground", "500g"): 34,
("ntandaground", "1kg"): 36,
("ntanda ground", "1kg"): 36,

# NYANJA — beans
("nyanja blend beans", "250g"): 4,
("nyanjablendbeans", "250g"): 4,

# NTANGAWUZI — ground
("ntangawuzi blend", "50g"): 75,
("ntangawizi", "50g"): 75,
("ntangawuzi blend", "250g"): 76,
("ntangawizi blend", "250g"): 76,

    "ntanda": "Ntanda31",
    "ntanda31": "Ntanda31",
    "ntandabeans": "Ntanda31",
    "ntandaground": "Ntanda31",
    "ntanda 31 ground": "Ntanda31",

    "mulondo": "Mulondo Blend",
    "mulondo blend": "Mulondo Blend",
    "mulondoground": "Mulondo Blend",

    "kitiko": "Kitiko Blend",
    "kitiko blend": "Kitiko Blend",
    "ganodama": "Kitiko Blend",

    "nyanja": "Nyanja Blend",
    "nyanja blend": "Nyanja Blend",
    "nyanjaground": "Nyanja Blend",
    "nyanjablend": "Nyanja Blend",

    "ntangawuzi": "Ntangawuzi blend",
    "ntangawuzi blend": "Ntangawuzi blend",
    "tangawuzi": "Ntangawuzi blend",

    "ginseng blend": "Mulondo Blend",
}

PRODUCT_MAP.update({
    "natural": "Ntanda31",
    "natural beans": "Ntanda31",
    "naturalbeans": "Ntanda31",
    "natural(beans)": "Ntanda31",
    "roasted beans": "Ntanda31",
    "roastedbeans": "Ntanda31",

    "washed beans": "Tendo",
    "washedbeans": "Tendo",

    "mulondonblend": "Mulondo Blend",
    "ktikoblend": "Kitiko Blend",
    "njanjablend": "Nyanja Blend",

    "ntanda 31 beans": "Ntanda31",
    "ntanda31beans": "Ntanda31",

    "ntangawizi": "Ntangawuzi blend",
    "ntangawizi blend": "Ntangawuzi blend",
    "ntagawuzi": "Ntangawuzi blend",
    "ntagawuzi blend": "Ntangawuzi blend",
})

PRODUCT_MAP.update({
    # NYANJA — beans
    "nyanja beans": "Nyanja Blend",
    "nyanjabeans": "Nyanja Blend",
    "njanja beans": "Nyanja Blend",
    "njanjabeans": "Nyanja Blend",
    "nyanja blend beans": "Nyanja Blend",
    "nyanjablendbeans": "Nyanja Blend",

    # NTANGAWUZI — spelling variations
    "ntangawuzxi blend": "Ntangawuzi blend",
    "ntangawizwi": "Ntangawuzi blend",
    "ntangawizwi blend": "Ntangawuzi blend",
    "ntangawuzxi": "Ntangawuzi blend",

    # MULONDO — spelling variations
    "mulond blend": "Mulondo Blend",
    "muolond blend": "Mulondo Blend",
    "muolond": "Mulondo Blend",
    "mulondon blend": "Mulondo Blend",
})


PRODUCT_IDS = {
    # TENDO — beans
    ("tendobeans", "500g"): 42,
    ("tendob", "1kg"): 44,
    ("tendo beans", "1kg"): 44,
    ("tendo beans", "50g"): 38,

    # TENDO — ground
    ("tendo", "250g"): 41,
    ("tendo ground", "250g"): 41,
    ("tendo ground", "500g"): 43,
    ("tendog", "1kg"): 45,
    ("tendo g", "50g"): 39,

    # NTANDA 31 — beans
    ("ntanda beans", "1kg"): 35,
    ("ntandabeans", "1kg"): 35,
    ("ntandabeans", "500g"): 33,
    ("ntanda beans", "500g"): 33,
    ("ntanda b", "50g"): 29,
    ("ntandabeans", "50g"): 29,
    ("natural b", "250g"): 31,
    ("natural beans", "250g"): 31,
    ("naturalbeans", "250g"): 31,
    ("natural(beans)", "250g"): 31,

    # NTANDA 31 — ground
    ("ntanda ground", "250g"): 32,
    ("ntandaground", "250g"): 32,
    ("ntanda 31 ground", "250g"): 32,
    ("ntanda ground", "500g"): 34,
    ("ntandaground", "500g"): 34,
    ("ntanda g", "50g"): 30,

    # TENDO — washed beans
    ("washedbeans", "250g"): 40,
    ("washed beans", "250g"): 40,

    # MULONDO — ground
    ("mulond blend", "250g"): 23,
    ("mulondo", "250g"): 23,
    ("mulondo blend", "250g"): 23,
    ("mulondoground", "250g"): 23,

    # KITIKO — ground
    ("kitiko blend", "250g"): 14,
    ("kitiko blend", "50g"): 12,

    # NTANGAWUZI — ground
    ("ntangawizi blend", "50g"): 75,
    ("ntangawizi blend", "250g"): 76,
    ("ntangawuzi", "250g"): 76,
    ("ntangawizwi", "250g"): 76,

    # TENDO — ground
("tendog", "500g"): 43,
("tendoground", "500g"): 43,
("tendoground", "1kg"): 45,

# NTANDA 31 — ground
("ntanda 31 ground", "500g"): 34,
("ntanda31ground", "500g"): 34,
("ntandaground", "1kg"): 36,
("ntanda ground", "1kg"): 36,

# NYANJA — beans
("nyanja blend beans", "250g"): 4,
("nyanjablendbeans", "250g"): 4,

# NTANGAWUZI — ground
("ntangawuzi blend", "50g"): 75,
("ntangawizi", "50g"): 75,
("ntangawuzi blend", "250g"): 76,

# Nyanja — confirmed existing catalogue IDs
("nyanja blend", "250g"): 5,       # Ground
("nyanja beans", "500g"): 6,       # Beans
("nyanja ground", "500g"): 7,      # Ground

# Tendo — ground
("tendoground", "250g"): 41,
("tendo", "500g"): 43,

}

# Additional confirmed historical product mappings.
# Plain Tendo/Ntanda entries follow the previously agreed GROUND convention.

PRODUCT_IDS.update({

     # GANODAMA — Kitiko Blend, ground
    ("ganodama", "250g"): 14,

    # GINSENG BLEND — Mulondo Blend, ground
    ("ginseng blend", "50g"): 21,

    # NATURAL BEANS — Ntanda 31, beans
    ("natural(beans)", "50g"): 29,

    # ROASTED BEANS — Ntanda 31, beans
    ("roasted beans", "250g"): 31,
        # TENDO — beans
    ("tendo beans", "250g"): 40,

    # MULONDO — ground
    ("mulondo ground", "250g"): 23,

    # NTANGAWUZI — ground
    ("ntagawuzi", "250g"): 76,
    ("ntagawuzi blend", "250g"): 76,

    # TENDO — beans
    ("tendobeans", "1kg"): 44,
    ("tendo beans", "500g"): 42,

    # TENDO — ground
    ("tendo", "50g"): 39,
    ("tendo", "500g"): 43,
    ("tendog", "500g"): 43,
    ("tendoground", "500g"): 43,
    ("tendoground", "1kg"): 45,

    # NTANDA 31 — beans
    ("ntanda beans", "250g"): 31,
    ("ntandabeans", "250g"): 31,
    ("ntanda 31 beans", "500g"): 33,
    ("ntanda31beans", "500g"): 33,

    # NTANDA 31 — ground
    ("ntanda", "50g"): 30,
    ("ntanda", "250g"): 32,
    ("ntanda 31", "50g"): 30,
    ("ntanda 31", "250g"): 32,
    ("ntanda 31 ground", "500g"): 34,
    ("ntanda31ground", "500g"): 34,
    ("ntandaground", "1kg"): 36,
    ("ntanda ground", "1kg"): 36,

    # MULONDO — ground
    ("mulondo blend", "50g"): 21,
    ("mulondo", "50g"): 21,
    ("muolond blend", "50g"): 21,
    ("mulond blend", "50g"): 21,

    # NYANJA — beans
    ("nyanja blend beans", "250g"): 4,
    ("nyanjablendbeans", "250g"): 4,
    ("njanja beans", "500g"): 6,

    # NTANGAWUZI — ground
    ("ntangawuzi blend", "50g"): 75,
    ("ntangawuzi blend", "250g"): 76,
    ("ntangawizi", "50g"): 75,
    ("ntangawizi blend", "250g"): 76,
        # TENDO — beans
    ("tendobeans", "50g"): 38,
    ("tendo b", "50g"): 38,
    ("tendo(beans)", "1kg"): 44,

    # TENDO — ground
    ("tendoground", "50g"): 39,
    ("tendo ground", "50g"): 39,
    ("tendo(ground)", "250g"): 41,
    ("tendo(ground)", "500g"): 43,

    # NTANDA 31 — beans
    ("ntanda beans", "50g"): 29,
    ("ntanda 31 beans", "50g"): 29,
    ("ntanda 31 beans", "250g"): 31,
    ("ntanda 31 beans", "1kg"): 35,

    # NTANDA 31 — ground
    ("ntandaground", "50g"): 30,
    ("ntanda(ground)", "250g"): 32,
    ("ntanda(ground)", "500g"): 34,
    ("ntanda 31 ground", "50g"): 30,

    # NYANJA — ground
    ("nyanjaground", "250g"): 5,
    ("nyanja ground", "250g"): 5,

    # MULONDO — ground
    ("mulondoground", "50g"): 21,
    ("mulondo ground", "50g"): 21,
    ("ginseng blend", "250g"): 23,

    # WASHED — beans
    ("washed(beans)", "250g"): 40,
    ("washed beand", "250g"): 40,
    # KITIKO — default ground
    ("kitiko", "250g"): 14,
    ("kitiko blend", "250g"): 14,

    # NYANJA — default ground
    ("nyanja", "250g"): 5,
    ("nyanja blend", "250g"): 5,
    ("nyanja", "50g"): 3,
    ("nyanja blend", "50g"): 3,
    ("nyanja", "500g"): 7,
    ("nyanja blend", "500g"): 7,
    ("nyanja", "1kg"): 9,
    ("nyanja blend", "1kg"): 9,

    # NTANDA — default ground
    ("ntanda", "500g"): 34,
    ("ntanda 31", "500g"): 34,

    # WASHED — default ground; Washed beans remains separate
    ("washed", "250g"): 41,
    ("washed beans", "250g"): 40,

    # NTANGAWUZI — ground
    ("ntangawuzxi blend", "250g"): 76,
    ("tangawuzi", "250g"): 76,
    ("tangawuzi blend", "250g"): 76,

    # NATURAL BEANS — Ntanda 31 beans
    ("natural beans", "50g"): 29,

})


EXCLUDED_PURPOSES = (
    "sample", "sampling", "marketing", "gift",
    "supermarket", "consignment", "internal use",
)

EXCLUDED_CUSTOMERS = {
    "joseph(wakiso super.m)",
    "chantal/made in uganda",
    "joseph (brian to duty free airtel)",
    "uga fode",
    "derrick/ jam shoppers/brian",
    "embassy supermarket",
    "coffee at last(mr. miiro)",
    "psfu",
    "derrick/ jam shoppers",
    "derick/saver's delight/Brian",
    "chantal/owen retail shop",
    "sandra(coffee@office",
    "sandra(capping)",
    "Joseph(ugaford)",
    "joseph/mini market, namuwongo",
    "jumia",
    "reception/troy super",
    "joseph/super market",
    "sandra(brewing)",
    "Joseph(ugafod)",
    "sandra(egesa)",
    "sales(coffee atlast)",
    "coffee at last",
    "dan",
        
}


EXCLUDED_PRODUCTS = (
    "coffee", "cappuccino", "milk shake", "iced coffee",
    "mocha", "oreo", "cup", "total","capccino", "green beans", "shashas beans", "shashas ground",
    "quarter cut(ground)"
)

# Exclude these historical product entries completely.

def clean(value):
    return str(value or "").strip()


def normalize(value):
    return re.sub(r"\s+", " ", clean(value).lower())


def parse_number(value):
    if value is None or clean(value) == "":
        return None
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def parse_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    if not value:
        return None

    value = clean(value)
    value = re.sub(r"(?<=\d)(st|nd|rd|th)", "", value, flags=re.I)

    for fmt in (
        "%d/%m/%y", "%d/%m/%Y",
        "%d-%m-%y", "%d-%m-%Y",
        "%Y-%m-%d",
    ):
        try:
            parsed = datetime.strptime(value, fmt).date()

            # Historical workbook year corrections.
            if parsed.year in (2027, 2028):
                parsed = parsed.replace(year=2026)

            return parsed

        except ValueError:
            pass

    return None



def product_id_for(name, size):
    import re

    def clean(value):
        return re.sub(r"[^a-z0-9]", "", normalize(str(value or "")))

    key_name = clean(name)
    key_size = clean(size)

    # All sachets in the historical Excel are 10g.
    # Explicit "ground" means ground; otherwise default to beans.
    if "sachet" in key_name or "saches" in key_name:
        form = "ground" if "ground" in key_name else "beans"

        sachet_products = PackagedProduct.objects.select_related(
            "blend", "pack_size"
        ).filter(
            is_active=True,
            form=form,
            pack_size__is_sachet=True,
            pack_size__grams=10,
        )

        for product in sachet_products:
            if clean(product.blend.name) == clean("Ntanda 31"):
                return product.pk

        return None

    if key_size == "1000g":
        key_size = "1kg"

    blend_name = None
    for alias, canonical in PRODUCT_MAP.items():
        if isinstance(alias, str) and clean(alias) == key_name:
            blend_name = canonical
            break

    if not blend_name:
        return None

    beans_aliases = {
        "tendobeans", "tendob", "ntandabeans", "ntanda31beans",
        "natural", "naturalbeans", "roastedbeans",
        "washedbeans", "nyanjablendbeans", "nyanjabeans",
    }

    form = "beans" if (
        key_name in beans_aliases or "beans" in key_name
    ) else "ground"

    products = PackagedProduct.objects.select_related(
        "blend", "pack_size"
    ).filter(is_active=True, form=form)

    target_blend = clean(blend_name)

    for product in products:
        if (
            clean(product.blend.name) == target_blend
            and clean(product.pack_size.label) == key_size
        ):
            return product.pk

    return None


def main():
    if not os.path.exists(SOURCE):
        raise FileNotFoundError(f"Workbook not found: {SOURCE}")

    workbook = load_workbook(SOURCE, data_only=True)
    sheet = workbook.active

    # Recover values only where Excel explicitly merged cells.
# This is safe for customer names and unit prices.
    for column_letter in ("G", "O"):
        column_index = openpyxl.utils.column_index_from_string(column_letter)

        merged_ranges = [
            merged_range
            for merged_range in list(sheet.merged_cells.ranges)
            if merged_range.min_col == column_index
            and merged_range.max_col == column_index
        ]

        for merged_range in merged_ranges:
            first_row = merged_range.min_row
            last_row = merged_range.max_row

            shared_value = sheet.cell(
                row=first_row,
                column=column_index
            ).value

            sheet.unmerge_cells(str(merged_range))

            for row_number in range(first_row, last_row + 1):
                sheet.cell(
                    row=row_number,
                    column=column_index
                ).value = shared_value

    imported = []
    review = []

    

    for row in sheet.iter_rows(min_row=2, values_only=True):

        rows = list(sheet.iter_rows(min_row=2, values_only=True))

# Fill blank dates from the next valid transaction date.
# Work backwards so consecutive blank rows receive the same next date.
    imported = []
    review = []

    # Read all Excel rows once.
    rows = list(sheet.iter_rows(min_row=2, values_only=True))

    # Fill blank dates from the next valid transaction date.
    # Work backwards so consecutive blank rows receive the same next date.
    effective_dates = {}
    next_valid_date = None

    for source_row in reversed(rows):
        source_excel_row = int(source_row[0])
        source_date = source_row[1]
        parsed = parse_date(source_date)

        if parsed:
            next_valid_date = parsed
            effective_dates[source_excel_row] = parsed

        elif source_date is None or clean(source_date) == "":
            if next_valid_date:
                effective_dates[source_excel_row] = next_valid_date

    review = []
    imported = []

    def hold(reason):
        review.append((excel_row, reason))
        # Now process each transaction.
    
        # Track shared Excel transaction values for continuation product rows.
    carry_pack_size = None
    carry_quantity = None
    previous_excel_row = None
    previous_group_key = None

    for row in rows:
        (
            excel_row, transaction_date, excel_product, pack_size,
            quantity, returns, unit_price, total_amount, cash_paid,
            payment_date, weekly_total, outstanding, remarks,
            purpose, taken_by, payment_method
        ) = row[:16]

        excel_row = int(excel_row)


                # Identify rows belonging to the same shared Excel transaction.
        row_group_key = (
            str(transaction_date or "").strip(),
            normalize(remarks),
            normalize(purpose),
            normalize(taken_by),
        )

        effective_pack_size = pack_size
        effective_quantity = quantity

        has_complete_shared_values = (
            bool(pack_size) and quantity is not None
        )

        is_continuation = (
            previous_excel_row is not None
            and excel_row == previous_excel_row + 1
            and row_group_key == previous_group_key
        )

        if has_complete_shared_values:
            carry_pack_size = pack_size
            carry_quantity = quantity

        elif is_continuation:
            if not effective_pack_size:
                effective_pack_size = carry_pack_size

            if effective_quantity is None:
                effective_quantity = carry_quantity

        else:
            carry_pack_size = None
            carry_quantity = None

        previous_excel_row = excel_row
        previous_group_key = row_group_key

        # Only process the September–November historical import section.
       # Only process the September–November import section.
        if excel_row < 508 or excel_row > 947:
            continue

                # Exclude records deliberately deferred for this import.

        if 521 <= excel_row <= 537:
            continue

        # Exclude historical rows already cleared through discounts.
        if 416 <= excel_row <= 421:
            continue

        # Exclude the unresolved reconciliation record.
        # Confirmed transaction date for these historical entries.
        if excel_row in (948, 949, 950):
            transaction_date = "16/11/26"
        if excel_row == 688:
            continue
        product_name = normalize(excel_product)
        purpose_text = normalize(purpose)
        remarks_text = normalize(remarks)
        
        customer_name = normalize(taken_by).strip()

        if not customer_name:
            continue

        customer_key = customer_name.casefold()

        # Apply exclusions BEFORE customer mapping/account validation.
        # Excluded samples and non-sales records must never appear as
        # missing-account review items.
        compact_customer = "".join(
            ch for ch in customer_name.lower() if ch.isalnum()
        )
        compact_purpose = "".join(
            ch for ch in purpose_text.lower() if ch.isalnum()
        )

        if "psfu" in compact_customer:
            continue

        if (
            "coffeeatlast" in compact_customer
            or "coffeeatlast" in compact_purpose
        ):
            continue

        if "shashes" in product_name or "chashes" in product_name:
            continue

        if customer_name in EXCLUDED_CUSTOMERS:
            continue

        if any(term in purpose_text for term in EXCLUDED_PURPOSES):
            continue

        if any(term in product_name for term in EXCLUDED_PRODUCTS):
            continue

        if "sample" in customer_name or "sample" in remarks_text:
            continue

        if "gift" in customer_name or "gift" in purpose_text:
            continue

        # Resolve confirmed customer aliases only for records that survived
        # the established exclusions.
        account_name = ACCOUNT_NAMES.get(customer_key)
        if customer_key == "shantel":
            account_name = "Chantal"

        if not account_name:
            hold(f"Customer mapping missing: {customer_name}")
            continue

        if "psfu" in account_name.lower():
            continue

        account = AccountHolder.objects.filter(
            name__iexact=account_name,
            is_active=True
        ).first()

        if not account:
            hold(f"Account does not exist or is inactive: {account_name}")
            continue

        effective_size = normalize(effective_pack_size).replace(" ", "")
        effective_product = normalize(excel_product).replace(" ", "")


        # Historical entry: Ntanda 2kgs means two 1kg packs.
        if effective_product == "ntanda" and effective_size == "2kgs":
            effective_size = "1kg"
            quantity = 2

        # Default missing sizes to 250g, except sachets and unknown special products.
        if not effective_size:
            if "sachet" not in effective_product and "saches" not in effective_product:
                if "quartercut" not in effective_product:
                    effective_size = "250g"

# Resolve against the currently connected database.
        product_id = product_id_for(excel_product, effective_size)

        if not product_id:
            hold(f"Unmapped product/size: {excel_product} / {pack_size}")
            continue

        if not account_name:
            hold(f"Account does not exist or is inactive: {account_name}")
            continue

        product = PackagedProduct.objects.filter(
            pk=product_id, is_active=True
        ).first()

        account = AccountHolder.objects.filter(
        name__iexact=account_name,
        is_active=True
    ).first()

        if not product:
            hold(
                f"Product ID {product_id} does not exist or is inactive: "
                f"{excel_product} / {pack_size}"
            )
            continue

        if not account:
            hold(
                f"Account does not exist or is inactive: {account_name}"
            )
            continue

        sale_date = effective_dates.get(excel_row)

        if sale_date is None:
            sale_date = parse_date(transaction_date)

        if sale_date is None:
            hold(
                f"Missing date: Excel row {excel_row}. "
                "No valid transaction date was found above this row."
            )
            continue

        sale_date = effective_dates.get(excel_row)

        if sale_date is None:
            sale_date = parse_date(transaction_date)

        if sale_date is None:
            hold(
                f"Missing date: Excel row {excel_row}. "
                "No valid transaction date was found above this row."
            )
            continue

        if not START_DATE <= sale_date <= END_DATE:
            continue

        qty = parse_number(effective_quantity)
        price = parse_number(unit_price)
        total = parse_number(total_amount)

        # Use confirmed historical Nonda prices when Excel unit price is blank.
# Use confirmed historical prices only when Excel unit price is blank.
        if price is None:
            if effective_size == "250g":
                if any(name in effective_product for name in (
                    "mulondo", "ktiko", "ntangawuzi", "ntagawuzi"
                )):
                    price = Decimal("20000")

                elif any(name in effective_product for name in (
                    "tendo", "ntanda", "washedbeans"
                )):
                    price = Decimal("15000")

                else:
                    price = Decimal("20000")

            elif effective_size == "50g":
                price = Decimal("5000")

            elif effective_size == "500g":
                price = Decimal("30000")

            elif effective_size in ("1kg", "1000g"):
                price = Decimal("60000")

        # Quantity and unit price must be valid.
        if qty is None or price is None or qty <= 0 or price <= 0:

            # Ignore continuation rows with both quantity and price blank.

            if 935 <= excel_row <= 941:
                print(
                    "CONTINUATION DEBUG:",
                    excel_row,
                    "product=", excel_product,
                    "qty=", repr(qty),
                    "price=", repr(price),
                    "raw_quantity=", repr(quantity),
                    "raw_price=", repr(unit_price),
                )
            if qty is None and price is None:
                continue

            hold("Missing or invalid quantity or unit price")
            continue

        # Quantity and unit price must bSe valid.
        if qty != qty.to_integral_value():
            hold("Quantity is not a whole number")
            continue

        # Returns are held for manual review to avoid double deductions.

        # Use the Excel total when supplied.
        # If it is blank, calculate quantity × unit price.
        calculated_total = qty * price

        if total is None:
            total = calculated_total

        if total <= 0:
            hold("Total amount is invalid")
            continue

        paid_raw = parse_number(cash_paid)
        paid = paid_raw if paid_raw is not None else Decimal("0")
        balance = parse_number(outstanding)

        # PAID means fully settled.

        # We only import transactions with an outstanding balance.
        # Fully paid transactions are excluded.
        method = None
        is_paid = remarks_text in ("paid", "paiid")

        if is_paid:
            continue

        # Calculate the outstanding quantity after returns.
        returned_qty = parse_number(returns)
        returned_qty = returned_qty if returned_qty is not None else Decimal("0")

        if returned_qty < 0 or returned_qty > qty:
            hold(
                f"Invalid returned quantity: released={qty}, returned={returned_qty}"
            )
            continue

        outstanding_qty = qty - returned_qty

        if outstanding_qty <= 0:
            continue

        # Recalculate the transaction value using only outstanding packs.
        qty = outstanding_qty
        total = qty * price

        # Reconcile any payment against the remaining value.
        if paid < 0 or paid > total:
            hold(
                f"Payment exceeds outstanding value: total={total}, paid={paid}"
            )
            continue

        # Excel outstanding may reflect the original sale before returns.
        # Recalculate it after deducting returned packs.
        if returned_qty > 0:
            balance = total - paid
        elif balance is None:
            balance = total - paid
        if balance < 0 or paid + balance != total:
            hold(
                f"Payment reconciliation failed: total={total}, "
                f"paid={paid}, outstanding={balance}"
            )
            continue

        # We only import the unpaid portion.
        if balance <= 0:
            continue



            method_text = normalize(payment_method)

            method_map = {
                "cash": "cash",
                "mtn": "mobile_money",
                "momo": "mobile_money",
                "mobile money": "mobile_money",
                "airtel": "mobile_money",
                "bank": "bank",
                "bank transfer": "bank",
                "other": "other",
            }

            method = method_map.get(method_text) if method_text else None

            if paid > 0 and method is None:
                hold(f"Payment method needs verification: {payment_method!r}")
                continue


            # A payment method is only required when money was collected.

        # If payment date is missing, use the sale date.
        receipt_date = (
            (parse_date(payment_date) or sale_date)
            if paid > 0 else None
        )

        # Only import rows whose purpose is explicitly sale or blank.
        if purpose_text and purpose_text not in ("sale", "sales"):
            hold(f"Purpose needs verification: {purpose}")
            continue

        marker = f"[HISTORICAL-EXCEL-ROW:{excel_row}]"

        if PackRelease.objects.filter(
            is_historical_import=True,
            notes__contains=marker,
        ).exists():
            continue

        imported.append({
            "excel_row": excel_row,
            "product": product,
            "account": account,
            "quantity": int(qty),
            "price": price,
            "paid": paid,
            "balance": balance,
            "method": method,
            "sale_date": sale_date,
            "receipt_date": receipt_date,
            "marker": marker,
        })

    print("\n========== IMPORT PREVIEW ==========")
    print("Verified releases:", len(imported))
    print("Rows held for review:", len(review))
    print("Database changes made: 0")

    if review:
        from openpyxl import Workbook
        report = Workbook()
        ws = report.active
        ws.title = "Review"
        ws.append(["Excel Row", "Reason"])
        for item in review:
            ws.append(item)

        report.save("historical_imports/import_review_required.xlsx")
        print("Review report: historical_imports/import_review_required.xlsx")

        print("\n========== ROWS HELD FOR REVIEW ==========")

        for excel_row, reason in review:
            print(f"Excel row {excel_row}: {reason}")

        print("========== END OF REVIEW ==========\n")

    answer = input(
        "\nType IMPORT to create these verified records, or anything else to stop: "
    ).strip()

    if answer != "IMPORT":
        print("Stopped. No database records created.")
        return

    created_releases = 0
    created_receipts = 0

    with transaction.atomic():
        for item in imported:
            release = PackRelease.objects.create(
                product=item["product"],
                released_to=item["account"],
                packs_out=item["quantity"],
                billable_packs=item["quantity"],
                selling_price=item["price"],
                status="released",
                purpose="sale",
                is_stock_transfer=False,
                is_historical_import=True,
                notes=(
                    f"Historical sale imported from Excel. "
                    f"{item['marker']}"
                ),
            )

            PackRelease.objects.filter(pk=release.pk).update(
                released_at=timezone.make_aware(
                    datetime.combine(item["sale_date"], time.min)
                )
            )

            created_releases += 1

            if item["paid"] > 0:
                receipt = PaymentReceipt.objects.create(
                    release=release,
                    amount=item["paid"],
                    payment_method=item["method"],
                    notes=f"Historical payment. {item['marker']}",
                )

                PaymentReceipt.objects.filter(pk=receipt.pk).update(
                    collected_at=timezone.make_aware(
                        datetime.combine(item["receipt_date"], time.min)
                    )
                )

                created_receipts += 1

    print("\n========== IMPORT COMPLETE ==========")
    print("Historical releases created:", created_releases)
    print("Payment receipts created:", created_receipts)
    print("Rows held for review:", len(review))


if __name__ == "__main__":
    main()

