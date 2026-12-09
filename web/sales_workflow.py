"""Stock-request, ordinary-sale, return, and payment workflows.

Branch-level consignments live in ``web.services.consignments``.  In particular,
no function here may deliver, audit, or return branch-controlled display stock.

PaymentReceipt is the sole record of money collected. PackSettlement retains
confirmed sale quantities; its amount_paid field is deprecated and ignored.
"""
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import models

from .models import (
    AccountHolder,
    BranchStockLedger,
    BulkStockRequestItem,
    CompanyBranch,
    CoffeeBatchSale,
    CoffeeStock,
    ConsignmentInventory,
    PackagedInventory,
    PackagedProduct,
    PackRelease,
    PackReturn,
    PackSettlement,
    PaymentReceipt,
    PAYMENT_METHOD_CHOICES,
    PriceAdjustmentReason,
    PriceAdjustmentType,
    ReleasePriceAdjustment,
    StockAudit,
    StockMovement,
    StockStage,
    StockRequest,
    StockRequestItem,
    User,
)

ZERO = Decimal("0.00")


def _money(value, label="Amount"):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError(f"{label} must be a valid number.")
    if not result.is_finite():
        raise ValidationError(f"{label} must be a finite amount.")
    if result != result.to_integral_value():
        raise ValidationError(f"{label} must be a whole amount in UGX.")
    return result


def _positive_int(value, label="Quantity"):
    if isinstance(value, bool) or str(value).strip().lstrip("+").isdigit() is False:
        raise ValidationError(f"{label} must be a positive whole number.")
    n = int(value)
    if n <= 0:
        raise ValidationError(f"{label} must be greater than zero.")
    return n


def _valid_method(method, choices):
    if method not in dict(choices):
        raise ValidationError("Select a valid payment method.")
    return method


def _forbid_generic_display(release):
    if release.purpose == "display":
        if release.branch_id is not None:
            raise ValidationError(
                "Branch consignment stock must use the verified branch return workflow."
            )
        raise ValidationError(
            "This is a legacy display release without a branch. Reconcile it to a "
            "branch before processing returns."
        )


def _available(product):
    try:
        return product.inventory.available
    except PackagedInventory.DoesNotExist:
        return 0


def _refresh_request_status(stock_request):
    """Recompute request status across packaged and bulk request lines."""
    items = list(stock_request.items.all())
    bulk_items = list(stock_request.bulk_items.all())
    has_items = bool(items or bulk_items)
    fully_issued = (
        has_items
        and all(item.outstanding_quantity == 0 for item in items)
        and all(item.outstanding_quantity == 0 for item in bulk_items)
    )
    any_issued = (
        any(item.quantity_issued > 0 for item in items)
        or any(item.quantity_issued > ZERO for item in bulk_items)
    )
    if fully_issued:
        stock_request.status = "fulfilled"
        stock_request.fulfilled_at = timezone.now()
    elif any_issued:
        stock_request.status = "partially_fulfilled"
        stock_request.fulfilled_at = None
    else:
        stock_request.status = "pending"
        stock_request.fulfilled_at = None
    stock_request.save(update_fields=["status", "fulfilled_at"])


def refresh_stock_request_status(stock_request):
    stock_request = StockRequest.objects.get(pk=stock_request.pk)
    _refresh_request_status(stock_request)
    return stock_request


@transaction.atomic
def create_stock_request(
    *,
    user,
    purpose,
    destination_type="agent_float",
    items=(),
    bulk_items=(),
    account_holder=None,
    company=None,
    branch: CompanyBranch | None = None,
    notes="",
):
    """Create a request. Display requests cannot be fulfilled by ordinary dispatch."""
    validated = []
    seen = set()
    for product, quantity in items:
        quantity = _positive_int(quantity, "Requested quantity")
        if product.pk in seen:
            raise ValidationError("The same product cannot be added twice to one request.")
        seen.add(product.pk)
        validated.append((product, quantity))

    validated_bulk = []
    seen_bulk = set()
    allowed_stages = {choice[0] for choice in BulkStockRequestItem.STAGE_CHOICES}
    for stock, stage, quantity, price_per_kg, buyer_name in bulk_items:
        if stage not in allowed_stages:
            raise ValidationError("Quakers and the selected coffee stage cannot be sold as bulk coffee.")
        try:
            quantity = Decimal(str(quantity))
            price_per_kg = _money(price_per_kg, "Price per kg")
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("Bulk quantity and price must be valid amounts.")
        if not quantity.is_finite() or quantity <= ZERO or quantity.as_tuple().exponent < -2:
            raise ValidationError("Bulk kilograms must be positive with at most two decimal places.")
        if price_per_kg <= ZERO:
            raise ValidationError("Bulk sale price per kg must be greater than zero.")
        key = (stock.pk, stage)
        if key in seen_bulk:
            raise ValidationError("Each batch and coffee stage may appear only once in a request.")
        seen_bulk.add(key)
        validated_bulk.append((stock, stage, quantity, price_per_kg, buyer_name))

    if not validated and not validated_bulk:
        raise ValidationError("Add at least one packaged or bulk coffee line to the request.")
    if validated_bulk and (
        purpose != "sale"
        or destination_type == "event_display"
        or purpose == "display"
    ):
        raise ValidationError(
            "Bulk coffee can only be requested for sale; use the dedicated packaged consignment workflow for display stock."
        )

    request = StockRequest.objects.create(
        requested_by=user, company=company, purpose=purpose, notes=notes,
        account_holder=account_holder, destination_type=destination_type, branch=branch
    )
    for product, quantity in validated:
        StockRequestItem.objects.create(
            request=request, product=product, quantity_requested=quantity,
        )
    for stock, stage, quantity, price_per_kg, buyer_name in validated_bulk:
        BulkStockRequestItem.objects.create(
            request=request,
            stock=stock,
            stage=stage,
            quantity_requested=quantity,
            price_per_kg=price_per_kg,
            buyer_name=buyer_name.strip(),
        )
    return request


@transaction.atomic
def fulfill_bulk_request_item(*, item, quantity, price_per_kg, user):
    """Fulfil a bulk kilogram line and record its ledger movement atomically."""
    item = (
        BulkStockRequestItem.objects
        .select_for_update(of=("self",))
        .select_related("request", "stock", "request__account_holder", "request__company")
        .get(pk=item.pk)
    )
    request = StockRequest.objects.select_for_update().get(pk=item.request_id)
    if request.status == "cancelled":
        raise ValidationError("This stock request is cancelled.")
    if request.purpose != "sale" or request.destination_type == "event_display":
        raise ValidationError(
            "Bulk coffee cannot be fulfilled through the display/consignment workflow."
        )

    try:
        quantity = Decimal(str(quantity))
        price_per_kg = _money(price_per_kg, "Price per kg")
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("Kilograms and price per kg must be valid amounts.")
    if not quantity.is_finite() or quantity <= ZERO or quantity.as_tuple().exponent < -2:
        raise ValidationError("Issue kilograms must be positive with at most two decimal places.")
    if price_per_kg <= ZERO:
        raise ValidationError("Price per kg must be greater than zero.")
    if quantity > item.outstanding_quantity:
        raise ValidationError(
            f"Only {item.outstanding_quantity} kg remain to fulfil this line."
        )

    stock = CoffeeStock.objects.select_for_update().get(pk=item.stock_id)
    from .services.inventory import get_stage_inventory

    available = Decimal(str(get_stage_inventory(stock, item.stage)))
    if quantity > available:
        raise ValidationError(
            f"Only {available} kg of {stock.batch_number} "
            f"{item.get_stage_display().lower()} coffee are available."
        )

    account_holder = request.account_holder
    if not account_holder and request.company_id and request.company.account_holder_id:
        account_holder = request.company.account_holder
    buyer_name = ""
    if not account_holder and request.company_id:
        buyer_name = request.company.name
    elif not account_holder:
        buyer_name = item.buyer_name.strip() or "Walk-in customer"

    sale = CoffeeBatchSale.objects.create(
        bulk_request_item=item,
        stock=stock,
        stage=item.stage,
        kg_sold=quantity,
        price_per_kg=price_per_kg,
        account_holder=account_holder,
        company=request.company,
        buyer_name=buyer_name,
        created_by=user,
    )
    StockMovement.objects.create(
        stock=stock,
        movement_type="dispatch",
        from_stage=item.stage,
        to_stage=None,
        quantity=quantity,
        reference=f"Bulk sale #{sale.pk}",
        notes=f"Bulk sale for stock request {request.short_number}.",
        created_by=user,
    )
    PackSettlement.objects.create(
        bulk_sale=sale,
        packs_sold=0,
        amount_paid=ZERO,
        status="partial",
        cleared_by=user,
        notes="Bulk sale quantity and price are recorded on the sale.",
    )
    _refresh_request_status(request)
    return sale


@transaction.atomic
def execute_stock_request_fulfillment(request_item, packs_to_issue, user, notes=""):
    """Compatibility entry point. Delegate to the one authoritative issue service."""
    item = StockRequestItem.objects.select_related("request", "product").get(pk=request_item.pk)
    if item.request.purpose == "display":
        raise ValidationError(
            "Use the branch-specific Consignment Delivery page for supermarket display stock."
        )
    return fulfill_request_item(
        item=item,
        quantity=packs_to_issue,
        selling_price=item.product.selling_price,
        manager=user,
        notes=notes,
    )


@transaction.atomic
def fulfill_request_item(
    *,
    item,
    quantity,
    selling_price,
    manager,
    notes="",
):
    """
    Issue packaged stock against one request item.

    Ordinary requests:
        create a normal PackRelease.

    Consignment/display requests:
        create a branch-linked PackRelease and place the
        issued packs into the branch backroom ledger.
    """

    item = (
        StockRequestItem.objects
        .select_for_update(of=("self", "request"))
        .select_related(
            "request",
            "request__company",
            "request__branch",
            "product",
        )
        .get(pk=item.pk)
    )

    request = item.request

    quantity = int(quantity)
    selling_price = Decimal(str(selling_price))

    if request.status == "cancelled":
        raise ValidationError(
            "This stock request is cancelled."
        )

    if quantity <= 0:
        raise ValidationError(
            "Issue quantity must be greater than zero."
        )

    if selling_price < 0:
        raise ValidationError(
            "Price per pack cannot be negative."
        )

    if quantity > item.outstanding_quantity:
        raise ValidationError(
            f"Only {item.outstanding_quantity} packs "
            f"remain to fulfil this item."
        )

    product = (
        PackagedProduct.objects
        .select_for_update()
        .get(pk=item.product_id)
    )

    try:
        inventory = (
            PackagedInventory.objects
            .select_for_update()
            .get(product=product)
        )
    except PackagedInventory.DoesNotExist:
        raise ValidationError(
            f"No packaged stock exists for {product}."
        )

    available = inventory.available

    if quantity > available:
        raise ValidationError(
            f"Only {available} packs of {product} "
            f"are currently available."
        )

    # ---------------------------------------------------------
    # ACCOUNT HOLDER
    # ---------------------------------------------------------

    target_account = request.account_holder

    if (
        not target_account
        and request.company
        and request.company.account_holder
    ):
        target_account = request.company.account_holder

    if not target_account:
        request_user = request.requested_by

        target_account, _ = AccountHolder.objects.get_or_create(
            system_user=request_user,
            defaults={
                "name": (
                    request_user.get_full_name()
                    or request_user.username
                ),
                "account_type": "salesperson",
                "is_active": True,
            },
        )


    # ---------------------------------------------------------
    # CONSIGNMENT VALIDATION
    # ---------------------------------------------------------

    # ---------------------------------------------------------
    # BRANCH DELIVERY VALIDATION
    # ---------------------------------------------------------

    release_branch = None

    is_branch_delivery = (
        request.purpose == "display"
        or (
            request.destination_type == "company"
            and request.branch_id is not None
        )
    )

    if is_branch_delivery:

        if not request.branch_id:
            raise ValidationError(
                "This branch delivery has no destination branch."
            )

        if request.branch.company_id != request.company_id:
            raise ValidationError(
                "The request branch does not belong to the request company."
            )

        if StockAudit.objects.filter(
            branch=request.branch,
            status="pending_approval",
        ).exists():
            raise ValidationError(
                "This branch has a pending audit. "
                "Approve or reject it before issuing more stock."
            )

        release_branch = request.branch


    # ---------------------------------------------------------
    # PHYSICAL RELEASE
    # ---------------------------------------------------------

    release = PackRelease.objects.create(
        product=product,
        request_item=item,
        released_to=target_account,
        company=request.company,
        branch=release_branch,
        purpose=request.purpose,
        packs_out=quantity,
        selling_price=selling_price,
        billable_packs=0,
        created_by=manager,
        notes=notes,
    )


    # ---------------------------------------------------------
    # CONSIGNMENT BRANCH STOCK
    # All new deliveries arrive into BACKROOM first.
    # ---------------------------------------------------------

    
    # ---------------------------------------------------------
    # CONSIGNMENT BRANCH STOCK
    # All new deliveries arrive onto SHELVES first.
    # ---------------------------------------------------------

    if is_branch_delivery:

        branch_inventory, _ = (
            ConsignmentInventory.objects
            .select_for_update()
            .get_or_create(
                branch=request.branch,
                product=product,
                defaults={
                    "current_shelf_quantity": 0,
                    "current_backroom_quantity": 0,
                },
            )
        )

        branch_inventory.current_shelf_quantity += quantity

        branch_inventory.save(
            update_fields=["current_shelf_quantity"]
        )

        BranchStockLedger.objects.create(
            branch=request.branch,
            product=product,
            stock_location="shelf",
            transaction_type="delivery",
            quantity=quantity,
            release=release,
            created_by=manager,
        )



    # ---------------------------------------------------------
    # REQUEST STATUS
    # ---------------------------------------------------------

    request.refresh_from_db()

    request_items = (
        request.items
        .prefetch_related("releases")
        .all()
    )

    if all(
        request_item.outstanding_quantity == 0
        for request_item in request_items
    ):
        request.status = "fulfilled"
        request.fulfilled_at = timezone.now()

    else:
        request.status = "partially_fulfilled"
        request.fulfilled_at = None

    request.save(
        update_fields=[
            "status",
            "fulfilled_at",
        ]
    )

    return release

@transaction.atomic
def return_packs(*, release, packs_returned, condition, disposition,
                 reason="", notes="", user=None):
    """Submit a PENDING ordinary return; stock is restored only after approval."""
    release = (PackRelease.objects.select_for_update()
               .prefetch_related("returns", "settlements")
               .get(pk=release.pk))
    _forbid_generic_display(release)

    quantity = _positive_int(packs_returned, "Return quantity")
    sold = sum(s.packs_sold for s in release.settlements.all())
    available = max(
    release.packs_out
    - sold
    - release.packs_returned
    - release.packs_pending_return
    - release.packs_transferred_out,
    0,
)
    if quantity > available:
        raise ValidationError(f"Only {available} unsold packs remain eligible for return.")

    return PackReturn.objects.create(
        release=release,
        packs_returned=quantity,
        condition=condition,
        disposition=disposition,
        reason=reason,
        notes=notes,
        received_by=user,
        submitted_by=user,
        status="pending_approval",
    )


@transaction.atomic
def settle_release(
    *,
    release,
    packs_sold,
    amount_paid,
    payment_method,
    payment_reference="",
    cashier=None,
    notes="",
):
    """
    Confirm a NEW sale event from an ordinary sale release.

    PackSettlement records the actual sale quantity. Any money received now
    is recorded separately in PaymentReceipt.
    """

    # FIX 1: Kept prefetch_related so that Python can evaluate related sets instantly
    release = (
        PackRelease.objects
        .select_for_update()
        .select_related(
            "product",
            "request_item__request",
        )
        .prefetch_related("returns", "settlements")
        .get(pk=release.pk)
    )

    if (
        not release.request_item_id
        or release.request_item.request.purpose != "sale"
    ):
        raise ValidationError(
            "Only ordinary sale stock can be cleared through "
            "the cashier sale workflow."
        )

    if release.purpose == "display":
        raise ValidationError(
            "Consignment sales are confirmed through approved stock audits."
        )

    if cashier is None:
        raise ValidationError("A cashier is required to record a sale.")

    # FIX 3: Re-add your choice validation if _valid_method is defined in your file
    payment_method = _valid_method(payment_method, PAYMENT_METHOD_CHOICES)

    packs_sold = int(packs_sold)
    amount_paid = _money(amount_paid, "Amount paid")

    if packs_sold <= 0:
        raise ValidationError(
            "Sold quantity must be greater than zero."
        )

    if release.selling_price <= Decimal("0.00"):
        raise ValidationError(
            "This release does not have a valid selling price."
        )

    # ---------------------------------------------------------
    # QUANTITIES ALREADY ACCOUNTED FOR
    # ---------------------------------------------------------

    already_sold = sum(
        (
            settlement.packs_sold
            for settlement in release.settlements.all()
        ),
        0,
    )

    # FIX 2: Filter using Python instead of .filter() to utilize the prefetched data
    all_returns = list(release.returns.all())
    
    approved_returns = sum(
        (item.packs_returned for item in all_returns if item.status == "approved"),
        0,
    )

    pending_returns = sum(
        (item.packs_returned for item in all_returns if item.status == "pending_approval"),
        0,
    )

    available_to_sell = max(
        release.packs_out
        - already_sold
        - approved_returns
        - pending_returns,
        0,
    )

    if packs_sold > available_to_sell:
        raise ValidationError(
            f"Only {available_to_sell} additional pack(s) "
            "remain available to sell."
        )

    amount_due = (
        Decimal(packs_sold)
        * release.selling_price
    )

    if amount_paid < Decimal("0.00"):
        raise ValidationError(
            "Amount paid cannot be negative."
        )

    if amount_paid > amount_due:
        raise ValidationError(
            f"Amount paid cannot exceed UGX {amount_due:,.0f} "
            "for this sale."
        )

    # ---------------------------------------------------------
    # CREATE A NEW SALE EVENT
    # NEVER overwrite an earlier transaction.
    # ---------------------------------------------------------

    balance_before_payment = release.outstanding_balance

    if amount_paid > balance_before_payment:
        raise ValidationError(
            f"Payment exceeds the release's outstanding balance "
            f"of UGX {balance_before_payment:,.0f}."
        )
    settlement = PackSettlement.objects.create(
        release=release,
        packs_sold=packs_sold,
        amount_paid=ZERO,
        status="partial",
        cleared_by=cashier,
        notes=notes,
    )

    if amount_paid > ZERO:
        record_installment_payment(
            release=release,
            amount=amount_paid,
            method=payment_method,
            payment_reference=payment_reference,
            collected_by=cashier,
            notes=notes,
        )

    return settlement


@transaction.atomic
def record_installment_payment(*, amount, method, release=None, bulk_sale=None,
                               payment_reference="", collected_by=None, notes=""):
    """Record a collection against exactly one packaged or bulk sale."""
    if (release is None) == (bulk_sale is None):
        raise ValidationError("Select exactly one sale to receive this payment.")
    if release is not None:
        target = PackRelease.objects.select_for_update().get(pk=release.pk)
        target_field = "release"
    else:
        target = CoffeeBatchSale.objects.select_for_update().get(pk=bulk_sale.pk)
        target_field = "bulk_sale"
    if collected_by is None:
        raise ValidationError("A cashier is required to record this payment.")
    amount = _money(amount)
    if amount <= ZERO:
        raise ValidationError("Payment amount must be greater than zero.")
    method = _valid_method(method, PAYMENT_METHOD_CHOICES)
    owed = target.outstanding_balance
    if owed <= ZERO:
        raise ValidationError("This sale is fully cleared or not yet billable.")
    if amount > owed:
        raise ValidationError(f"Payment exceeds the outstanding balance of UGX {owed:,.0f}.")
    return PaymentReceipt.objects.create(
        **{target_field: target},
        amount=amount,
        payment_method=method,
        payment_reference=payment_reference, collected_by=collected_by, notes=notes,
    )


def record_bulk_sale_payment(*, bulk_sale, amount, method, payment_reference="",
                             collected_by=None, notes=""):
    return record_installment_payment(
        bulk_sale=bulk_sale,
        amount=amount,
        method=method,
        payment_reference=payment_reference,
        collected_by=collected_by,
        notes=notes,
    )



def record_payment(
    *,
    release,
    amount,
    method,
    payment_reference="",
    collected_by=None,
    notes="",
):
    """
    Backward-compatible name for legacy views.

    All payment-only transactions now go through PaymentReceipt.
    """

    return record_installment_payment(
        release=release,
        amount=amount,
        method=method,
        payment_reference=payment_reference,
        collected_by=collected_by,
        notes=notes,
    )


@transaction.atomic
def approve_existing_pack_return(*, return_item, user):
    """Approve an existing ordinary return; never create another return slip."""
    pending = PackReturn.objects.select_for_update().get(pk=return_item.pk)
    if pending.status != "pending_approval":
        raise ValidationError("This return has already been processed.")
    release = (PackRelease.objects.select_for_update()
               .prefetch_related("returns", "settlements")
               .get(pk=pending.release_id))
    if release.purpose == "display" and release.branch_id:
        from .services.consignments import (
            approve_existing_pack_return as approve_branch_return,
        )

        return approve_branch_return(return_item=pending, user=user)

    _forbid_generic_display(release)

    approved = sum(r.packs_returned for r in release.returns.all() if r.status == "approved")
    other_pending = sum(
        r.packs_returned for r in release.returns.all()
        if r.status == "pending_approval" and r.pk != pending.pk
    )
    sold = sum(s.packs_sold for s in release.settlements.all())
    available = (
    release.packs_out
    - sold
    - approved
    - other_pending
    - release.packs_transferred_out
)
    if available < 0:
        raise ValidationError(
            "This release has inconsistent historical sold/return data; reconcile it first."
        )
    if pending.packs_returned > available:
        raise ValidationError(f"Only {available} packs remain eligible for approval.")

    pending.status = "approved"
    pending.approved_by = user
    pending.approved_at = timezone.now()
    pending.received_by = user
    pending.disposition = "accepted"
    pending.save(update_fields=[
        "status", "approved_by", "approved_at", "received_by", "disposition",
    ])

    return pending


def process_branch_audit(*, branch, user, audit_counts_data):
    """Backward-compatible, NON-BILLING adapter for the new branch audit service.

    Prior callers expect (audit, amount). Amount is ALWAYS zero until approval.
    """
    from .services.consignments import submit_branch_audit

    rows = []
    for data in audit_counts_data:
        product = data["product"]
        rows.append({
            "product_id": product.pk,
            "actual_shelf": data["shelf_count"],
            "actual_backroom": data["backroom_count"],
            "shrinkage_shelf": data.get("shrinkage_shelf", 0),
            "shrinkage_backroom": data.get("shrinkage_backroom", 0),
            "selling_price": data["selling_price"],
        })
    return submit_branch_audit(branch=branch, user=user, rows=rows), ZERO


def process_supermarket_audit(*, company, user, audit_items_data, notes=""):
    """DISABLED: company-level audits cannot safely bill multi-branch inventory."""
    raise ValidationError(
        "Company-level audit is retired. Open the supermarket's branch and submit "
        "a branch audit. Only manager approval may create an invoice."
    )


@transaction.atomic
def create_price_adjustment(
    *,
    release,
    adjustment_type,
    quantity_affected,
    target_total_amount,
    reason,
    explanation="",
    evidence_document=None,
    user,
    notes="",
):
    """
    Creates an authorized price adjustment based on a target final total amount.
    The system automatically calculates the required discount/increase difference.
    """
    # 1. Role Authorization Check
    user_role = getattr(user, "role", None)
    if not user.is_superuser and user_role not in (User.Role.ADMIN, User.Role.ACCOUNTS):
        raise ValidationError("Only ADMIN or ACCOUNTS roles may authorize price adjustments.")

    # 2. Lock Release Row
    release = (
        PackRelease.objects
        .select_for_update()
        .prefetch_related("price_adjustments", "returns", "settlements", "payments")
        .get(pk=release.pk)
    )

    if release.status == "settled" or release.outstanding_balance <= Decimal("0.00"):
        raise ValidationError("Cannot adjust prices on a fully settled or closed release.")

    quantity = _positive_int(quantity_affected, "Affected quantity")
    target_total = _money(target_total_amount, "Target total amount")

    if adjustment_type not in dict(PriceAdjustmentType.choices):
        raise ValidationError("Select a valid price adjustment type.")

    if reason not in dict(PriceAdjustmentReason.choices):
        raise ValidationError("Select a valid adjustment reason.")

    # 3. Validate Quantity Boundaries
    max_allowable_quantity = release.packs_out - release.packs_returned
    if quantity > max_allowable_quantity:
        raise ValidationError(
            f"Affected quantity ({quantity}) cannot exceed the active unreturned "
            f"packs ({max_allowable_quantity}) on this release."
        )

    # 4. Automatically calculate total adjustment amount from current net amount due vs target total
    current_due = release.net_amount_due
    
    if adjustment_type == "discount":
        if target_total >= current_due:
            raise ValidationError("Target total for a discount must be less than the current amount due.")
        total_adjustment = current_due - target_total
    elif adjustment_type == "increase":
        if target_total <= current_due:
            raise ValidationError("Target total for a price increase must be greater than the current amount due.")
        total_adjustment = target_total - current_due
    else:
        total_adjustment = abs(target_total - current_due)

    # Compute per-unit adjustment amount automatically
    unit_amount = total_adjustment / Decimal(quantity)

    # 5. Create Immutable Adjustment Record
    adjustment = ReleasePriceAdjustment.objects.create(
        release=release,
        adjustment_type=adjustment_type,
        quantity_affected=quantity,
        unit_adjustment_amount=unit_amount,
        total_adjustment_amount=total_adjustment,
        reason=reason,
        explanation=explanation.strip(),
        evidence_document=evidence_document,
        authorized_by=user,
        notes=notes.strip(),
    )

    return adjustment