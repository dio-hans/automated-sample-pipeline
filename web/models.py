from django.core.exceptions import ValidationError
from django.db.models.signals import post_save
from django.db import models
from django.dispatch import receiver
from decimal import Decimal
from django.utils import timezone

import uuid
from django.db import models
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db.models import Sum
from django.contrib.auth.models import AbstractUser



# --- 1. COMPANY DETAILS ---
ZERO = Decimal("0.00")

PAYMENT_METHOD_CHOICES = (
        ("cash", "Cash"),
        ("mobile_money", "Mobile Money"),
        ("bank", "Bank Transfer"),
        ("other", "Other"),
    )

STATUS_CHOICES = (
    ("released", "Released"),
    ("partially_returned", "Partially Returned"),
    ("fully_returned", "Fully Returned"),
    ("settled", "Paid / Settled"),
)

class Coffee_type(models.TextChoices):
    ARABICA = 'arabica', 'Arabica'
    ROBUSTA = 'robusta', 'Robusta'


class Company(models.Model):
    ARRANGEMENT_CHOICES = [
    ("unassigned", "Unassigned"),
    ("consignment", "Consignment"),
    ("wholesale", "Wholesale"),
]

    arrangement = models.CharField(
        max_length=20,
        choices=ARRANGEMENT_CHOICES,
        default="wholesale",
    )
    name = models.CharField(max_length=250, unique=True)
    country = models.CharField(max_length=250, unique=False)
    city = models.CharField(max_length=100)
    contact_person = models.CharField(max_length=100, null=True, blank=True )
    email = models.EmailField(null=True, blank=True)
    phone_number = models.CharField(max_length=20, null=True, blank=True)
    address = models.TextField()
    is_acquired_client = models.BooleanField(default=True)
    account_holder = models.OneToOneField(
        'AccountHolder',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='company_profile'
    )
    pipeline_stage = models.CharField(
        max_length=50, 
        choices=[
            ('new_lead', 'New Lead'),
            ('sample_sent', 'Sample Sent'),
            ('sample_received', 'Sample Received'),
            ('followup', 'Follow-up'),
            ('negotiation', 'Negotiation'),
            ('contract_signed', 'Contract Signed'),
            ('recurring_supply', 'Recurring Supply'),
            ('lost', 'Lost'),
        ],
        default='new_lead'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


@receiver(post_save, sender=Company)
def ensure_company_has_account_holder(sender, instance, created, **kwargs):
    """Automatically creates an AccountHolder ledger whenever a Company is created."""
    if created or not instance.account_holder:
        account, _ = AccountHolder.objects.get_or_create(
            name=instance.name,
            defaults={
                "account_type": "customer",
                "is_active": True,
                "notes": f"Automated ledger account for company: {instance.name}"
            }
        )
        Company.objects.filter(pk=instance.pk).update(account_holder=account)


class CompanyBranch(models.Model):
    company = models.ForeignKey(
        Company, 
        on_delete=models.CASCADE, 
        related_name="branches"
    )
    branch_name = models.CharField(
        max_length=150, 
        help_text="e.g. Oasis Mall Branch, Village Mall Bugolobi, Lugogo Branch"
    )
    address = models.CharField(max_length=255, blank=True)
    contact_person = models.CharField(max_length=100, blank=True)
    phone_number = models.CharField(max_length=30, blank=True)
    is_active = models.BooleanField(default=True)

    def get_stock_level(self, product, stock_location=None):
        """
        Computes exact current stock level from immutable ledger history.
        If stock_location is 'shelf', gets shelf stock.
        If stock_location is 'backroom', gets backroom stock.
        If None, returns total stock at branch.
        """
        qs = BranchStockLedger.objects.filter(branch=self, product=product)
        if stock_location:
            qs = qs.filter(stock_location=stock_location)
        
        result = qs.aggregate(total=models.Sum('quantity'))['total']
        return result or 0

    def __str__(self):
        return f"{self.company.name} - {self.branch_name}"


class BranchStockLedger(models.Model):
    LOCATION_CHOICES = (
        ("shelf", "Active Display Shelf"),
        ("backroom", "Backroom Warehouse"),
    )

    TRANSACTION_TYPES = (
        ("delivery", "Stock Delivered from Nonda Main Warehouse"),
        ("restock_shelf", "Moved from Backroom to Display Shelf"),
        ("audit_sale", "Confirmed Sold via Audit"),
        ("shrinkage", "Damaged / Expired / Missing Stock"),
        ("return", "Returned to Nonda Central Warehouse"),
        ('opening_balance', 'Verified historical opening balance'),
    )

    branch = models.ForeignKey(
        CompanyBranch, 
        on_delete=models.CASCADE, 
        related_name="stock_ledger_entries"
    )
    product = models.ForeignKey('PackagedProduct', on_delete=models.PROTECT)
    stock_location = models.CharField(max_length=20, choices=LOCATION_CHOICES, default="shelf")
    transaction_type = models.CharField(max_length=30, choices=TRANSACTION_TYPES)
    
    # Positive for additions (deliveries), negative for deductions (sales/shrinkage)
    quantity = models.IntegerField(help_text="+ Quantity added, - Quantity removed")
    
    # Reference to relevant audit or release doc
    audit = models.ForeignKey('StockAudit', on_delete=models.SET_NULL, null=True, blank=True)
    release = models.ForeignKey('PackRelease', on_delete=models.SET_NULL, null=True, blank=True)
    
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    def __str__(self):
        return f"{self.branch} | {self.product} | {self.transaction_type}: {self.quantity}"


class ConsignmentInventory(models.Model):
    """
    Tracks real-time stock sitting at a specific branch on consignment.
    Mapped per Branch (not just Company) to support multi-branch supermarket chains.
    """
    branch = models.ForeignKey(
        CompanyBranch, 
        on_delete=models.CASCADE, 
        related_name="consignment_inventories",
        null=True,
        blank=True,
    )
    product = models.ForeignKey(
        'PackagedProduct', 
        on_delete=models.PROTECT, 
        related_name="consignment_inventories"
    )
    current_shelf_quantity = models.PositiveIntegerField(
        default=0,
        help_text="Units sitting on active retail shelf display."
    )
    current_backroom_quantity = models.PositiveIntegerField(
        default=0,
        help_text="Units sitting in branch store room."
    )
    last_audited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("branch", "product")
        verbose_name_plural = "Consignment Inventories"

    @property
    def total_consignment_stock(self):
        return self.current_shelf_quantity + self.current_backroom_quantity

    def __str__(self):
        return f"{self.branch} - {self.product}: {self.total_consignment_stock} units on site"


class StockAudit(models.Model):
    STATUS_CHOICES = (
    ('legacy', 'Legacy — reconciliation required'),
    ('pending_approval', 'Pending Approval'),
    ('approved', 'Approved'),
    ('rejected', 'Rejected'),
)
    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="audits",
    )
    branch = models.ForeignKey(
        "CompanyBranch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audits",
    )

    status = models.CharField(
    max_length=24, choices=STATUS_CHOICES,
    default='legacy', db_index=True,
)
    audited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
    )

    approved_by = models.ForeignKey(
    settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
    null=True, blank=True, related_name='consignment_audits_approved',
)
    approved_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
    settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
    null=True, blank=True, related_name='consignment_audits_reviewed',
)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default='')
    audit_date = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["branch"],
                condition=models.Q(
                    branch__isnull=False,
                    status="pending_approval",
                ),
                name="consignment_one_pending_audit_per_branch",
            ),
        ]

    def __str__(self):
        target = self.branch or self.company
        return f"Audit for {target} on {self.audit_date.strftime('%Y-%m-%d')}"



class StockAuditItem(models.Model):
    """
    Itemized audit line comparing expected ledger levels against physical counts
    across shelf and backroom locations.
    """
    audit = models.ForeignKey(StockAudit, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey('PackagedProduct', on_delete=models.PROTECT)
    
    # Detailed Expected Counts
    expected_shelf = models.PositiveIntegerField(default=0)
    expected_backroom = models.PositiveIntegerField(default=0)

    # Detailed Actual Physical Counts (Entered by Auditor)
    actual_shelf = models.PositiveIntegerField(default=0)
    actual_backroom = models.PositiveIntegerField(default=0)

    # Reconciled Quantities
    quantity_sold = models.PositiveIntegerField(
        default=0,
        help_text="Calculated units sold: (Expected Total - Actual Total - Shrinkage)"
    )
    shrinkage_quantity = models.PositiveIntegerField(
        default=0,
        help_text="Damaged, expired, or missing stock identified during audit"
    )

    selling_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    calculated_amount_due = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    shrinkage_shelf = models.PositiveIntegerField(default=0)
    shrinkage_backroom = models.PositiveIntegerField(default=0)

    @property
    def expected_total(self):
        return self.expected_shelf + self.expected_backroom

    @property
    def actual_total(self):
        return self.actual_shelf + self.actual_backroom

    def save(self, *args, **kwargs):
        if self.pk:
            original = type(self).objects.only("audit_id").get(pk=self.pk)

            if StockAudit.objects.filter(
                pk=original.audit_id,
                status="approved",
            ).exists():
                raise ValidationError(
                    "Approved audit items cannot be changed."
                )

        if self.audit_id and StockAudit.objects.filter(
            pk=self.audit_id,
            status="approved",
        ).exists():
            raise ValidationError(
                "Cannot add or move an item into an approved audit."
    )
        # Automatically calculate quantity sold and billable debt
        net_unaccounted = self.expected_total - self.actual_total
        
        if net_unaccounted > self.shrinkage_quantity:
            self.quantity_sold = net_unaccounted - self.shrinkage_quantity
        else:
            self.quantity_sold = 0  # Prevents negative values on over-stock anomalies

        self.calculated_amount_due = self.quantity_sold * self.selling_price
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.audit.branch} | {self.product}: {self.quantity_sold} Sold"


class ConsignmentAuditAllocation(models.Model):
    """Historical FIFO link: approved audit sale -> branch-specific stock release."""
    audit_item = models.ForeignKey(
        'StockAuditItem', on_delete=models.PROTECT,
        related_name='consignment_allocations',
    )
    release = models.ForeignKey(
        'PackRelease', on_delete=models.PROTECT,
        related_name='consignment_audit_allocations',
    )
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['audit_item', 'release'],
                name='consignment_unique_audit_release',
            ),
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0),
                name='consignment_alloc_qty_positive',
            ),
        ]

    @property
    def amount(self):
        return Decimal(self.quantity) * self.unit_price


class ConsignmentInvoice(models.Model):
    """Exactly one invoice per approved branch audit (not a payment receipt)."""
    audit = models.OneToOneField(
        'StockAudit', on_delete=models.PROTECT,
        related_name='invoice',
    )
    total_amount = models.DecimalField(max_digits=14, decimal_places=2)
    issued_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ['-issued_at']

    @property
    def number(self):
        return f'CN-{self.pk:06d}'

    def __str__(self):
        return f'{self.number} · UGX {self.total_amount:,.0f}'

# --- 2. INVENTORY & STOCK ---

class CoffeeVariety(models.Model):
    name = models.CharField(max_length=150)

    default_coffee_type = models.CharField(
        max_length=20,
        choices=Coffee_type.choices
    )
    default_grade = models.CharField(max_length=50, blank=True)
    default_source = models.CharField(max_length=250, blank=True)
    default_process = models.CharField(max_length=50, blank=True)
    default_foreign_smell = models.CharField(
        max_length=50,
        default="None",
        blank=True
    )

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name




class StockStage(models.TextChoices):
        GREEN = "green_received", "Green Coffee"
        ROASTED = "roasted", "Roasted Coffee"
        GROUND = "ground", "Ground Coffee"
        QUAKERS = "quakers", "Quakers"

class FermentationType(models.TextChoices):
    AEROBIC = "aerobic_fermentation", "Aerobic Fermentation"
    ANAEROBIC = "anaerobic_fermentation", "Anaerobic Fermentation"    
    NATURAL = "natural", "Natural"
    OTHER = "other", "Other"

    
class CoffeeStock(models.Model):

    batch_number = models.CharField(
        max_length=50,
        unique=True,
        blank=True,
    )

    variety = models.ForeignKey(
        CoffeeVariety,
        on_delete=models.PROTECT,
        related_name="stock_batches",
    )

    coffee_type = models.CharField(
        max_length=20,
        choices=Coffee_type.choices,
    )

    

    received_date = models.DateField(
        null=True,
        blank=True,
    )

    supplier = models.CharField(
        max_length=250,
        blank=True,
    )

    source = models.CharField(
        max_length=250,
        blank=True,
    )

    grade = models.CharField(
        max_length=50,
        blank=True,
    )

    moisture_content = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
    )

    process = models.CharField(
        max_length=50,
        blank=True,
    )

    season_of_harvest = models.CharField(
        max_length=100,
        blank=True,
    )

    quantity_sorted_out = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    foreign_smell = models.CharField(
        max_length=50,
        blank=True,
    )

    foreign_matter = models.CharField(
        max_length=50,
        blank=True,
    )

    prints = models.CharField(
        max_length=50,
        blank=True,
    )

    physical_damages = models.CharField(
        max_length=50,
        blank=True,
    )

    fermentation_type = models.CharField(
        max_length=50,
        choices=FermentationType.choices,
        default=FermentationType.AEROBIC,
        blank=True
    )

    defects = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    quantity_after_sorting = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    checked_by = models.CharField(
        max_length=150,
        blank=True,
    )

    verified_by = models.CharField(
        max_length=250,
        blank=True,
    )

    delivered_by = models.CharField(
        max_length=150,
        blank=True,
    )

    car_number = models.CharField(
        max_length=50,
        blank=True,
    )

    received_by = models.CharField(
        max_length=150,
        blank=True,
    )

    reorder_level = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=50,
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        auto_now=True,
    )

    # --------------------------------------------------
    # INVENTORY CALCULATIONS
    # --------------------------------------------------

    @property
    def quantity_received(self):
        return (
            self.movements
            .filter(movement_type="receipt")
            .aggregate(total=Sum("quantity"))["total"]
            or Decimal("0.00")
        )

    @property
    def variety_name(self):
        return self.variety.name

    def stage_quantity(self, stage):
        cached = self.__dict__.get("_stage_quantity_cache")

        if cached is not None and stage in cached:
            return cached[stage]

        incoming = (
            self.movements
            .filter(to_stage=stage)
            .aggregate(total=Sum("quantity"))["total"]
            or Decimal("0.00")
        )

        outgoing = (
            self.movements
            .filter(from_stage=stage)
            .aggregate(total=Sum("quantity"))["total"]
            or Decimal("0.00")
        )

        return incoming - outgoing


    @property
    def quantity_available(self):
        if "_quantity_available_cache" in self.__dict__:
            return self.__dict__["_quantity_available_cache"]

        incoming = (
            self.movements
            .exclude(to_stage=None)
            .aggregate(total=Sum("quantity"))["total"]
            or Decimal("0.00")
        )

        outgoing = (
            self.movements
            .exclude(from_stage=None)
            .aggregate(total=Sum("quantity"))["total"]
            or Decimal("0.00")
        )

        return incoming - outgoing

    @property
    def quantity_green(self):
        return self.stage_quantity(
            StockStage.GREEN
        )

    @property
    def quantity_roasted(self):
        return self.stage_quantity(
            StockStage.ROASTED
        )

    @property
    def quantity_ground(self):
        return self.stage_quantity(
            StockStage.GROUND
        )

    @property
    def quantity_quakers(self):
        return self.stage_quantity(
            StockStage.QUAKERS
        )

    @property
    def quantity_available(self):
        """
        Total kg currently inside the kg-based inventory.

        This intentionally excludes packaged coffee because
        packaged coffee is tracked in PACKS.
        """

        return (
            self.quantity_green
            + self.quantity_roasted
            + self.quantity_ground
            + self.quantity_quakers
        )

    @property
    def is_low_stock(self):
        return (
            0 < self.quantity_available <= self.reorder_level
        )

    def __str__(self):
        return f"{self.batch_number} - {self.variety.name}"


class StockMovement(models.Model):

    MOVEMENT_TYPES = (
    ("receipt", "Stock Received"),
    ("sample", "Sample Taken"),

    ("roast_issue", "Issued for Roasting"),
    ("roast_return", "Roasted Coffee Received"),

    ("sort_input", "Issued for Sorting"),
    ("sort_good_output", "Good Coffee Received"),
    ("quaker_output", "Quakers Received"),

    ("grind_input", "Issued for Grinding"),
    ("grind_return", "Ground Coffee Received"),

    ("packaging_issue", "Issued for Packaging"),

    ("dispatch", "Dispatched"),
    ("loss", "Processing Loss"),
    ("adjustment", "Inventory Adjustment"),
)
    stock = models.ForeignKey(
        CoffeeStock,
        on_delete=models.PROTECT,
        related_name="movements",
    )

    movement_type = models.CharField(
        max_length=30,
        choices=MOVEMENT_TYPES,
    )

    from_stage = models.CharField(
        max_length=30,
        choices=StockStage.choices,
        null=True,
        blank=True,
    )

    to_stage = models.CharField(
        max_length=30,
        choices=StockStage.choices,
        null=True,
        blank=True,
    )

    quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
    )

    reference = models.CharField(
        max_length=100,
        blank=True,
    )

    notes = models.TextField(
        blank=True,
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stock_movements",
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return (
            f"{self.stock.batch_number} - "
            f"{self.get_movement_type_display()} - "
            f"{self.quantity} kg"
        )

class ProcessingRun(models.Model):

    PROCESS_TYPES = (
        ("roasting", "Roasting"),
        ("sorting", "Sorting"),
        ("grinding", "Grinding"),
    )

    STATUS_CHOICES = (
        ("open", "In Progress"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
    )

    stock = models.ForeignKey(
        CoffeeStock,
        on_delete=models.PROTECT,
        related_name="processing_runs",
    )

    process_type = models.CharField(
        max_length=20,
        choices=PROCESS_TYPES,
    )

    input_stage = models.CharField(
        max_length=30,
        choices=StockStage.choices,
    )

    output_stage = models.CharField(
        max_length=30,
        choices=StockStage.choices,
        null=True,
        blank=True,
    )

    input_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
    )

    output_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    secondary_output_stage = models.CharField(
        max_length=30,
        choices=StockStage.choices,
        null=True,
        blank=True,
    )

    output_stock = models.ForeignKey(
    CoffeeStock,
    on_delete=models.PROTECT,
    null=True,
    blank=True,
    related_name="processing_outputs",
)

    secondary_output_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )

    loss_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="open",
    )

    issued_at = models.DateTimeField(
        auto_now_add=True,
    )

    completed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="processing_runs_issued",
    )

    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="processing_runs_completed",
    )

    notes = models.TextField(
        blank=True,
    )

    class Meta:
        ordering = ["-issued_at"]

    def __str__(self):
        return (
            f"{self.stock.batch_number} - "
            f"{self.get_process_type_display()} - "
            f"{self.input_quantity} kg"
        )

    @property
    def accounted_quantity(self):
        return (
            (self.output_quantity or Decimal("0.00"))
            + self.secondary_output_quantity
            + self.loss_quantity
        )

    @property
    def is_accounted_for(self):
        return self.accounted_quantity == self.input_quantity
# --- 3. SAMPLES & CRM ---

delivery_status_choices = [
    ('in_transit', 'In Transit'),
    ('delivered', 'Delivered'),
    ('failed', 'Failed')
]

class Sample(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    company = models.ForeignKey(Company, on_delete=models.CASCADE)
    coffee_stock = models.ForeignKey(CoffeeStock, on_delete=models.RESTRICT)
    sample_weight = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    date_sent = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    delivery_status = models.CharField(
        max_length=30,
        choices=delivery_status_choices,
        default='in_transit'
    )
    courier_name = models.CharField(max_length=50, default='DHL')
    tracking_number = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.company.name} - {self.coffee_stock.variety.name} - {self.sample_weight}kg"


class Followup(models.Model):
    sample = models.OneToOneField(Sample, on_delete=models.CASCADE)
    dispatch_alert_sent_at = models.DateTimeField(null=True, blank=True)
    day_3_guide_sent_at = models.DateTimeField(null=True, blank=True)
    day_7_contract_sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_converted_to_contract = models.BooleanField(default=False)

    def __str__(self):
        return f"Followup for Sample ID: {self.sample.id}"


class SampleFeedback(models.Model):
    sample = models.OneToOneField(Sample, on_delete=models.CASCADE)
    comments = models.TextField()
    rating = models.PositiveSmallIntegerField()
    interested_in_contract = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Feedback for Sample ID: {self.sample.id} - Rating: {self.rating}"


contract_signing_status_choices = [
    ('pending', 'Pending'),
    ('signed', 'Signed'),
    ('declined', 'Declined')
]

class Contract(models.Model):
    id = models.UUIDField(primary_key=True, editable=False, default=uuid.uuid4)
    company = models.ForeignKey(Company, on_delete=models.CASCADE)
    sample = models.ForeignKey(Sample, on_delete=models.SET_NULL, null=True)
    volume_per_cycle_kg = models.DecimalField(max_digits=8, decimal_places=2)
    price_per_kg = models.DecimalField(max_digits=8, decimal_places=2)
    delivery_frequency = models.CharField(
        max_length=20, 
        choices=[
            ('daily', 'Daily'),
            ('weekly', 'Weekly'),
            ('monthly', 'Monthly'),  # Fixed spelling
        ]
    )     
    status = models.CharField(
        max_length=20,
        choices=contract_signing_status_choices,
        default='pending'
    )
    signed_name = models.CharField(max_length=150, blank=True)
    signed_at = models.DateTimeField(null=True, blank=True)
    next_delivery_date = models.DateField(null=True, blank=True)

    def __str__(self):
        return f"Contract for {self.company.name} - {self.volume_per_cycle_kg}kg"


class SupplyFulfillment(models.Model):
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE)
    coffee_stock = models.ForeignKey(CoffeeStock, on_delete=models.RESTRICT)
    volume_shipped_kg = models.DecimalField(max_digits=8, decimal_places=2)
    shipped_date = models.DateField(auto_now_add=True)
    invoice_number = models.CharField(max_length=50, unique=True)

    def __str__(self):
        return f"Supply Fulfillment for Contract ID: {self.contract.id} - {self.volume_shipped_kg}kg"


# --- 4. AUTHENTICATION & AUDITING ---

class User(AbstractUser):
    class Role(models.TextChoices):
        ADMIN = 'ADMIN', 'System Admin'
        SALES = 'SALES', 'Sales Attendant'
        MANAGER = 'MANAGER', 'Store Manager'
        CASHIER = 'CASHIER', 'Cashier'
        ACCOUNTS = 'ACCOUNTS', 'Accounts (Legacy)'
        PRODUCTION = 'PRODUCTION', 'Production Manager'
        EXPENSES = 'EXPENSES', 'Staff Accountant'

    role = models.CharField(
        max_length=10,
        choices=Role.choices,
        default=Role.SALES,
        db_index=True
    )
    contact = models.CharField(
        max_length=20, 
        unique=True, 
        blank=True, 
        null=True,
        help_text="Phone contact format: +256700000000"
    )
    employee_id = models.CharField(
        max_length=30, 
        unique=True, 
        blank=True, 
        null=True,
        help_text="Unique tracking code"
    )

    def __str__(self):
        return f"{self.username} - {self.get_role_display()}"

    @property
    def is_admin(self):
        return self.role == self.Role.ADMIN or self.is_superuser

    @property
    def is_manager(self):
        return self.role == self.Role.MANAGER

    @property
    def is_sales(self):
        return self.role == self.Role.SALES

    @property
    def is_cashier(self):
        return self.role in {self.Role.CASHIER, self.Role.ACCOUNTS}

    @property
    def is_accounts(self):
        return self.role == self.Role.ACCOUNTS


class AuditLog(models.Model):
    ACTION_CHOICES = (
        ("create", "Created"),
        ("update", "Updated"),
        ("delete", "Deleted"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    action = models.CharField(
        max_length=20,
        choices=ACTION_CHOICES
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE
    )
    object_id = models.CharField(max_length=100)
    content_object = GenericForeignKey(
        "content_type",
        "object_id"
    )
    changes = models.JSONField(
        default=dict,
        blank=True
    )
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self):
        username = self.user.username if self.user else "System"
        return f"{username} - {self.action} - {self.content_type.model} - {self.timestamp}"

"""
Packaged Inventory Models â€” Nonda Commodities

This module adds the packaged-product layer on top of the existing
green â†’ roasted kg-based ledger. The flow is:

    Green beans (kg)
        â†“ roast
    Roasted beans (kg)
        â†“ grind (optional)
    Ground coffee (kg)          Roasted beans (kg)
        â†“ package                   â†“ package
    Packaged ground (packs)    Packaged beans (packs)
        â†“                            â†“
         Released to sales â† â†’ Returns

A PackagingRun converts roasted (or ground) kg into packs.
A PackRelease sends packs to a salesperson.
A PackReturn records packs coming back.

Add these to your models.py (or import from here).
"""

# 1. BLEND  (kitiko & mulondo, nyanja, tendo, ntanda31, + future)
class Blend(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

# 2. PACK SIZE  (50g, 250g, 500g, 1kg, sachet)
class PackSize(models.Model):
    GRAM_CHOICES = [
        (50, "50g"),
        (250, "250g"),
        (500, "500g"),
        (1000, "1kg"),
        (10, "Sachet (10g)"),  # sachets are beans-only, small
    ]
    grams = models.PositiveIntegerField(choices=GRAM_CHOICES)
    label = models.CharField(max_length=30)  # "50g", "250g", etc.
    is_sachet = models.BooleanField(default=False)  # sachets = beans only
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["grams"]
        constraints = [
        models.UniqueConstraint(
            fields=("grams", "is_sachet"),
            name="unique_pack_size_type",
        ),
    ]

    def __str__(self):
        return self.label

    def save(self, *args, **kwargs):
        if self.grams == 15:
            self.is_sachet = True
        super().save(*args, **kwargs)


# 3. PRODUCT FORM  (beans vs ground)
class ProductForm(models.TextChoices):
    BEANS = "beans", "Beans"
    GROUND = "ground", "Ground"


# 4. PACKAGED PRODUCT  (blend Ã— pack_size Ã— form)
#    This is the sellaxble SKU.
class PackagedProduct(models.Model):

    blend = models.ForeignKey(
        Blend,
        on_delete=models.PROTECT,
        related_name="products",
    )

    pack_size = models.ForeignKey(
        PackSize,
        on_delete=models.PROTECT,
        related_name="products",
    )

    form = models.CharField(
        max_length=10,
        choices=ProductForm.choices,
    )

    is_spiced_blend = models.BooleanField(
        default=False,
        help_text="Check if this blend includes secret spices or additives that increase final output weight."
    )

    kg_per_pack = models.DecimalField(
        max_digits=8,
        decimal_places=4,
        default=0,
    )

    is_active = models.BooleanField(
        default=True,
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    selling_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )

    def clean(self):
        # Allow sachets and any other pack size to be either beans or ground freely
        pass

    def save(self, *args, **kwargs):
        self.full_clean()
        self.kg_per_pack = (
            Decimal(self.pack_size.grams)
            / Decimal("1000")
        )
        super().save(*args, **kwargs)

    
    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("blend", "pack_size", "form"),
                name="unique_packaged_product",
            )
        ]

        ordering = [
            "blend__name",
            "pack_size__grams",
            "form",
        ]

    def save(self, *args, **kwargs):
        self.full_clean()

        self.kg_per_pack = (
            Decimal(self.pack_size.grams)
            / Decimal("1000")
        )

        super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"{self.blend.name} "
            f"{self.pack_size.label} "
            f"({self.form})"
        )


class StockRequest(models.Model):
    DESTINATION_CHOICES = (
        ("company", "Company / Supermarket"),
        ("agent_float", "Sales Agent Stock / Float"),
        ("direct_restaurant", "Direct Restaurant / Café Sale"),
        ("event_display", "Event / Exhibition"),
    )

    PURPOSE_CHOICES = (
        ("sale", "For Sale"),
        ("display", "Display"),
        ("sampling", "Sampling"),
        ("event", "Event"),
        ("field_agent", "Field Agent Stock"),
        ("other", "Other"),
    )

    STATUS_CHOICES = (
        ("pending", "Pending"),
        ("partially_fulfilled", "Partially Fulfilled"),
        ("fulfilled", "Fulfilled"),
        ("cancelled", "Cancelled"),
    )

    request_number = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="stock_requests",
    )

    account_holder = models.ForeignKey(
        'AccountHolder', 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name="stock_requests",
        help_text="The individual/account responsible for taking and paying for this stock."
    )
    destination_type = models.CharField(
        max_length=30, 
        choices=DESTINATION_CHOICES, 
        default="agent_float"
    )

    branch = models.ForeignKey(
    "CompanyBranch",
    on_delete=models.PROTECT,
    null=True,
    blank=True,
    related_name="stock_requests",
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stock_requests",
    )
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES, default="sale")
    status = models.CharField(max_length=25, choices=STATUS_CHOICES, default="pending")
    notes = models.TextField(blank=True)
    requested_at = models.DateTimeField(auto_now_add=True)
    fulfilled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-requested_at"]

    def __str__(self):
        return f"Request {str(self.request_number)[:8]} — {self.requested_by}"

    @property
    def short_number(self):
        return str(self.request_number).split("-")[0].upper()

    @property
    def is_fully_issued(self):
        items = list(self.items.all())
        bulk_items = list(self.bulk_items.all())
        return (
            bool(items or bulk_items)
            and all(item.outstanding_quantity == 0 for item in items)
            and all(item.outstanding_quantity == 0 for item in bulk_items)
        )


# 5. PACKAGING RUN
class PackagingRun(models.Model):

    STATUS_CHOICES = (
        ("open", "In Progress"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
    )

    stock = models.ForeignKey(
        CoffeeStock,
        on_delete=models.PROTECT,
        related_name="packaging_runs",
    )

    product = models.ForeignKey(
        PackagedProduct,
        on_delete=models.PROTECT,
        related_name="packaging_runs",
        null=True,
        blank=True,
    )

    source_stage = models.CharField(
        max_length=30,
        choices=(
            (StockStage.ROASTED, "Roasted Coffee"),
            (StockStage.GROUND, "Ground Coffee"),
        ),
    )

    # KG issued to the packing operation
    input_kg = models.DecimalField(
        max_digits=10,
        decimal_places=2,
    )

    # Actual number of packs received back
    packs_produced = models.PositiveIntegerField(
        null=True,
        blank=True,
    )

    # Actual coffee represented by those packs
    coffee_used_kg = models.DecimalField(
        max_digits=10,
        decimal_places=4,
        
    )

    selling_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )

    # Difference between input and coffee in completed packs
    loss_kg = models.DecimalField(
        decimal_places=2,
        max_digits=12,
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="open",
    )

    issued_at = models.DateTimeField(
        auto_now_add=True,
    )

    completed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="packaging_runs_issued",
    )

    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="packaging_runs_completed",
    )

    notes = models.TextField(
        blank=True,
    )

    class Meta:
        ordering = ["-issued_at"]

    def __str__(self):
        product_label = str(self.product) if self.product_id else "outputs pending"
        return f"Packaging run #{self.pk} — {self.input_kg} kg — {product_label}"

    @property
    def accounted_kg(self):
        return (
            self.coffee_used_kg
            + self.loss_kg
        )

    @property
    def is_accounted_for(self):
        return (
            self.status == "completed"
            and self.accounted_kg == self.input_kg
        )

    @property
    def expected_packs(self):
        if not self.product_id:
            return 0

        if not self.product.kg_per_pack:
            return 0

        return int(
            self.input_kg /
            self.product.kg_per_pack
        )

    
    @property
    def packs_produced(self):
        return self.outputs.aggregate(
            total=Sum("packs_produced")
        )["total"] or 0


        # New runs: count only output rows for this exact sellable product.
        output_total = (
            PackagingRunOutput.objects
            .filter(product=self.product, run__status="completed")
            .aggregate(total=Sum("packs_produced"))["total"]
            or 0
        )

        # Legacy runs: no output rows, one product on the parent run.
        legacy_total = (
            self.product.packaging_runs
            .filter(status="completed", outputs__isnull=True)
            .aggregate(total=Sum("packs_produced"))["total"]
            or 0
        )
        return output_total + legacy_total

class PackagingRunInput(models.Model):
    """Coffee taken from one source batch for a packaging run."""
    run = models.ForeignKey(
        PackagingRun,
        on_delete=models.PROTECT,
        related_name="inputs",
    )
    stock = models.ForeignKey(
        CoffeeStock,
        on_delete=models.PROTECT,
        related_name="packaging_run_inputs",
    )
    input_kg = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(input_kg__gt=0),
                name="packrun_input_kg_gt0",
            ),
        ]

    def __str__(self):
        return f"Packaging run #{self.run_id}: {self.input_kg} kg from {self.stock}"


class PackagingRunOutput(models.Model):
    """A finished product/pack-size quantity produced by a packaging run."""
    run = models.ForeignKey(
        PackagingRun,
        on_delete=models.PROTECT,
        related_name="outputs",
    )
    product = models.ForeignKey(
        PackagedProduct,
        on_delete=models.PROTECT,
        related_name="packaging_outputs",
    )
    packs_produced = models.PositiveIntegerField()

    class Meta:
        ordering = ["product__pack_size__grams", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(packs_produced__gt=0),
                name="packrun_output_gt0",
            ),
                models.UniqueConstraint(
                fields=["run", "product"],
                name="uniq_packrun_product",
            ),
        ]

    @property
    def coffee_used_kg(self):
        return self.product.kg_per_pack * self.packs_produced

    def __str__(self):
        return f"Run #{self.run_id}: {self.packs_produced} × {self.product}"

# 6. PACKAGED INVENTORY  (live stock per product)
#    packs_in - packs_released + packs_returned

# THIS model is for stock replenishment.
class PackagedStockReceipt(models.Model):
    """Records packaged stock received from the store."""

    product = models.ForeignKey(
        PackagedProduct,
        on_delete=models.PROTECT,
        related_name="stock_receipts",
    )
    quantity = models.PositiveIntegerField()

    source = models.CharField(
        max_length=30,
        default="store",
    )

    received_by = models.ForeignKey(
        "User",
        on_delete=models.PROTECT,
        related_name="packaged_stock_receipts",
    )
    received_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-received_at", "-pk"]
        verbose_name = "packaged stock receipt"
        verbose_name_plural = "packaged stock receipts"

    def __str__(self):
        return f"{self.quantity} packs of {self.product} received from {self.source}"

    
class PackagedStockAdjustment(models.Model):
    """Auditable correction of the central packaged-pack balance."""

    product = models.ForeignKey(
        PackagedProduct,
        on_delete=models.PROTECT,
        related_name="packaged_stock_adjustments",
    )
    previous_quantity = models.IntegerField()
    counted_quantity = models.PositiveIntegerField()
    quantity_delta = models.IntegerField()
    reason = models.TextField()
    adjusted_by = models.ForeignKey(
        "User",
        on_delete=models.PROTECT,
        related_name="packaged_stock_adjustments",
    )
    adjusted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-adjusted_at", "-pk"]
        verbose_name = "packaged stock adjustment"
        verbose_name_plural = "packaged stock adjustments"

    def __str__(self):
        return (
            f"{self.product}: {self.previous_quantity} → "
            f"{self.counted_quantity} packs"
        )


class PackagedInventory(models.Model):

    product = models.OneToOneField(
        PackagedProduct,
        on_delete=models.PROTECT,
        related_name="inventory",
    )
    

    updated_at = models.DateTimeField(
        auto_now=True,
    )

    class Meta:
        ordering = ["product__blend__name"]

    def __str__(self):
        return f"{self.product}: {self.available} packs available"


    @property
    def packs_received(self):
        if "_packs_received_cache" in self.__dict__:
            return self.__dict__["_packs_received_cache"]

        return self.product.stock_receipts.aggregate(
            total=models.Sum("quantity")
        )["total"] or 0

    @property
    def packs_produced(self):
        if "_packs_produced_cache" in self.__dict__:
            return self.__dict__["_packs_produced_cache"]

        return sum(
            output.packs_produced
            for output in self.product.packaging_outputs.filter(run__status="completed")
        )

    

    @property
    def packs_released(self):
        if "_packs_released_cache" in self.__dict__:
            return self.__dict__["_packs_released_cache"]

        return sum(
            release.packs_out
            for release in self.product.releases.filter(
            is_stock_transfer=False,
            is_historical_import=False,)
        )

    @property
    def packs_returned(self):
        if "_packs_returned_cache" in self.__dict__:
            return self.__dict__["_packs_returned_cache"]

        return sum(
            ret.packs_returned
            for release in self.product.releases.all()
            for ret in release.returns.all()
            if ret.status == 'approved' and ret.condition == 'good'
        )   

    @property
    def packs_adjusted(self):
        if "_packs_adjusted_cache" in self.__dict__:
            return self.__dict__["_packs_adjusted_cache"]
        total = PackagedStockAdjustment.objects.filter(
            product_id=self.product_id
        ).aggregate(total=models.Sum("quantity_delta"))["total"]
        return total or 0

    @property
    def packs_used_internally(self):
        if "_packs_used_internally_cache" in self.__dict__:
            return self.__dict__["_packs_used_internally_cache"]
        total = InternalStockIssueItem.objects.filter(
            packaged_product_id=self.product_id,
            packs__isnull=False,
        ).aggregate(total=models.Sum("packs"))["total"]
        return total or 0

    @property
    def available(self):
        if "_available_cache" in self.__dict__:
            return self.__dict__["_available_cache"]
        return (
            self.packs_produced
            + self.packs_received
            - self.packs_released
            + self.packs_returned
            + self.packs_adjusted
            - self.packs_used_internally
        )

# 7. PACK RELEASE  (store keeper salesperson)
from decimal import Decimal
from django.db import models
from django.conf import settings


class AccountHolder(models.Model):
    TYPE_CHOICES = (
        ("field_agent", "Field Agent"),
        ("salesperson", "Salesperson"),
        ("customer", "Customer"),
        ("walk_in", "Walk-in Customer"),
        ("other", "Other"),
    )

    name = models.CharField(max_length=150)
    phone_number = models.CharField(max_length=30, blank=True)
    account_type = models.CharField(
        max_length=30,
        choices=TYPE_CHOICES,
        default="field_agent",
    )

    system_user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="business_account",
    )

    is_active = models.BooleanField(default=True)
    email = models.EmailField(blank=True, null=True)

    notes = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name
    

from django.db import models
from django.conf import settings
from decimal import Decimal

class EventExecution(models.Model):
    """
    Tracks a specific pop-up event or concert execution.
    """
    STATUS_CHOICES = (
        ('draft', 'Draft / Planning'),
        ('dispatched', 'Stock Dispatched'),
        ('reconciled', 'Reconciled & Closed'),
    )

    name = models.CharField(max_length=200, help_text="e.g., Blankets & Wine September Edition")
    location = models.CharField(max_length=250, blank=True)
    event_date = models.DateField()
    lead_attendant = models.ForeignKey(
        'web.AccountHolder',
        on_delete=models.PROTECT,
        related_name="managed_events"
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    
    # Financial Summaries (Calculated upon reconciliation)
    total_cash_collected = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    total_momo_collected = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    notes = models.TextField(blank=True, default="")
    
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} ({self.event_date})"

    # --- NEW FINANCE-READY PROPERTIES ---
    
    @property
    def total_actual_revenue(self):
        """Total hard cash physically brought back by the attendant."""
        return self.total_cash_collected + self.total_momo_collected

    @property
    def total_expected_revenue(self):
        """Sum of expected sales calculated from individual item logs."""
        return sum(item.expected_revenue for item in self.items.all())

    @property
    def total_event_cogs(self):
        """Sum of the raw cost values of all inventory consumed at the event."""
        return sum(item.total_consumed_cost for item in self.items.all())

    @property
    def gross_profit(self):
        """Actual financial returns generated after accounting for ingredient costs."""
        return self.total_actual_revenue - self.total_event_cogs

    @property
    def revenue_variance(self):
        """
        Calculates cash discrepancies. 
        Negative values mean money went missing. Positive values mean an overage.
        """
        return self.total_actual_revenue - self.total_expected_revenue


class EventItemReconciliation(models.Model):
    """
    Tracks itemization per product issued for the event.
    """
    event = models.ForeignKey(EventExecution, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey('PackagedProduct', on_delete=models.PROTECT)

    # Issued from warehouse
    quantity_issued = models.PositiveIntegerField(default=0)
    
    # NEW FEATURE: Snapshot cost at dispatch time to protect against future price changes
    unit_cost_price = models.DecimalField(
        max_digits=10, 
        decimal_places=2, 
        default=Decimal('0.00'),
        help_text="The raw production/purchase cost per pack for margin calculation"
    )

    # Reconciliation Breakdown
    quantity_sold_retail = models.PositiveIntegerField(default=0, help_text="Packs sold sealed to retail customers")
    unit_sale_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    quantity_brewed = models.PositiveIntegerField(default=0, help_text="Packs opened for cup sales/brewing")
    cups_sold = models.PositiveIntegerField(default=0, help_text="Total cups sold from brewed packs")
    cup_sale_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    quantity_sampled = models.PositiveIntegerField(default=0, help_text="Packs used for free samples / promo")
    quantity_returned = models.PositiveIntegerField(default=0, help_text="Sealed packs returned back to inventory")

    @property
    def expected_revenue(self):
        retail_rev = self.quantity_sold_retail * self.unit_sale_price
        cup_rev = self.cups_sold * self.cup_sale_price
        return retail_rev + cup_rev

    @property
    def total_accounted_packs(self):
        return self.quantity_sold_retail + self.quantity_brewed + self.quantity_sampled + self.quantity_returned

    @property
    def variance(self):
        """Discrepancy between stock taken out vs accounted for"""
        return self.quantity_issued - self.total_accounted_packs

    # --- NEW STRATEGIC COST TRACKING PROPERTIES ---

    @property
    def total_consumed_packs(self):
        """Packs that left the warehouse and were NOT returned."""
        return self.quantity_issued - self.quantity_returned

    @property
    def total_consumed_cost(self):
        """Financial cost value of inventory used up (sold, brewed, sampled, or lost)."""
        return self.total_consumed_packs * self.unit_cost_price


class PackRelease(models.Model):

    product = models.ForeignKey(
        PackagedProduct,
        on_delete=models.PROTECT,
        related_name="releases",
    )

    request_item = models.ForeignKey(
        "StockRequestItem",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="releases",
    )

    released_to = models.ForeignKey(
        AccountHolder,
        on_delete=models.PROTECT,
        related_name="pack_releases",
        null=True,
        blank=True,
    )

    packs_out = models.PositiveIntegerField()

    billable_packs = models.PositiveIntegerField(
    default=0,
    help_text=(
        "Units that have actually become billable. For normal sales this "
        "defaults to packs_out in the property below; for display/consignment "
        "this is increased by supermarket audits."
    ),
)


    company = models.ForeignKey(
        'Company',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pack_releases",
    )

    branch = models.ForeignKey(
    'CompanyBranch', on_delete=models.PROTECT,
    null=True, blank=True, related_name='display_releases',
    )

    is_stock_transfer = models.BooleanField(
    default=False,
    db_index=True,
    help_text="True when this release records stock received from another account, not a new central-warehouse issue.",
)

    is_historical_import = models.BooleanField(
    default=False,
    db_index=True,
    help_text="Identifies historical sales imported without affecting current stock."
)
    stock_transfer_item = models.OneToOneField(
    "StockTransferItem",
    on_delete=models.PROTECT,
    null=True,
    blank=True,
    related_name="receipt_release",
)

    selling_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )

    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default="released",
    )

    released_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pack_releases_created",
    )

    notes = models.TextField(blank=True, default="")

    purpose = models.CharField(
        max_length=20, 
        choices=StockRequest.PURPOSE_CHOICES, 
        default="sale"
    )


    @property
    def total_amount_paid(self):
        return sum(
            (
                payment.amount
                for payment in self.payments.all()
            ),
            Decimal("0.00"),
        )

    
    @property
    def packs_transferred_out(self):
        """
        Physical packs transferred away from this release,
        whether to another account or to a supermarket branch.
        """
        from_original_release = sum(
            allocation.quantity
            for allocation in self.stock_transfer_allocations.filter(
                transfer_item__transfer__is_posted=True,
            )
        )

        from_received_transfer = 0

        if self.stock_transfer_item_id:
            from_received_transfer = sum(
                allocation.quantity
                for allocation in StockTransferAllocation.objects.filter(
                    source_transfer_item=self.stock_transfer_item,
                    transfer_item__transfer__is_posted=True,
                )
            )

        return from_original_release + from_received_transfer

    @property
    def packs_returned(self):
        """
        Calculates only the physical units brought back that a manager 
        has officially verified and APPROVED.
        """ 
        return sum(
            ret.packs_returned
            for ret in self.returns.all()
            if ret.status == "approved"
        )

    @property
    def packs_pending_return(self):
        """
        Tracks units currently sitting in the verification queue.
        This temporarily locks the packs so cashiers cannot log them 
        into a duplicate worksheet while waiting for approval.
        """
        return sum(
            ret.packs_returned
            for ret in self.returns.all()
            if ret.status == "pending_approval"
        )

        # Find these properties inside class PackRelease(models.Model) in web/models.py:

    @property
    def packs_sold(self):
        """
        Actual downstream sales are not currently tracked by PackRelease.

        A payment or settlement against this release does NOT mean
        the physical packs were sold by the account holder.
        """
        return 0

    @property
    def packs_outstanding(self):
        """Physical inventory packages still unreturned out in the field."""
        # 🎯 FIX: Changed self.billable_quantity to self.packs_out
        return max(
            self.packs_out - self.packs_returned - self.packs_transferred_out,
            0,
        )


    @property
    def packs_returnable(self):
        """
        Physical packs from this release that can still be returned.

        Return eligibility is independent of payment.

        Released packs
            - approved returns
            - pending return requests
            = currently returnable packs
        """

        approved_returned = sum(
            ret.packs_returned
            for ret in self.returns.all()
            if ret.status == "approved"
        )

        pending_returned = sum(
            ret.packs_returned
            for ret in self.returns.all()
            if ret.status == "pending_approval"
        )

        return max(
            self.packs_out
            - approved_returned
            - pending_returned
            - self.packs_transferred_out,
            0,
        )



    @property
    def transferred_out_value(self):
        """
        Financial value transferred away from this release to any destination
        (another account holder or a supermarket branch). Includes a robust
        proportional fallback if allocation values are zero or missing.
        """
        transfer_filter = {
            "transfer_item__transfer__is_posted": True,
        }
        allocations = list(StockTransferAllocation.objects.filter(source_release=self, **transfer_filter))
        if allocations:
            from_original_release = sum(
                (allocation.allocated_value or Decimal("0.00")) for allocation in allocations
            )
        else:
            from_original_release = Decimal("0.00")

        # Proportional fallback if allocated_value is 0/None but physical packs were transferred out
        if from_original_release == Decimal("0.00") and self.packs_transferred_out > 0 and self.packs_out > 0:
            if self.is_stock_transfer and self.stock_transfer_item_id:
                base_val = Decimal(self.stock_transfer_item.total_value or Decimal("0.00"))
            else:
                base_val = Decimal(self.gross_amount or Decimal("0.00"))
            fraction = Decimal(self.packs_transferred_out) / Decimal(self.packs_out)
            from_original_release = (base_val * fraction).quantize(Decimal("0.01"))

        from_received_transfer = Decimal("0.00")
        if self.stock_transfer_item_id:
            recv_allocations = list(StockTransferAllocation.objects.filter(source_transfer_item=self.stock_transfer_item, **transfer_filter))
            if recv_allocations:
                from_received_transfer = sum(
                    (allocation.allocated_value or Decimal("0.00")) for allocation in recv_allocations
                )

        return from_original_release + from_received_transfer


    @property
    def gross_amount(self):
        """
        Ordinary releases are valued at packs_out.
        Display releases are valued only when audits make packs billable.
        Account-to-account transfer receipts are valued separately
        through their exact StockTransferItem.total_value, with a fallback.
        """
        if self.is_stock_transfer and self.stock_transfer_item_id:
            val = Decimal(self.stock_transfer_item.total_value or Decimal("0.00"))
            if val > Decimal("0.00"):
                return val

        if self.purpose == "display":
            quantity = self.billable_packs
        else:
            quantity = self.packs_out
        
        price = self.selling_price
        if not price or price <= Decimal("0.00"):
            price = getattr(self.product, "selling_price", Decimal("40000.00"))
            
        return Decimal(quantity) * Decimal(price)

    @property
    def net_amount_due(self):
        base_value = self.gross_amount
        
        # Combined into a single explicit check
        if (self.is_stock_transfer 
            and self.stock_transfer_item_id 
            and self.stock_transfer_item.total_value 
            and self.stock_transfer_item.total_value > Decimal("0.00")):
            
            base_value = self.stock_transfer_item.total_value

        adjusted_gross = (
            base_value
            - self.total_discounts
            + self.total_price_increases
        )
        return max(
            adjusted_gross
            - self.return_credit
            - self.transferred_out_value,
            Decimal("0.00"),
        )

    @property
    def outstanding_balance(self):
        """
        Net amount still owed after payments.

        Transfers have already been accounted for in net_amount_due,
        so they must not be deducted a second time here.
        """
        return max(
            self.net_amount_due - self.total_amount_paid,
            Decimal("0.00"),
        )



    @property
    def billable_quantity(self):
        """
        🎯 COMPATIBILITY ALIAS:
        Maps legacy property name directly to packs_out to fix view/template errors.
        """
        return self.packs_out

    @property
    def return_credit(self):
        """
        Approved returns reduce the financial liability.

        Normal display consignments are credited through branch audit
        reconciliation. Stock-transfer receipts are credited directly.
        """
        if self.purpose == "display" and not self.is_stock_transfer:
            return Decimal("0.00")

        return sum(
            (
                ret.financial_credit
                for ret in self.returns.all()
                if ret.status == "approved"
            ),
            Decimal("0.00"),
        )



    @property
    def net_packs_delivered(self):
        """Physical packs remaining with the client after deducting approved returns."""
        return max(self.packs_out - self.packs_returned, 0)

    @property
    def total_discounts(self):
        """Sum of all approved price reduction adjustments (Credit Notes)."""
        return sum(
            (adj.total_adjustment_amount for adj in self.price_adjustments.filter(adjustment_type="discount")),
            Decimal("0.00")
        )

    @property
    def total_price_increases(self):
        """Sum of all approved price increase adjustments (Debit Notes)."""
        return sum(
            (adj.total_adjustment_amount for adj in self.price_adjustments.filter(adjustment_type="increase")),
            Decimal("0.00")
        )

class PaymentReceipt(models.Model):

    release = models.ForeignKey(
        PackRelease,
        on_delete=models.PROTECT,
        related_name="payments",
        null=True,
        blank=True,
    )
    bulk_sale = models.ForeignKey(
        "CoffeeBatchSale",
        on_delete=models.PROTECT,
        related_name="payments",
        null=True,
        blank=True,
    )

    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    payment_method = models.CharField(
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
    )

    payment_reference = models.CharField(
        max_length=100,
        blank=True,
        default="",
    )

    collected_at = models.DateTimeField(
        auto_now_add=True,
    )

    collected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payments_collected",
    )

    notes = models.TextField(
        blank=True,
        default="",
    )

    class Meta:
        ordering = ["-collected_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(release__isnull=False, bulk_sale__isnull=True)
                    | models.Q(release__isnull=True, bulk_sale__isnull=False)
                ),
                name="payment_exactly_one_sale_target",
            ),
        ]

    def __str__(self):
        target = self.bulk_sale or self.release
        return (
            f"{target} — "
            f"{self.amount} — "
            f"{self.get_payment_method_display()}"
        )


class PriceAdjustmentType(models.TextChoices):
    DISCOUNT = "discount", "Discount / Credit Note (Reduce Amount Owed)"
    INCREASE = "increase", "Price Increase / Debit Note (Increase Amount Owed)"

class PriceAdjustmentReason(models.TextChoices):
    PROMOTIONAL = "promotional", "Promotional selling price"
    MANAGEMENT_DISCOUNT = "management_discount", "Management-approved discount"
    NEGOTIATED = "negotiated", "Negotiated customer price"
    MARKET_ADJUSTMENT = "market_adjustment", "Market price adjustment"
    SPECIAL_ARRANGEMENT = "special_arrangement", "Special customer arrangement"
    INCORRECT_PRICING = "incorrect_pricing", "Incorrect original pricing"
    OTHER = "other", "Other (requires explanation)"

class ReleasePriceAdjustment(models.Model):
    """
    Records authorized price adjustments (Credit Notes for discounts or Debit Notes 
    for price increases) on open releases or bulk sales.
    """
    release = models.ForeignKey(
        'PackRelease',
        on_delete=models.PROTECT,
        related_name="price_adjustments",
        null=True,
        blank=True,
    )
    bulk_sale = models.ForeignKey(
        'CoffeeBatchSale',
        on_delete=models.PROTECT,
        related_name="price_adjustments",
        null=True,
        blank=True,
    )
    
    adjustment_type = models.CharField(
        max_length=20,
        choices=PriceAdjustmentType.choices,
    )
    
    # Quantity of units/packs/kg this adjustment applies to
    quantity_affected = models.PositiveIntegerField(
        help_text="Number of units/packs/kg affected by this price adjustment."
    )
    
    # Unit price difference (absolute value per unit)
    unit_adjustment_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        help_text="Price change per unit (packs or kg)."
    )
    
    # Total adjustment amount = quantity_affected * unit_adjustment_amount
    total_adjustment_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
    )
    
    reason = models.CharField(
        max_length=50,
        choices=PriceAdjustmentReason.choices,
    )
    
    explanation = models.TextField(
        blank=True,
        default="",
        help_text="Mandatory custom explanation if 'Other' is selected or for audit detail."
    )
    
    # Mandatory supporting evidence file attachment
    evidence_document = models.FileField(
        upload_to="price_adjustments/evidence/",
        help_text="Mandatory supporting authorization document or evidence.",
        null=True,
        blank=True,
    )
    
    
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="authorized_price_adjustments",
    )
    
    authorized_at = models.DateTimeField(
        auto_now_add=True,
        editable=False,
    )
    
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-authorized_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(release__isnull=False, bulk_sale__isnull=True)
                    | models.Q(release__isnull=True, bulk_sale__isnull=False)
                ),
                name="adjustment_exactly_one_sale_target",
            ),
            models.CheckConstraint(
                condition=models.Q(quantity_affected__gt=0),
                name="adjustment_quantity_gt_zero",
            ),
            models.CheckConstraint(
                condition=models.Q(unit_adjustment_amount__gt=Decimal("0.00")),
                name="adjustment_unit_amount_gt_zero",
            ),
        ]

    def __str__(self):
        target = self.release or self.bulk_sale
        return (
            f"{self.get_adjustment_type_display()} — "
            f"UGX {self.total_adjustment_amount:,.0f} on {target}"
        )

    def clean(self):
        super().clean()
        if self.reason == "other" and not self.explanation.strip():
            raise ValidationError({
                "explanation": "A custom explanation is required when 'Other' reason is selected."
            })

    def save(self, *args, **kwargs):
        # Enforce immutability once created
        if self.pk:
            raise ValidationError("Approved price adjustments are immutable and cannot be modified.")
        
        # Automatically compute unit adjustment amount if total and quantity exist
        if self.quantity_affected and self.quantity_affected > 0 and self.total_adjustment_amount:
            self.unit_adjustment_amount = Decimal(self.total_adjustment_amount) / Decimal(self.quantity_affected)
        
        super().save(*args, **kwargs)


class PackReturn(models.Model):
    RETURN_STATUS_CHOICES = (
        ("pending_approval", "Pending Approval"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
    )

    CONDITION_CHOICES = (
        ("good", "Good / Resalable"),
        ("damaged", "Damaged"),
        ("opened", "Opened"),
        ("expired", "Expired"),
        ("other", "Other"),
    )

    DISPOSITION_CHOICES = (
        ("accepted", "Accepted Return"),
    )

    release = models.ForeignKey(
        "PackRelease",
        on_delete=models.PROTECT,
        related_name="returns",
    )
    packs_returned = models.PositiveIntegerField()
    condition = models.CharField(max_length=20, choices=CONDITION_CHOICES, default="good")
    disposition = models.CharField(max_length=30, choices=DISPOSITION_CHOICES, default="accepted")
    status = models.CharField(max_length=30, choices=RETURN_STATUS_CHOICES, default="pending_approval", db_index=True)
    
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="pack_returns_submitted")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="pack_returns_approved")
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default="")
    reason = models.CharField(max_length=200, blank=True)
    returned_at = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True, default="")
    received_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="pack_returns_received")

    class Meta:
        ordering = ["-returned_at"]

    def __str__(self):
        return f"{self.packs_returned} packs returned from {self.release}"

    @property
    def counts_against_release(self):
        return self.status == "approved"

    @property
    def returns_to_stock(self):
        return self.status == "approved"

    @property
    def financial_credit(self):
        """Calculates value of this specific return slip once approved."""
        if self.status == "approved":
            return Decimal(self.packs_returned) * self.release.selling_price
        return Decimal("0.00")


# 9. INTERNAL SALES STOCK REQUEST

class StockRequestItem(models.Model):
    request = models.ForeignKey(
        StockRequest,
        on_delete=models.CASCADE,
        related_name="items",
    )
    product = models.ForeignKey(
        PackagedProduct,
        on_delete=models.PROTECT,
        related_name="stock_request_items",
    )
    quantity_requested = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("request", "product"),
                name="unique_stock_request_product",
            )
        ]
        ordering = ["id"]

    def __str__(self):
        return f"{self.product} × {self.quantity_requested}"

    @property
    def quantity_issued(self):
        return sum(release.packs_out for release in self.releases.all())

    @property
    def outstanding_quantity(self):
        return max(self.quantity_requested - self.quantity_issued, 0)


class BulkStockRequestItem(models.Model):
    STAGE_CHOICES = (
        (StockStage.GREEN, StockStage.GREEN.label),
        (StockStage.ROASTED, StockStage.ROASTED.label),
        (StockStage.GROUND, StockStage.GROUND.label),
    )

    request = models.ForeignKey(
        StockRequest,
        on_delete=models.CASCADE,
        related_name="bulk_items",
    )
    stock = models.ForeignKey(
        CoffeeStock,
        on_delete=models.PROTECT,
        related_name="bulk_request_items",
    )
    stage = models.CharField(max_length=30, choices=STAGE_CHOICES)
    quantity_requested = models.DecimalField(max_digits=10, decimal_places=2)
    price_per_kg = models.DecimalField(max_digits=12, decimal_places=2)
    buyer_name = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=("request", "stock", "stage"),
                name="unique_bulk_request_stock_stage",
            ),
            models.CheckConstraint(
                condition=models.Q(quantity_requested__gt=0),
                name="bulk_request_quantity_gt0",
            ),
            models.CheckConstraint(
                condition=models.Q(price_per_kg__gt=0),
                name="bulk_request_price_gt0",
            ),
        ]

    def __str__(self):
        return f"{self.stock.batch_number} · {self.get_stage_display()} · {self.quantity_requested} kg"

    @property
    def quantity_issued(self):
        if "_quantity_issued_cache" in self.__dict__:
            return self._quantity_issued_cache
        return sum(
            sale.kg_sold
            for sale in self.sales.all()
        )

    @property
    def outstanding_quantity(self):
        return max(self.quantity_requested - self.quantity_issued, Decimal("0.00"))


class CoffeeBatchSale(models.Model):
    bulk_request_item = models.ForeignKey(
        BulkStockRequestItem,
        on_delete=models.PROTECT,
        related_name="sales",
    )
    stock = models.ForeignKey(
        CoffeeStock,
        on_delete=models.PROTECT,
        related_name="bulk_sales",
    )
    stage = models.CharField(
        max_length=30,
        choices=BulkStockRequestItem.STAGE_CHOICES,
    )
    kg_sold = models.DecimalField(max_digits=10, decimal_places=2)
    price_per_kg = models.DecimalField(max_digits=12, decimal_places=2)
    account_holder = models.ForeignKey(
        "AccountHolder",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="bulk_sales",
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="bulk_sales",
    )
    buyer_name = models.CharField(max_length=200, blank=True, default="")
    sold_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="coffee_batch_sales",
    )

    class Meta:
        ordering = ["-sold_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kg_sold__gt=0),
                name="coffee_batch_sale_kg_gt0",
            ),
            models.CheckConstraint(
                condition=models.Q(price_per_kg__gt=0),
                name="coffee_batch_sale_price_gt0",
            ),
        ]

    def __str__(self):
        return f"{self.kg_sold} kg {self.get_stage_display()} · {self.stock.batch_number}"

    @property
    def total_amount_due(self):
        return self.kg_sold * self.price_per_kg

    @property
    def total_amount_paid(self):
        return sum(
            (payment.amount for payment in self.payments.all()),
            Decimal("0.00"),
        )

    @property
    def outstanding_balance(self):
        return max(self.total_amount_due - self.total_amount_paid, Decimal("0.00"))

    @property
    def total_discounts(self):
        return sum(
            (adj.total_adjustment_amount for adj in self.price_adjustments.filter(adjustment_type="discount")),
            Decimal("0.00")
        )

    @property
    def total_price_increases(self):
        return sum(
            (adj.total_adjustment_amount for adj in self.price_adjustments.filter(adjustment_type="increase")),
            Decimal("0.00")
        )

    @property
    def total_amount_due(self):
        base_due = self.kg_sold * self.price_per_kg
        return max(base_due - self.total_discounts + self.total_price_increases, Decimal("0.00"))

class PackSettlement(models.Model):

    PAYMENT_CHOICES = PAYMENT_METHOD_CHOICES
    PAYMENT_METHOD_CHOICES = PAYMENT_CHOICES

    release = models.ForeignKey(
        PackRelease,
        on_delete=models.PROTECT,
        related_name="settlements", 
        null=True,
        blank=True,
    )
    bulk_sale = models.ForeignKey(
        CoffeeBatchSale,
        on_delete=models.PROTECT,
        related_name="settlements",
        null=True,
        blank=True,
    )
    packs_sold = models.PositiveIntegerField(default=0)
    # Deprecated for financial calculations; cash receipts belong in PaymentReceipt.
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, default="cash")
    payment_reference = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="partial")
    cleared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="pack_settlements",
    )
    cleared_at = models.DateTimeField(
    default=timezone.now,
    editable=False,
    db_index=True,
)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-cleared_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(release__isnull=False, bulk_sale__isnull=True)
                    | models.Q(release__isnull=True, bulk_sale__isnull=False)
                ),
                name="settlement_exactly_one_sale_target",
            ),
        ]

    def __str__(self):
        if self.bulk_sale_id:
            return f"{self.bulk_sale.kg_sold} kg sold — {self.bulk_sale}"
        return f"{self.packs_sold} packs sold — {self.release.recipient_name}"


    @property
    def balance_after_payment(self):
        target = self.bulk_sale if self.bulk_sale_id else self.release
        return target.outstanding_balance

    @property
    def is_cleared(self):
        return self.balance_after_payment <= Decimal("0.00")



# 9. ROASTED SACK SALE  (occasional bulk roasted sale)
class RoastedSackSale(models.Model):
    stock = models.ForeignKey(
        "CoffeeStock",
        on_delete=models.PROTECT,
        related_name="sack_sales",
    )
    buyer_name = models.CharField(max_length=200)  # could link to Company
    kg_sold = models.DecimalField(max_digits=10, decimal_places=2)
    price_per_kg = models.DecimalField(max_digits=10, decimal_places=2)
    sale_date = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="roasted_sack_sales",
    )

    class Meta:
        ordering = ["-sale_date"]

    def __str__(self):
        return f"{self.kg_sold} kg roasted â†’ {self.buyer_name}"

    @property
    def total_amount(self):
        return self.kg_sold * self.price_per_kg

# expenses page
from decimal import Decimal
from django.db import models
from django.conf import settings
from django.utils import timezone

class Expense(models.Model):
    CATEGORY_CHOICES = (
        ('rent', 'Rent'),
        ('electricity', 'Electricity'),
        ('maintenance', 'Maintenance'),
        ('salaries', 'Salaries'),
        ('logistics', 'Logistics & Transport'),
        ('staff_food', 'Staff Food'),
        ('others', 'Others'),
    )

    category = models.CharField(max_length=30, choices=CATEGORY_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    expense_date = models.DateField(default=timezone.now, help_text="Date the expense was incurred")
    notes = models.TextField(
        blank=True, 
        null=True, 
        help_text="Detailed note (Required if category is 'Others')"
    )
    logged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="logged_expenses"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-expense_date', '-created_at']

    def __str__(self):
        return f"{self.get_category_display()} - UGX {self.amount:,.0f} ({self.expense_date})"


# internal accounts 
# ============================================================
# INTERNAL STOCK ACCOUNTS
# ============================================================

class InternalAccount(models.Model):

    ACCOUNT_TYPE_CHOICES = (
        ("marketing", "Marketing"),
        ("staff", "Staff Consumption"),
        ("hospitality", "Visitor / Hospitality"),
        ("damage", "Damages / Spoilage"),
        ("testing", "Product Testing"),
        ("other", "Other"),
    )

    name = models.CharField(
        max_length=100,
        unique=True,
    )

    account_type = models.CharField(
        max_length=30,
        choices=ACCOUNT_TYPE_CHOICES,
        default="other",
    )

    description = models.TextField(
        blank=True,
    )

    is_active = models.BooleanField(
        default=True,
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        auto_now=True,
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

# this represents one event
class InternalStockIssue(models.Model):

    account = models.ForeignKey(
        InternalAccount,
        on_delete=models.PROTECT,
        related_name="stock_issues",
    )

    issue_date = models.DateField(
        default=timezone.localdate,
    )

    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="internal_stock_issues",
    )

    reason = models.CharField(
        max_length=255,
        blank=True,
    )

    notes = models.TextField(
        blank=True,
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    class Meta:
        ordering = ["-issue_date", "-created_at"]

    def __str__(self):
        return (
            f"{self.account.name} - "
            f"{self.issue_date} - "
            f"#{self.pk}"
        )

# this is where either packaged or non packaged coffee becomes possible to choose from
class InternalStockIssueItem(models.Model):

    issue = models.ForeignKey(
        InternalStockIssue,
        on_delete=models.CASCADE,
        related_name="items",
    )

    # --------------------------------------------------------
    # NON-PACKAGED COFFEE
    # --------------------------------------------------------

    coffee_stock = models.ForeignKey(
        CoffeeStock,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="internal_stock_issues",
    )

    NON_PACKAGED_STAGE_CHOICES = (
        (StockStage.GREEN, "Green Coffee"),
        (StockStage.ROASTED, "Roasted Coffee"),
        (StockStage.GROUND, "Ground Coffee"),
    )

    stock_stage = models.CharField(
        max_length=30,
        choices=NON_PACKAGED_STAGE_CHOICES,
        null=True,
        blank=True,
    )

    quantity_kg = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    # --------------------------------------------------------
    # PACKAGED COFFEE
    # --------------------------------------------------------

    packaged_product = models.ForeignKey(
        PackagedProduct,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="internal_stock_issues",
    )

    packs = models.PositiveIntegerField(
        null=True,
        blank=True,
    )

    # --------------------------------------------------------
    # OPTIONAL VALUATION
    # --------------------------------------------------------

    unit_cost = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=(
            "Cost per kg for non-packaged coffee "
            "or cost per pack for packaged coffee."
        ),
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    class Meta:
        ordering = ["created_at"]

    def clean(self):

        from django.core.exceptions import ValidationError

        has_raw = self.coffee_stock_id is not None
        has_packaged = self.packaged_product_id is not None

        if has_raw == has_packaged:
            raise ValidationError(
                "Each item must be either packaged or non-packaged coffee."
            )

        if has_raw:

            if not self.stock_stage:
                raise ValidationError(
                    "Select the stock stage for non-packaged coffee."
                )

            if self.quantity_kg is None or self.quantity_kg <= 0:
                raise ValidationError(
                    "Non-packaged coffee quantity must be greater than zero."
                )

            if self.packs is not None:
                raise ValidationError(
                    "Pack quantity cannot be used for non-packaged coffee."
                )

        if has_packaged:

            if self.packs is None or self.packs <= 0:
                raise ValidationError(
                    "Packaged coffee quantity must be greater than zero."
                )

            if self.stock_stage:
                raise ValidationError(
                    "Stock stage cannot be used for packaged coffee."
                )

            if self.quantity_kg is not None:
                raise ValidationError(
                    "Kg quantity cannot be used for packaged coffee."
                )

    @property
    def is_packaged(self):
        return self.packaged_product_id is not None

    @property
    def quantity_label(self):

        if self.is_packaged:
            return f"{self.packs} packs"

        return f"{self.quantity_kg} kg"

    @property
    def total_value(self):

        if not self.unit_cost:
            return Decimal("0.00")

        if self.is_packaged:
            return self.packs * self.unit_cost

        return self.quantity_kg * self.unit_cost

    def __str__(self):

        item_name = (
            str(self.packaged_product)
            if self.is_packaged
            else str(self.coffee_stock)
        )

        return (
            f"{self.issue.account.name} - "
            f"{item_name} - "
            f"{self.quantity_label}"
        )

class StockTransfer(models.Model):
    source_account = models.ForeignKey(
        AccountHolder, 
        on_delete=models.PROTECT, 
        related_name="transfers_out",
        help_text="Account holder giving up or moving the stock."
    )
    destination_account = models.ForeignKey(
        AccountHolder, 
        on_delete=models.PROTECT, 
        related_name="transfers_in",
        null=True, blank=True,
        help_text="Target account holder (if transferring to an agent/staff)."
    )
    destination_company = models.ForeignKey(
        Company, 
        on_delete=models.PROTECT,
        related_name="stock_transfers_received",
        null=True, blank=True,
        help_text="Target supermarket or corporate consignee company."
    )

    destination_branch = models.ForeignKey(
    "CompanyBranch",
    on_delete=models.PROTECT,
    null=True,
    blank=True,
    related_name="stock_transfers_received",
)
    destination_stock_location = models.CharField(
        max_length=20,
        choices=BranchStockLedger.LOCATION_CHOICES,
        default="shelf",
    )
    # A repeated browser submission of the same form must not post twice.
    submission_key = models.UUIDField(
    null=True,
    blank=True,
    editable=False,
)
    is_posted = models.BooleanField(default=False, db_index=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    transferred_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, 
        on_delete=models.SET_NULL, 
        null=True,
        blank=True
    )
    transferred_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True, null=True)
    
    def clean(self):
        super().clean()

        # A transfer must have exactly one destination type.
        if not self.destination_account and not self.destination_company:
            raise ValidationError(
                "You must specify either a destination account holder or a supermarket company."
            )

        if self.destination_account and self.destination_company:
            raise ValidationError(
                "Cannot select both an account holder and a company as destination simultaneously."
            )

        # Company transfers must specify a receiving branch.
        if self.destination_company and not self.destination_branch:
            raise ValidationError(
                "A receiving branch is required for a company stock transfer."
            )

        # A branch cannot be selected without its company.
        if self.destination_branch and not self.destination_company:
            raise ValidationError(
                "A receiving company is required when selecting a branch."
            )

        # Ensure the selected branch belongs to the selected company.
        if (
            self.destination_branch
            and self.destination_company
            and self.destination_branch.company_id != self.destination_company_id
        ):
            raise ValidationError(
                "The receiving branch must belong to the selected company."
            )

        # Account-to-account transfers cannot have a company branch.
        if self.destination_account and self.destination_branch:
            raise ValidationError(
                "Account-to-account transfers cannot select a company branch."
            )


    def __str__(self):
        if self.destination_branch:
            destination = (
                f"{self.destination_company.name} - "
                f"{self.destination_branch.branch_name}"
            )
        elif self.destination_account:
            destination = self.destination_account.name
        elif self.destination_company:
            destination = self.destination_company.name
        else:
            destination = "Unknown"

        return f"Transfer from {self.source_account.name} to {destination}"


class StockTransferItem(models.Model):
    transfer = models.ForeignKey(StockTransfer, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(PackagedProduct, on_delete=models.PROTECT)
    packs_transferred = models.PositiveIntegerField()
    total_value = models.DecimalField(
    max_digits=14,
    decimal_places=2,
    default=Decimal("0.00"),
    help_text="Exact total financial value moved in this transfer item.",
)
    unit_selling_price = models.DecimalField(
    max_digits=12,
    decimal_places=2,
    default=Decimal("0.00"),
    help_text="Weighted historical unit valuation of the FIFO source lots; used for branch audit traceability only.",
)

    def __str__(self):
        return f"{self.packs_transferred}x {self.product}"


class StockTransferAllocation(models.Model):
    transfer_item = models.ForeignKey(
        StockTransferItem,
        on_delete=models.PROTECT,
        related_name="source_allocations",
    )
    source_release = models.ForeignKey(
        PackRelease,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="stock_transfer_allocations",
    )
    source_transfer_item = models.ForeignKey(
        StockTransferItem,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="transferred_forward_allocations",
    )
    quantity = models.PositiveIntegerField()
    allocated_value = models.DecimalField(
    max_digits=14,
    decimal_places=2,
    default=Decimal("0.00"),
    help_text="Exact value of the source stock allocated to this transfer.",
)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(source_release__isnull=False, source_transfer_item__isnull=True)
                    | models.Q(source_release__isnull=True, source_transfer_item__isnull=False)
                ),
                name="stock_transfer_allocation_one_source",
            ),
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0),
                name="stock_transfer_allocation_quantity_gt0",
            ),
        ]

    def __str__(self):
        source = self.source_release or self.source_transfer_item
        return f"{self.quantity} packs allocated from {source} to transfer item #{self.transfer_item_id}"