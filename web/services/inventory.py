from decimal import Decimal
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.core.exceptions import ValidationError
from ..models import (
    CoffeeStock,
    InternalStockIssueItem,
    PackagedStockAdjustment,
    PackagedStockReceipt,
    StockMovement,
    PackagedProduct,
    PackagedInventory,
    PackagingRun,
    PackagingRunOutput,
    PackRelease,
    PackReturn,
    RoastedSackSale,
    StockStage,
    User,
)
from django.db.models import (
    OuterRef,
    Subquery,
    Value,
    IntegerField,
    ExpressionWrapper,
    F,
)
from django.db.models.functions import Coalesce

ZERO = Decimal("0.00")



def annotate_packaged_inventory(queryset):
    """Annotate inventory with database-calculated stock movement totals."""

    produced = (
        PackagingRunOutput.objects
        .filter(
            product_id=OuterRef("product_id"),
            run__status="completed",
        )
        .order_by()
        .values("product_id")
        .annotate(total=Sum("packs_produced"))
        .values("total")[:1]
    )

    released = (
        PackRelease.objects
        .filter(
            product_id=OuterRef("product_id"),
            is_stock_transfer=False,
            is_historical_import=False,
        )
        .order_by()
        .values("product_id")
        .annotate(total=Sum("packs_out"))
        .values("total")[:1]
    )

    returned = (
        PackReturn.objects
        .filter(
            release__product_id=OuterRef("product_id"),
            status="approved",
            condition="good",
        )
        .order_by()
        .values("release__product_id")
        .annotate(total=Sum("packs_returned"))
        .values("total")[:1]
    )

    adjusted = (
        PackagedStockAdjustment.objects
        .filter(product_id=OuterRef("product_id"))
        .order_by()
        .values("product_id")
        .annotate(total=Sum("quantity_delta"))
        .values("total")[:1]
    )

    internally_used = (
        InternalStockIssueItem.objects
        .filter(
            packaged_product_id=OuterRef("product_id"),
            packs__isnull=False,
        )
        .order_by()
        .values("packaged_product_id")
        .annotate(total=Sum("packs"))
        .values("total")[:1]
    )

    received = (
        PackagedStockReceipt.objects
        .filter(product_id=OuterRef("product_id"))
        .order_by()
        .values("product_id")
        .annotate(total=Sum("quantity"))
        .values("total")[:1]
    )

    zero = Value(0, output_field=IntegerField())
    integer = IntegerField()

    return (
        queryset
        .annotate(
            produced_total=Coalesce(
                Subquery(produced, output_field=integer), zero
            ),
            packs_released=Coalesce(
                Subquery(released, output_field=integer), zero
            ),
            packs_returned=Coalesce(
                Subquery(returned, output_field=integer), zero
            ),
            adjusted_total=Coalesce(
                Subquery(adjusted, output_field=integer), zero
            ),
            internally_used_total=Coalesce(
                Subquery(internally_used, output_field=integer), zero
            ),
            received_total=Coalesce(
                Subquery(received, output_field=integer), zero
            ),
        )
        .annotate(
            available=ExpressionWrapper(
                F("produced_total")
                + F("received_total")
                - F("packs_released")
                + F("packs_returned")
                + F("adjusted_total")
                - F("internally_used_total"),
                output_field=integer,
            )
        )
    )


def cache_packaged_inventory_totals(inventory):
    inventory = list(inventory)
    product_ids = [item.product_id for item in inventory]
    if not product_ids:
        return inventory

    produced_by_product = dict(
        PackagingRunOutput.objects
        .filter(run__status="completed", product_id__in=product_ids)
        .values("product_id")
        .annotate(total=Sum("packs_produced"))
        .values_list("product_id", "total")
    )
    released_by_product = dict(
    PackRelease.objects
    .filter(
        product_id__in=product_ids,
        is_stock_transfer=False,
        is_historical_import=False,
    )
    .values("product_id")
    .annotate(total=Sum("packs_out"))
    .values_list("product_id", "total")
)
    returned_by_product = dict(
        PackReturn.objects
        .filter(
            release__product_id__in=product_ids,
            status="approved",
            condition="good",
        )
        .values("release__product_id")
        .annotate(total=Sum("packs_returned"))
        .values_list("release__product_id", "total")
    )
    adjusted_by_product = dict(
        PackagedStockAdjustment.objects
        .filter(product_id__in=product_ids)
        .values("product_id")
        .annotate(total=Sum("quantity_delta"))
        .values_list("product_id", "total")
    )
    # Use the actual FK field name on InternalStockIssueItem: packaged_product.
    internal_issues_by_product = dict(
        InternalStockIssueItem.objects
        .filter(packaged_product_id__in=product_ids, packs__isnull=False)
        .values("packaged_product_id")
        .annotate(total=Sum("packs"))
        .values_list("packaged_product_id", "total")
    )

    received_by_product = dict(
        PackagedStockReceipt.objects
        .filter(product_id__in=product_ids)
        .values("product_id")
        .annotate(total=Sum("quantity"))
        .values_list("product_id", "total")
    )

    for item in inventory:
        item._packs_produced_cache = produced_by_product.get(item.product_id, 0) or 0
        item._packs_released_cache = released_by_product.get(item.product_id, 0) or 0
        item._packs_returned_cache = returned_by_product.get(item.product_id, 0) or 0
        item._packs_adjusted_cache = adjusted_by_product.get(item.product_id, 0) or 0
        item._packs_received_cache = received_by_product.get(item.product_id, 0) or 0
        item._packs_used_internally_cache = internal_issues_by_product.get(item.product_id, 0) or 0
        item._available_cache = (
            item._packs_produced_cache
            - item._packs_released_cache
            + item._packs_returned_cache
            + item._packs_adjusted_cache
            - item._packs_used_internally_cache
            + item._packs_received_cache
        )

    return inventory


# 3. Add the following two service functions below cache_packaged_inventory_totals
# (before the RAW / STAGE INVENTORY section is a good location).


def _require_packaged_stock_admin(user):
    if (
        user is None
        or (
            not getattr(user, "is_superuser", False)
            and getattr(user, "role", None)
            not in (User.Role.ADMIN, User.Role.PRODUCTION)
        )
    ):
        raise ValidationError(
            "Only a System Admin or Production Manager can adjust packaged stock."
        )
    
def _validate_counted_pack_quantity(value):
    if isinstance(value, bool):
        raise ValidationError("Counted stock must be a whole number of packs.")
    try:
        quantity = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError("Counted stock must be a whole number of packs.")
    if quantity < 0:
        raise ValidationError("Counted stock cannot be negative.")
    return quantity


@transaction.atomic
def set_packaged_stock_count(*, product, counted_quantity, reason, user):
    """Set one SKU to its counted balance without deleting stock history."""
    _require_packaged_stock_admin(user)
    counted_quantity = _validate_counted_pack_quantity(counted_quantity)
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Enter a reason for the stock adjustment.")
    if len(reason) > 2000:
        raise ValidationError("The adjustment reason cannot exceed 2,000 characters.")

    locked_product = PackagedProduct.objects.select_for_update().get(pk=product.pk)
    inventory, _ = PackagedInventory.objects.select_for_update().get_or_create(
        product=locked_product
    )

    # Use the live, uncached balance; the delta makes the displayed balance
    # equal the physical count after the new adjustment is recorded.
    previous_quantity = inventory.available
    quantity_delta = counted_quantity - previous_quantity
    if quantity_delta == 0:
        return None

    return PackagedStockAdjustment.objects.create(
        product=locked_product,
        previous_quantity=previous_quantity,
        counted_quantity=counted_quantity,
        quantity_delta=quantity_delta,
        reason=reason,
        adjusted_by=user,
    )


@transaction.atomic
def receive_packaged_stock(*, product, quantity, user, notes=""):
    """Record packaged stock received from the store."""

    if not user or not user.is_authenticated:
        raise ValidationError("A valid receiving user is required.")

    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        raise ValidationError("Enter a valid receipt quantity.")

    if quantity <= 0:
        raise ValidationError("Receipt quantity must be greater than zero.")

    notes = (notes or "").strip()

    if len(notes) > 2000:
        raise ValidationError("Notes cannot exceed 2,000 characters.")

    locked_product = (
        PackagedProduct.objects
        .select_for_update()
        .get(pk=product.pk)
    )

    if not locked_product.is_active:
        raise ValidationError("Cannot receive stock for an inactive product.")

    PackagedInventory.objects.get_or_create(product=locked_product)

    return PackagedStockReceipt.objects.create(
        product=locked_product,
        quantity=quantity,
        source="store",
        received_by=user,
        notes=notes,
    )


@transaction.atomic
def reset_packaged_stock_to_zero(*, reason, user):
    """Set every existing packaged-inventory row to zero, retaining history."""
    _require_packaged_stock_admin(user)
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError("Enter a reason for the bulk stock reset.")
    if len(reason) > 2000:
        raise ValidationError("The reset reason cannot exceed 2,000 characters.")

    inventory_rows = list(
        PackagedInventory.objects.select_for_update().order_by("pk")
    )
    cache_packaged_inventory_totals(inventory_rows)

    adjustments = []
    for inventory in inventory_rows:
        previous_quantity = int(inventory.available)
        if previous_quantity == 0:
            continue
        adjustments.append(
            PackagedStockAdjustment(
                product_id=inventory.product_id,
                previous_quantity=previous_quantity,
                counted_quantity=0,
                quantity_delta=-previous_quantity,
                reason=reason,
                adjusted_by=user,
            )
        )

    if adjustments:
        PackagedStockAdjustment.objects.bulk_create(adjustments)
    return len(adjustments)


# ============================================================
# RAW / STAGE INVENTORY
# ============================================================


# ============================================================
# KG-BASED INVENTORY
# ============================================================

def get_stage_inventory(stock, stage):
    totals = (
        stock.movements
        .filter(Q(to_stage=stage) | Q(from_stage=stage))
        .aggregate(
            incoming=Sum("quantity", filter=Q(to_stage=stage)),
            outgoing=Sum("quantity", filter=Q(from_stage=stage)),
        )
    )

    return (totals["incoming"] or ZERO) - (totals["outgoing"] or ZERO)


def get_green_available(stock):
    return get_stage_inventory(
        stock,
        StockStage.GREEN,
    )


def get_roasted_available(stock):
    return get_stage_inventory(
        stock,
        StockStage.ROASTED,
    )


def get_ground_available(stock):
    return get_stage_inventory(
        stock,
        StockStage.GROUND,
    )


def get_quaker_available(stock):
    return get_stage_inventory(
        stock,
        StockStage.QUAKERS,
    )


def get_stock_available(stock):

    return (
        get_green_available(stock)
        + get_roasted_available(stock)
        + get_ground_available(stock)
        + get_quaker_available(stock)
    )


def get_stock_rows_with_cached_inventory(queryset):
    zero = Decimal("0.00")
    stages = (
        ("green", StockStage.GREEN),
        ("roasted", StockStage.ROASTED),
        ("ground", StockStage.GROUND),
        ("quakers", StockStage.QUAKERS),
    )

    annotations = {
        "inventory_in_calc": Sum(
            "movements__quantity",
            filter=Q(movements__to_stage__isnull=False),
        ),
        "inventory_out_calc": Sum(
            "movements__quantity",
            filter=Q(movements__from_stage__isnull=False),
        ),
    }

    for name, stage in stages:
        annotations[f"{name}_in_calc"] = Sum(
            "movements__quantity",
            filter=Q(movements__to_stage=stage),
        )
        annotations[f"{name}_out_calc"] = Sum(
            "movements__quantity",
            filter=Q(movements__from_stage=stage),
        )

    stocks = list(queryset.annotate(**annotations))

    for stock in stocks:
        stock._quantity_available_cache = (
            stock.inventory_in_calc or zero
        ) - (
            stock.inventory_out_calc or zero
        )
        stock._stage_quantity_cache = {
            stage: (
                getattr(stock, f"{name}_in_calc") or zero
            ) - (
                getattr(stock, f"{name}_out_calc") or zero
            )
            for name, stage in stages
        }

    return stocks


# NOTE:
# Do not use get_packaged_available() for packaged
# inventory. Packaged coffee is measured in PACKS,
# not kilograms, and is tracked by PackagedInventory.


# ============================================================
# RECEIVING
# ============================================================

@transaction.atomic
def record_receipt(
    stock,
    quantity,
    user=None,
    reference="",
    notes="",
):
    """
    Record coffee entering green inventory.
    """

    quantity = Decimal(quantity)

    if quantity <= 0:
        raise ValueError(
            "Receipt quantity must be greater than zero."
        )

    locked_stock = (
        CoffeeStock.objects
        .select_for_update()
        .get(pk=stock.pk)
    )

    return StockMovement.objects.create(
        stock=locked_stock,
        movement_type="receipt",
        from_stage=None,
        to_stage="green_received",
        quantity=quantity,
        reference=reference,
        notes=notes,
        created_by=user,
    )


# ============================================================
# GENERIC STAGE MOVEMENT
# ============================================================

@transaction.atomic
def move_stock(
    *,
    stock,
    quantity,
    from_stage,
    to_stage,
    movement_type,
    user=None,
    reference="",
    notes="",
):
    """
    Move coffee between kg-based inventory stages.

    This is used for genuine internal transfers such as:

        roasted â†’ ground

    It should NOT be used for roasting, sorting or grinding
    when the process has a separate return/output.
    """

    quantity = Decimal(quantity)

    if quantity <= ZERO:
        raise ValueError(
            "Movement quantity must be greater than zero."
        )

    locked_stock = (
        CoffeeStock.objects
        .select_for_update()
        .get(pk=stock.pk)
    )

    available = get_stage_inventory(
        locked_stock,
        from_stage,
    )

    if quantity > available:
        raise ValueError(
            f"Only {available} kg is available at "
            f"{from_stage}."
        )

    return StockMovement.objects.create(
        stock=locked_stock,
        movement_type=movement_type,
        from_stage=from_stage,
        to_stage=to_stage,
        quantity=quantity,
        reference=reference,
        notes=notes,
        created_by=user,
    )
# ============================================================
# PACKAGING
# ============================================================

@transaction.atomic
def issue_for_packaging(
    *,
    stock,
    product,
    input_kg,
    user=None,
    notes="",
):
    input_kg = Decimal(input_kg)

    if input_kg <= ZERO:
        raise ValueError(
            "Packaging input must be greater than zero."
        )

    if product.form == "beans":
        source_stage = StockStage.ROASTED

    elif product.form == "ground":
        source_stage = StockStage.GROUND

    else:
        raise ValueError(
            f"Unsupported product form: {product.form}"
        )

    locked_stock = (
        CoffeeStock.objects
        .select_for_update()
        .get(pk=stock.pk)
    )

    available = get_stage_inventory(
        locked_stock,
        source_stage,
    )

    if input_kg > available:
        raise ValueError(
            f"Only {available} kg is available at "
            f"{source_stage}."
        )

    run = PackagingRun.objects.create(
        stock=locked_stock,
        product=product,
        source_stage=source_stage,
        input_kg=input_kg,
        issued_by=user,
        notes=notes,
    )

    StockMovement.objects.create(
        stock=locked_stock,
        movement_type="packaging_issue",
        from_stage=source_stage,
        to_stage=None,
        quantity=input_kg,
        reference=f"Packaging #{run.pk}",
        notes=notes,
        created_by=user,
    )

    return run

# recieve the packaged coffee
@transaction.atomic
def complete_packaging(
    *,
    packaging_run,
    packs_produced,
    user=None,
    notes="",
):
    packs_produced = int(packs_produced)

    if packs_produced <= 0:
        raise ValueError(
            "At least one pack must be produced."
        )

    run = (
        PackagingRun.objects
        .select_for_update()
        .select_related("product", "stock")
        .get(pk=packaging_run.pk)
    )

    if run.status != "open":
        raise ValueError(
            "This packaging run has already been completed."
        )

    coffee_used_kg = (
        run.product.kg_per_pack
        * packs_produced
    )

    if coffee_used_kg > run.input_kg:
        raise ValueError(
            f"{packs_produced} packs require "
            f"{coffee_used_kg} kg, but only "
            f"{run.input_kg} kg was issued."
        )

    loss_kg = (
        run.input_kg
        - coffee_used_kg
    )

    run.packs_produced = packs_produced
    run.coffee_used_kg = coffee_used_kg
    run.loss_kg = loss_kg
    run.status = "completed"
    run.completed_by = user
    run.completed_at = timezone.now()

    if notes:
        run.notes = notes

    run.save(
        update_fields=[
            "packs_produced",
            "coffee_used_kg",
            "loss_kg",
            "status",
            "completed_by",
            "completed_at",
            "notes",
        ]
    )

    if loss_kg > ZERO:
        StockMovement.objects.create(
            stock=run.stock,
            movement_type="loss",
            from_stage=None,
            to_stage=None,
            quantity=loss_kg,
            reference=f"Packaging loss #{run.pk}",
            notes=notes,
            created_by=user,
        )

    PackagedInventory.objects.get_or_create(
        product=run.product,
    )

    return run


# RELEASE TO SALESPERSON

@transaction.atomic
def release_packs(
    *,
    product,
    packs_out,
    released_to,
    user=None,
    notes="",
):
    packs_out = int(packs_out)

    if packs_out <= 0:
        raise ValueError(
            "Must release at least one pack."
        )

    try:
        inventory = (
            PackagedInventory.objects
            .select_for_update()
            .get(product=product)
        )
    except PackagedInventory.DoesNotExist:
        raise ValueError(
            f"No packaged inventory exists for {product}."
        )

    available = inventory.available

    if packs_out > available:
        raise ValueError(
            f"Only {available} packs of "
            f"{product} are available."
        )

    return PackRelease.objects.create(
        product=product,
        released_to=released_to,
        packs_out=packs_out,
        created_by=user,
        notes=notes,
    )

# RETURN FROM SALESPERSON

@transaction.atomic
def return_packs(
    *,
    release,
    packs_returned,
    reason="",
    user=None,
):
    packs_returned = int(packs_returned)

    if packs_returned <= 0:
        raise ValueError(
            "Must return at least one pack."
        )

    locked_release = (
        PackRelease.objects
        .select_for_update()
        .get(pk=release.pk)
    )

    returnable = locked_release.packs_returnable

    if packs_returned > returnable:
        raise ValueError(
            f"Only {returnable} packs are "
            f"eligible for return on this release."
        )

    returned = PackReturn.objects.create(
        release=locked_release,
        packs_returned=packs_returned,
        reason=reason,  
        received_by=user,
    )

    remaining = locked_release.packs_returnable

    if remaining == 0:
        locked_release.status = "fully_returned"
    else:
        locked_release.status = "partially_returned"

    locked_release.save(
        update_fields=[
            "status",
            "updated_at",
        ]
    )

    return returned

# BULK ROASTED COFFEE SALE


@transaction.atomic
def sell_roasted_sack(
    *,
    stock,
    buyer_name,
    kg_sold,
    price_per_kg,
    user=None,
):
    """
    Sell roasted coffee directly in bulk.

    This is separate from packaged coffee sales.
    """

    kg_sold = Decimal(kg_sold)
    price_per_kg = Decimal(price_per_kg)

    if kg_sold <= 0:
        raise ValueError(
            "Quantity sold must be greater than zero."
        )

    if price_per_kg < 0:
        raise ValueError(
            "Price per kg cannot be negative."
        )

    locked_stock = (
        CoffeeStock.objects
        .select_for_update()
        .get(pk=stock.pk)
    )

    available = get_stage_inventory(
    locked_stock,
    StockStage.ROASTED,
)

    if kg_sold > available:
        raise ValueError(
            f"Only {available} kg roasted coffee "
            f"is available."
        )

    sale = RoastedSackSale.objects.create(
        stock=locked_stock,
        buyer_name=buyer_name,
        kg_sold=kg_sold,
        price_per_kg=price_per_kg,
        created_by=user,
    )

    StockMovement.objects.create(
    stock=locked_stock,
    movement_type="dispatch",
    from_stage=StockStage.ROASTED,
    to_stage=None,
    quantity=kg_sold,
    reference=f"Roasted bulk sale: {buyer_name}",
    notes="Direct roasted coffee sale.",
    created_by=user,
)

    return sale
