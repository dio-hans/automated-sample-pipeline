"""Atomic physical-stock and payment-responsibility transfers.

A transfer may move only stock that is both physically available and still
financially uncleared. Posted allocations preserve the source history; the
PackRelease financial properties use those allocations to move the receivable
without modifying or deleting historical PaymentReceipt rows.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from ..models import (
    AccountHolder,
    BranchStockLedger,
    Company,
    CompanyBranch,
    ConsignmentInventory,
    PackRelease,
    PackReturn,
    PackagedProduct,
    StockTransfer,
    StockTransferAllocation,
    StockTransferItem,
    User,
)

ZERO = Decimal("0.00")


def _validation_message(exc):
    return "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)

def _validate_unit_price(unit_price, product_label):
    """Ensure financial valuations are explicit and valid."""
    price = Decimal(unit_price or ZERO)

    if price <= ZERO:
        raise ValidationError(
            f"{product_label}: cannot execute transfer because no valid "
            "historical selling price has been established. "
            "Please resolve the stock valuation before proceeding."
        )

    return price


def _approved_and_pending_returns(release):
    rows = list(release.returns.all())
    approved = sum(r.packs_returned for r in rows if r.status == "approved")
    pending = sum(r.packs_returned for r in rows if r.status == "pending_approval")
    return approved, pending


def _release_transfer_out(release):
    return (
        StockTransferAllocation.objects.filter(
            source_release=release,
            transfer_item__transfer__is_posted=True,
        ).aggregate(total=Sum("quantity"))["total"]
        or 0
    )


def _transfer_lot_transfer_out(transfer_item):
    return (
        StockTransferAllocation.objects.filter(
            source_transfer_item=transfer_item,
            transfer_item__transfer__is_posted=True,
        ).aggregate(total=Sum("quantity"))["total"]
        or 0
    )


def _settled_packs(release):
    return sum((int(s.packs_sold or 0) for s in release.settlements.all()), 0)

def _financially_available_packs(*, outstanding_balance, unit_price, product_label):
    """Whole packs whose value is still unpaid; never transfer paid value."""
    outstanding_balance = Decimal(outstanding_balance or ZERO)
    unit_price = Decimal(unit_price or ZERO)

    if outstanding_balance <= ZERO:
        return 0

    if unit_price <= ZERO:
        raise ValidationError(
            f"{product_label}: the stock has no valid selling price, so its "
            "unpaid transferable quantity cannot be established."
        )

    return int(outstanding_balance // unit_price)


def _effective_release_unit_price(release):
    """Determine the per-pack value of a release."""
    quantity = int(release.packs_out or 0)

    if quantity <= 0:
        return ZERO

    if release.is_stock_transfer and release.stock_transfer_item_id:
        item = release.stock_transfer_item

        total_value = Decimal(item.total_value or ZERO)

        if total_value > ZERO and item.packs_transferred:
            return (
                total_value / Decimal(item.packs_transferred)
            ).quantize(Decimal("0.01"))

        recorded_price = Decimal(item.unit_selling_price or ZERO)

        if recorded_price > ZERO:
            return recorded_price

    if release.gross_amount and Decimal(release.gross_amount) > ZERO:
        base_value = Decimal(release.gross_amount)
    else:
        base_value = (
            Decimal(release.selling_price or ZERO) * Decimal(quantity)
        )

    adjusted_value = (
        base_value
        - Decimal(release.total_discounts or ZERO)
        + Decimal(release.total_price_increases or ZERO)
        - Decimal(release.return_credit or ZERO)
    )

    if adjusted_value <= ZERO:
        return ZERO

    return (adjusted_value / Decimal(quantity)).quantize(
        Decimal("0.01")
    )


def _available_from_release(release):
    """Calculate physical packs remaining in an original release."""
    approved, pending = _approved_and_pending_returns(release)

    available = (
        release.packs_out
        - approved
        - pending
        - _settled_packs(release)
        - _release_transfer_out(release)
    )

    if available < 0:
        raise ValidationError(
            f"{release.product}: release #{release.pk} has inconsistent "
            "return, sale, or transfer history. Reconcile it before proceeding."
        )

    return available


def _available_from_transfer_lot(transfer_item):
    receipt = (
        PackRelease.objects
        .prefetch_related("returns", "settlements")
        .filter(stock_transfer_item=transfer_item)
        .first()
    )

    approved = pending = sold = 0

    if receipt:
        approved, pending = _approved_and_pending_returns(receipt)
        sold = _settled_packs(receipt)

    available = (
        transfer_item.packs_transferred
        - approved
        - pending
        - sold
        - _transfer_lot_transfer_out(transfer_item)
    )

    if available < 0:
        raise ValidationError(
            f"{transfer_item.product}: received transfer "
            f"#{transfer_item.pk} has inconsistent stock history."
        )

    return available

def get_account_stock_summary(account):
    """Return live physical stock by product for the account portfolio page.

    Only non-branch releases and posted account-to-account transfer receipts are
    included. Branch stock is held in ConsignmentInventory/BranchStockLedger.
    """
    totals = defaultdict(int)
    products = {}

    releases = (
        PackRelease.objects.filter(
            released_to=account,
            is_stock_transfer=False,
            branch__isnull=True,
        )
        .exclude(purpose="display")
        .select_related("product__blend", "product__pack_size")
        .prefetch_related("returns", "settlements")
        .order_by("released_at", "pk")
    )
    for release in releases:
        try:
            available = _available_from_release(release)
        except ValidationError:
            # Do not let an inconsistent historical release crash
            # the account portfolio page.
            # It remains blocked from stock transfers until reconciled.
            continue

        if available:
            totals[release.product_id] += available
            products[release.product_id] = release.product

    incoming_items = (
        StockTransferItem.objects.filter(
            transfer__destination_account=account,
            transfer__is_posted=True,
        )
        .select_related("product__blend", "product__pack_size")
        .order_by("transfer__transferred_at", "pk")
    )
    for item in incoming_items:
        available = _available_from_transfer_lot(item)
        if available:
            totals[item.product_id] += available
            products[item.product_id] = item.product

    return [
        {
            "product": products[product_id],
            "available_packs": quantity,
        }
        for product_id, quantity in sorted(
            totals.items(),
            key=lambda pair: (
                pair[0],
                str(products[pair[0]]),
            ),
        )
        if quantity > 0
    ]


def _normalise_items(items):
    """Validate and consolidate duplicate product rows before touching stock."""
    grouped = defaultdict(int)
    for product_id, raw_quantity in items:
        product_id = (product_id or "").strip()
        raw_quantity = (raw_quantity or "").strip()
        if not product_id and not raw_quantity:
            continue
        if not product_id or not raw_quantity:
            raise ValidationError("Every product row must include both a product and quantity.")
        try:
            parsed_product_id = int(product_id)
            quantity = int(raw_quantity)
        except (TypeError, ValueError):
            raise ValidationError("A transfer row contains an invalid product or pack quantity.")
        if parsed_product_id <= 0 or quantity <= 0:
            raise ValidationError("Transfer quantities must be positive whole numbers.")
        grouped[parsed_product_id] += quantity
    if not grouped:
        raise ValidationError("Select at least one product and enter a positive quantity.")
    return dict(grouped)



def _get_source_lots(*, account, product_id):
    """
    Lock source lots and return FIFO quantities that are BOTH:
    - physically available
    - financially unpaid and transferable
    """
    lots = []

    releases = list(
        PackRelease.objects.select_for_update()
        .filter(
            released_to=account,
            product_id=product_id,
            is_stock_transfer=False,
            branch__isnull=True,
        )
        .exclude(purpose="display")
        .prefetch_related("returns", "settlements")
        .order_by("released_at", "pk")
    )

    # Original account releases
    for release in releases:
        physical_available = _available_from_release(release)

        if physical_available <= 0:
            continue

        unit_price = _effective_release_unit_price(release)
        outstanding = Decimal(release.outstanding_balance or ZERO)

        financial_available = _financially_available_packs(
            outstanding_balance=outstanding,
            unit_price=unit_price,
            product_label=str(release.product),
        )

        transferable = min(physical_available, financial_available)

        if transferable <= 0:
            continue

        lots.append({
            "kind": "release",
            "object": release,
            "available": transferable,
            "date": release.released_at,
            "unit_price": unit_price,
            "outstanding": outstanding,
        })

    # Stock previously received through another account transfer
    incoming = list(
        StockTransferItem.objects.select_for_update()
        .filter(
            transfer__destination_account=account,
            transfer__is_posted=True,
            product_id=product_id,
        )
        .select_related("transfer", "product")
        .order_by("transfer__transferred_at", "pk")
    )

    for item in incoming:
        physical_available = _available_from_transfer_lot(item)

        if physical_available <= 0:
            continue

        # An account transfer should have a corresponding receipt.
        # Without it, we cannot reliably establish its outstanding balance.
        receipt = (
            PackRelease.objects.select_for_update()
            .prefetch_related("returns", "settlements")
            .filter(stock_transfer_item=item)
            .first()
        )

        if not receipt:
            raise ValidationError(
                f"{item.product}: the incoming transfer has no financial "
                "receipt. Its unpaid transferable quantity cannot be established."
            )

        unit_price = _effective_release_unit_price(receipt)
        outstanding = Decimal(receipt.outstanding_balance or ZERO)

        financial_available = _financially_available_packs(
            outstanding_balance=outstanding,
            unit_price=unit_price,
            product_label=str(item.product),
        )

        transferable = min(physical_available, financial_available)

        if transferable <= 0:
            continue

        lots.append({
            "kind": "transfer_item",
            "object": item,
            "available": transferable,
            "date": item.transfer.transferred_at,
            "unit_price": unit_price,
            "outstanding": outstanding,
        })

    lots.sort(key=lambda lot: (lot["date"], lot["object"].pk))

    return lots



def _parse_submission_key(value):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        raise ValidationError("The transfer form has expired. Refresh the page and submit again.")


@transaction.atomic
def execute_stock_transfer(
    *,
    source_account_id,
    destination_account_id=None,
    destination_company_id=None,
    destination_branch_id=None,
    destination_stock_location="shelf",
    submission_key,
    items,
    user,
    notes="",
):
    """Post a multi-product transfer as one all-or-nothing inventory transaction."""
    permitted_roles = (User.Role.ADMIN, User.Role.MANAGER, User.Role.PRODUCTION)
    role = getattr(user, "role", None)
    if not (getattr(user, "is_superuser", False) or role in permitted_roles):
        raise ValidationError("You do not have permission to transfer packaged stock.")

    grouped_items = _normalise_items(items)
    key = _parse_submission_key(submission_key)
    if destination_stock_location not in {"shelf", "backroom"}:
        raise ValidationError("Choose a valid receiving stock location.")

    # Locking the source account serialises repeat submissions from the same
    # account. The unique submission key then makes a replay harmless.
    source = (
        AccountHolder.objects.select_for_update()
        .filter(pk=source_account_id)
        .first()
    )
    if source is None:
        raise ValidationError("The source account could not be found.")

    duplicate = StockTransfer.objects.select_for_update().filter(submission_key=key).first()
    if duplicate:
        if duplicate.is_posted:
            duplicate._duplicate_submission = True
            return duplicate
        raise ValidationError("This transfer reference already exists but is not posted. Contact an administrator.")

    dest_account = None
    dest_company = None
    branch = None
    if bool(destination_account_id) == bool(destination_company_id):
        raise ValidationError("Select exactly one destination: an account holder or a company.")

    if destination_account_id:
        dest_account = AccountHolder.objects.select_for_update().filter(
            pk=destination_account_id,
            is_active=True,
        ).first()
        if dest_account is None:
            raise ValidationError("Select a valid active destination account.")
        if dest_account.pk == source.pk:
            raise ValidationError("The source and destination accounts must be different.")
        if Company.objects.filter(account_holder=dest_account).exists():
            raise ValidationError("This account belongs to a company. Select the company and its receiving branch instead.")
        if destination_branch_id:
            raise ValidationError("Account-to-account transfers cannot select a company branch.")

    if destination_company_id:
        dest_company = Company.objects.select_for_update().filter(pk=destination_company_id).first()
        if dest_company is None:
            raise ValidationError("Select a valid destination company.")
        if not destination_branch_id:
            raise ValidationError("A receiving branch is required for a company stock transfer.")
        branch = (
            CompanyBranch.objects.select_for_update()
            .filter(pk=destination_branch_id, company=dest_company, is_active=True)
            .first()
        )
        if branch is None:
            raise ValidationError("Select an active branch that belongs to the selected company.")
        if not dest_company.account_holder_id:
            raise ValidationError("The destination company does not have an account-holder ledger.")

        from .consignments import _block_pending_audit, _consistent_ledger
        _block_pending_audit(branch)

    # Validate all product lines before creating any transfer document.
    source_lots_by_product = {}
    for product_id, requested_quantity in grouped_items.items():
        lots = _get_source_lots(account=source, product_id=product_id)
        available = sum(lot["available"] for lot in lots)
        if requested_quantity > available:
            product = (
                lots[0]["object"].product if lots
                else None
            )
            product_label = str(product) if product else f"product #{product_id}"
            raise ValidationError(
                f"{product_label}: {source.name} has only {available} available pack(s); "
                f"you requested {requested_quantity}."
            )
        source_lots_by_product[product_id] = lots

    transfer = StockTransfer.objects.create(
        source_account=source,
        destination_account=dest_account,
        destination_company=dest_company,
        destination_branch=branch,
        destination_stock_location=destination_stock_location,
        submission_key=key,
        transferred_by=user,
        notes=(notes or "").strip(),
        is_posted=False,
    )

    branch_increments = defaultdict(int)

   
    for product_id, requested_quantity in grouped_items.items():
        lots = source_lots_by_product[product_id]
        item = StockTransferItem.objects.create(
            transfer=transfer,
            product_id=product_id,
            packs_transferred=requested_quantity,
        )

        remaining = requested_quantity
        value_total = ZERO
        remaining = requested_quantity
        value_total = ZERO
        while remaining:
            lot = next((candidate for candidate in lots if candidate["available"] > 0), None)
            if lot is None:
                raise ValidationError(
                    f"Stock for product #{product_id} changed while the transfer was being posted. Retry."
                )
            allocated = min(remaining, lot["available"])
            unit_lot_price = _validate_unit_price(
            lot["unit_price"],
            str(lot["object"].product),
        )
            allocation_fields = {
                "transfer_item": item,
                "quantity": allocated,
            }
            
            if lot["kind"] == "release":
                allocation_fields["source_release"] = lot["object"]
            else:
                allocation_fields["source_transfer_item"] = lot["object"]
                
            

            allocated_value = (
                unit_lot_price * Decimal(allocated)
            ).quantize(Decimal("0.01"))

            allocation_fields["allocated_value"] = allocated_value

            StockTransferAllocation.objects.create(**allocation_fields)

            value_total += allocated_value
            lot["available"] -= allocated
            remaining -= allocated

        # Keep the source unit valuation with safety fallback
        unit_price = (
    value_total / Decimal(requested_quantity)
        ).quantize(Decimal("0.01"))

        unit_price = _validate_unit_price(
            unit_price,
            str(item.product),
        )

        item.unit_selling_price = unit_price
        item.total_value = value_total
        item.save(update_fields=["unit_selling_price", "total_value"])

        if dest_company:
            branch_increments[product_id] += requested_quantity
            # The receipt release is visible to branch audits but excluded from
            # central-warehouse deductions and all ordinary financial queries.
            PackRelease.objects.create(
                product_id=product_id,
                released_to_id=dest_company.account_holder_id,
                company=dest_company,
                branch=branch,
                purpose="display",
                packs_out=requested_quantity,
                billable_packs=0,
                selling_price=unit_price,
                created_by=user,
                notes=f"Stock transfer #{transfer.pk} received from {source.name}. {notes or ''}".strip(),
                is_stock_transfer=True,
                stock_transfer_item=item,
            )
        else:
            # The destination receives a valued release. Its stock-transfer flag
            # keeps it out of central-warehouse deduction while the normal
            # PackRelease receivable properties expose the transferred value.
            PackRelease.objects.create(
                product_id=product_id,
                released_to=dest_account,
                purpose="sale",
                packs_out=requested_quantity,
                billable_packs=0,
                selling_price=unit_price,
                created_by=user,
                notes=f"Stock transfer #{transfer.pk} received from {source.name}. {notes or ''}".strip(),
                is_stock_transfer=True,
                stock_transfer_item=item,
            )

    if branch:
        from .consignments import _consistent_ledger
        for product_id, quantity in branch_increments.items():
            inventory, _ = ConsignmentInventory.objects.get_or_create(
                branch=branch,
                product_id=product_id,
            )
            inventory = ConsignmentInventory.objects.select_for_update().get(pk=inventory.pk)
            _consistent_ledger(inventory)
            field = (
                "current_shelf_quantity"
                if destination_stock_location == "shelf"
                else "current_backroom_quantity"
            )
            setattr(inventory, field, getattr(inventory, field) + quantity)
            inventory.save(update_fields=[field])
            BranchStockLedger.objects.create(
                branch=branch,
                product_id=product_id,
                stock_location=destination_stock_location,
                transaction_type="transfer_in",
                quantity=quantity,
                created_by=user,
            )

    transfer.is_posted = True
    transfer.posted_at = timezone.now()
    transfer.save(update_fields=["is_posted", "posted_at"])
    return transfer

