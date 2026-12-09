import uuid
from datetime import datetime, time, timezone
from decimal import Decimal, InvalidOperation
from django.contrib.contenttypes.fields import GenericForeignKey
from django.core.paginator import Paginator
from .models import CompanyBranch
from .services.stock_transfers import get_account_stock_summary
from django import forms
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Prefetch, Q
from django.db.models.aggregates import Sum
from django.forms.formsets import formset_factory
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import (
    CreateView,
    DeleteView,
    DetailView,
    FormView,
    ListView,
    TemplateView,
    UpdateView,
    View,
)

from .forms import (
    CoffeeStockForm,
    CoffeeStockIntakeForm,
    CompanyForm,
    ContractForm,
    InternalAccountForm,
    PackagedProductBulkForm,
    PackagedProductFormSet,
    PackagingRunForm,
    PackagingRunStartForm,
    PackReleaseForm,
    SampleForm,
    UserLoginForm,
    UserRegistrationForm,
)

# Adjust this import to match wh
# ere your mixin resides
from .models import (
    AccountHolder,
    Blend,
    CoffeeBatchSale,
    CoffeeStock,
    CoffeeVariety,
    Company,
    Contract,
    Followup,
    InternalAccount,
    InternalStockIssue,
    InternalStockIssueItem,
    PackagedInventory,
    PackagedProduct,
    PackagedStockAdjustment,
    PackagingRun,
    PackRelease,
    PackReturn,
    PackSize,
    PaymentReceipt,
    ProcessingRun,
    RoastedSackSale,
    Sample,
    StockMovement,
    StockRequest,
    StockRequestItem,
    StockStage,
    StockTransfer,
    StockTransferItem,
    User,
)
from .permissions import RoleRequiredMixin
from .sales_forms import AccountHolderForm, PackReturnForm
from .sales_workflow import (
    approve_existing_pack_return,
    fulfill_request_item,
    record_bulk_sale_payment,
    record_installment_payment,
)
from .services.followup import (
    convert_to_contract,
    create_followup_for_sample,
    mark_contract_sent,
    mark_guide_sent,
)
from .services.intake import record_intake
from .services.internal_stock import ZERO, create_internal_stock_issue
from .services.inventory import (
    annotate_packaged_inventory,
    cache_packaged_inventory_totals,
    get_stage_inventory,
    get_stock_rows_with_cached_inventory,
    receive_packaged_stock,
    reset_packaged_stock_to_zero,
    set_packaged_stock_count,
)
from .services.packaging import (
    complete_packaging_run,
    execute_pack_release,
    execute_pack_return,
    execute_packaging_run,
    start_packaging_run,
)
from .services.processing import (
    complete_grinding,
    complete_roasting,
    complete_sorting,
    issue_for_processing,
)
from .services.reporting.consumption import _decimal, get_stock_consumption_report
from .services.reporting.executive import get_executive_report
from .services.reporting.export import pdf_bytes
from .services.reporting.finance import get_finance_report
from .services.reporting.operations import get_operations_report
from .services.reporting.periods import resolve_report_period
from .services.reporting.sales import get_sales_control_report, get_sales_report
from .services.stock_transfers import execute_stock_transfer
from .utils.util import apply_date_filters


def redirect_user_by_role(user):
    """Send each authenticated user to the workspace for their role."""

    if user.is_superuser or user.role == User.Role.ADMIN:
        return redirect("admin_dashboard")

    if user.role in (User.Role.MANAGER, User.Role.PRODUCTION):
        return redirect("inventory_dashboard")

    if user.role == User.Role.SALES:
        return redirect("record_sale")

    if user.role == User.Role.CASHIER:
        return redirect("order_queue")

    if user.role == User.Role.ACCOUNTS:
        return redirect("admin_dashboard")

    if user.role == User.Role.EXPENSES:
        return redirect("expense_list")

    return redirect("login")


def user_has_any_role(user, allowed_roles):
    if not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    allowed = set(allowed_roles)

    # Production Manager inherits Store Manager permissions.
    if User.Role.MANAGER in allowed:
        allowed.add(User.Role.PRODUCTION)

    return user.role in allowed

def user_login(request):
    if request.method == 'POST':
        form = UserLoginForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            if not user.is_active:
                messages.error(request, "Access Denied: Your account has been suspended.")
                return redirect('login')
            login(request, user)
            messages.success(request, f"Welcome back, {user.username}!")
            return redirect_user_by_role(user)
        form.errors.clear()
        form.add_error(None, "Invalid login credentials.")
    else:
        form = UserLoginForm()
    return render(request, 'pipeline/login.html', {'form': form})

def user_logout(request):
    logout(request)
    messages.info(request, "Session terminated successfully.")
    return redirect('login')


# Staff Profiling and Administrative Actions
def register_user(request):
    if not (request.user.is_superuser or getattr(request.user, "role", None) == User.Role.ADMIN):
        messages.error(request, "You do not have permission to manage users.")
        return redirect("inventory_dashboard")
    
    if request.method == 'POST':
        form = UserRegistrationForm(request.POST)
        if form.is_valid():
            new_user = form.save()
            messages.success(request, f"Terminal credentials generated successfully for {new_user.username}!")
            return redirect('register')
        else:
            messages.error(request, "Account registration failed. Verify database constraints.")
    else:
        form = UserRegistrationForm()

    system_users = User.objects.all().order_by('role', 'username')
    return render(
    request,
    'pipeline/registration.html',
    {
        'form': form,
        'users': system_users,
        'role_choices': User.Role.choices,
    }
)

@require_POST
def toggle_user_status(request, user_id):
    if not (
        request.user.is_authenticated
        and (
            request.user.is_superuser
            or request.user.role == User.Role.ADMIN
        )
    ):
        messages.error(request, "You do not have permission to manage users.")
        return redirect("register")

    employee = get_object_or_404(User, id=user_id)

    if employee == request.user or employee.is_superuser:
        messages.error(request, "This account is protected.")
        return redirect("register")

    employee.is_active = not employee.is_active
    employee.save(update_fields=["is_active"])

    if employee.is_active:
        messages.success(
            request,
            f"Access for {employee.username} successfully restored."
        )
    else:
        messages.warning(
            request,
            f"Access for {employee.username} has been suspended."
        )

    return redirect("register")


@require_POST
def change_user_role(request, user_id):
    # Only System Admins can change employee roles.
    if not (
        request.user.is_authenticated
        and (
            request.user.is_superuser
            or request.user.role == User.Role.ADMIN
        )
    ):
        messages.error(request, "You do not have permission to change user roles.")
        return redirect("register")

    employee = get_object_or_404(User, id=user_id)

    # Protect the current account and superuser accounts.
    if employee == request.user or employee.is_superuser:
        messages.error(request, "This account is protected from role changes.")
        return redirect("register")

    new_role = request.POST.get("role", "").strip()

    valid_roles = {choice[0] for choice in User.Role.choices}

    if new_role not in valid_roles:
        messages.error(request, "Invalid role selected.")
        return redirect("register")

    old_role = employee.get_role_display()
    employee.role = new_role
    employee.save(update_fields=["role"])

    messages.success(
        request,
        f"{employee.username}'s role changed from {old_role} "
        f"to {employee.get_role_display()}."
    )

    return redirect("register")

# AUTH & USER CONTROL 
@method_decorator(login_required, name='dispatch') 
class InventoryRoleRequiredMixin:
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.CASHIER, User.Role.ACCOUNTS, User.Role.PRODUCTION)
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if request.user.is_superuser or request.user.role in self.allowed_roles:
            return super().dispatch(request, *args, **kwargs)
        messages.error(request, "You do not have permission to access inventory operations.")
        return redirect("record_sale")  
          
from .utils.util import apply_date_filters  # Ensure this utility is imported

@method_decorator(login_required, name="dispatch")
class PackagingRunListView(InventoryRoleRequiredMixin, ListView):
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.ACCOUNTS, User.Role.PRODUCTION)
    model = PackagingRun
    template_name = "pipeline/packaging_run_list.html"
    context_object_name = "packaging_runs"
 
    def get_queryset(self):
        qs = (
            PackagingRun.objects
            .select_related("product__blend", "product__pack_size", "stock", "issued_by", "completed_by")
            .prefetch_related("inputs__stock", "outputs__product__blend", "outputs__product__pack_size")
            .order_by("-issued_at")
        )
        
        #Apply timeline filters based on the run's timestamp field
        qs, preset, today, start, end = apply_date_filters(
            self.request,
            qs,
            "issued_at",
        )
        self._preset = preset
        return qs
 
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            "preset": getattr(
                self,
                "_preset",
                self.request.GET.get("preset", "this_month"),
            ),
            "open_packaging_runs_count": PackagingRun.objects.filter(status="open").count(),
        })
        return context

@method_decorator(login_required, name="dispatch")
class PackagingRunDetailView(InventoryRoleRequiredMixin, DetailView):
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.ACCOUNTS)
    model = PackagingRun
    template_name = "pipeline/packaging_run_detail.html"
    context_object_name = "run"

    def get_queryset(self):
        return PackagingRun.objects.select_related(
            "product__blend", "product__pack_size", "stock", "issued_by", "completed_by"
        ).prefetch_related(
            "inputs__stock", "outputs__product__blend", "outputs__product__pack_size"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        run = self.object
        context["input_lines"] = run.inputs.select_related("stock").all()
        context["output_lines"] = run.outputs.select_related(
            "product__blend", "product__pack_size"
        ).all()
        output_form = "beans" if run.source_stage == "roasted" else "ground"
        context["output_products"] = PackagedProduct.objects.filter(
            is_active=True, form=output_form
        ).select_related("blend", "pack_size").order_by("blend__name", "pack_size__grams")
        context["represented_kg"] = run.coffee_used_kg or Decimal("0.00")
        context["input_batch_count"] = run.inputs.count()
        return context


@method_decorator(login_required, name="dispatch")
class PackagingRunCreateView(InventoryRoleRequiredMixin, FormView):
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN)
    form_class = PackagingRunStartForm
    template_name = "pipeline/packaging_run_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["stocks"] = CoffeeStock.objects.select_related("variety").order_by("batch_number")
        return context

    def form_valid(self, form):
        stock_ids = self.request.POST.getlist("input_stock[]")
        quantities = self.request.POST.getlist("input_kg[]")
        if len(stock_ids) != len(quantities):
            form.add_error(None, "The batch rows were incomplete. Please check the source batches and quantities.")
            return self.form_invalid(form)

        input_rows = []
        for stock_id, raw_quantity in zip(stock_ids, quantities):
            stock_id = (stock_id or "").strip()
            raw_quantity = (raw_quantity or "").strip()
            if not stock_id and not raw_quantity:
                continue
            if not stock_id or not raw_quantity:
                form.add_error(None, "Every batch row needs both a source batch and kilogram quantity.")
                return self.form_invalid(form)
            try:
                quantity = Decimal(raw_quantity)
                stock = CoffeeStock.objects.get(pk=int(stock_id))
            except (InvalidOperation, ValueError, TypeError, CoffeeStock.DoesNotExist):
                form.add_error(None, "One of the source batch rows has an invalid batch or quantity.")
                return self.form_invalid(form)
            input_rows.append((stock, quantity))

        try:
            run = start_packaging_run(
                inputs=input_rows,
                source_stage=form.cleaned_data["source_stage"],
                user=self.request.user,
                notes=form.cleaned_data.get("notes", ""),
            )
        except (ValidationError, ValueError) as exc:
            form.add_error(None, "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
            return self.form_invalid(form)

        messages.success(self.request, f"Packaging run #{run.pk} started and source coffee issued successfully.")
        return redirect("packaging_run_detail", pk=run.pk)


@method_decorator(login_required, name="dispatch")
class CompletePackagingRunView(InventoryRoleRequiredMixin, View):
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.ACCOUNTS)

    def post(self, request, pk):
        run = get_object_or_404(PackagingRun, pk=pk)
        product_ids = request.POST.getlist("output_product[]")
        pack_counts = request.POST.getlist("output_packs[]")
        if len(product_ids) != len(pack_counts):
            messages.error(request, "The output rows were incomplete. Check the product and pack quantities.")
            return redirect("packaging_run_detail", pk=pk)

        outputs = []
        for product_id, raw_count in zip(product_ids, pack_counts):
            product_id = (product_id or "").strip()
            raw_count = (raw_count or "").strip()
            if not product_id and not raw_count:
                continue
            if not product_id or not raw_count:
                messages.error(request, "Every output row needs both a product and a pack quantity.")
                return redirect("packaging_run_detail", pk=pk)
            try:
                product = PackagedProduct.objects.get(pk=int(product_id))
                count = int(raw_count)
            except (ValueError, TypeError, PackagedProduct.DoesNotExist):
                messages.error(request, "One of the output rows has an invalid product or pack quantity.")
                return redirect("packaging_run_detail", pk=pk)
            outputs.append((product, count))

        try:
            completed_run = complete_packaging_run(
                packaging_run=run,
                outputs=outputs,
                user=request.user,
                notes=request.POST.get("completion_notes", ""),
            )
        except (ValidationError, ValueError) as exc:
            message = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, message)
            return redirect("packaging_run_detail", pk=pk)

        messages.success(
            request,
            f"Packaging run #{completed_run.pk} completed. "
            f"{completed_run.packs_produced} packs recorded; loss: {completed_run.loss_kg} kg.",
        )
        return redirect("packaging_run_detail", pk=pk)

    
@method_decorator(login_required, name='dispatch')
class PackReleaseDetailView(InventoryRoleRequiredMixin, DetailView):
    model = PackRelease
    template_name = "pipeline/pack_release_detail.html"
    context_object_name = "release"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        release = self.object

        ctx["returns"] = (
            release.returns
            .select_related("received_by")
            .order_by("-returned_at")
        )

        ctx["payments"] = (
            release.payments
            .select_related("collected_by")
            .order_by("-collected_at")
        )

        return ctx

@method_decorator(login_required, name='dispatch')
class PackReleaseCreateView(InventoryRoleRequiredMixin, CreateView):
    allowed_roles = ( User.Role.ACCOUNTS)
    model = PackRelease
    form_class = PackReleaseForm
    template_name = "pipeline/pack_release_form.html"
    success_url = reverse_lazy("pack_release_list")

    def form_valid(self, form):
        try:
            execute_pack_release(
                product=form.cleaned_data["product"],
                released_to=form.cleaned_data["released_to"],
                packs_out=form.cleaned_data["packs_out"],
                selling_price=form.cleaned_data["selling_price"],
                user=current_user(self.request),
                notes=form.cleaned_data.get("notes", "")
            )
            messages.success(self.request, "Stock release executed successfully.")
            return redirect(self.success_url)
        except ValidationError as e:
            form.add_error(None, e.message)
            return self.form_invalid(form)

from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.views.generic import ListView

@method_decorator(login_required, name='dispatch')
class PackReturnListView(InventoryRoleRequiredMixin, ListView):
    allowed_roles = (User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN, User.Role.CASHIER, User.Role.ACCOUNTS)
    model = PackReturn
    template_name = "pipeline/pack_return_list.html"
    context_object_name = "returns"

    def get_queryset(self):
        qs = PackReturn.objects.select_related(
            "release__product__blend",
            "release__product__pack_size",
            "release__released_to",  # <-- Added: Fetches person assigned to the release
            "received_by"
        )
        today = timezone.localdate()

        # Safely extract preset or range from GET query params
        selected_range = (
            self.request.GET.get("preset") or 
            self.request.GET.get("range") or 
            "today"
        ).strip()

        # Default fallbacks to avoid UnboundLocalError
        start_date, end_date = None, None

        if selected_range == "today":
            start_date, end_date = today, today

        elif selected_range == "yesterday":
            yesterday = today - timezone.timedelta(days=1)
            start_date, end_date = yesterday, yesterday

        elif selected_range == "this_week":
            # Monday of the current week through today
            start_date = today - timezone.timedelta(days=today.weekday())
            end_date = today

        elif selected_range in ["last_7_days", "last_7"]:
            start_date = today - timezone.timedelta(days=6)
            end_date = today

        elif selected_range == "this_month":
            start_date = today.replace(day=1)
            end_date = today

        elif selected_range == "custom":
            try:
                s_str = self.request.GET.get("start_date")
                e_str = self.request.GET.get("end_date")
                if s_str and e_str:
                    start_date = datetime.strptime(s_str, "%Y-%m-%d").date()
                    end_date = datetime.strptime(e_str, "%Y-%m-%d").date()
                    if start_date > end_date:
                        start_date, end_date = end_date, start_date
                else:
                    start_date, end_date = today, today
            except (TypeError, ValueError):
                start_date, end_date = today, today

        # 'all' range leaves start_date and end_date as None

        # Apply date range filtering
        if start_date and end_date:
            start_dt = timezone.make_aware(datetime.combine(start_date, time.min))
            end_dt = timezone.make_aware(datetime.combine(end_date + timezone.timedelta(days=1), time.min))
            qs = qs.filter(returned_at__gte=start_dt, returned_at__lt=end_dt)

        # Apply product/pack search filter
        query = self.request.GET.get("q", "").strip()
        if query:
            qs = qs.filter(
                Q(release__product__blend__name__icontains=query) |
                Q(release__product__pack_size__name__icontains=query)
            )

        return qs.order_by("-returned_at", "-id")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        qs = self.get_queryset()

        # Compute total monetary value of filtered returned packs
        total_val = qs.aggregate(
            total=Sum(
                ExpressionWrapper(
                    F("packs_returned") * F("release__selling_price"),
                    output_field=DecimalField()
                )
            )
        )["total"] or 0

        selected_range = (
            self.request.GET.get("preset") or 
            self.request.GET.get("range") or 
            "today"
        ).strip()

        ctx["total_returns_value"] = total_val
        ctx["selected_range"] = selected_range
        ctx["preset"] = selected_range
        return ctx
    

def current_user(request):
    return request.user if request.user.is_authenticated else None


def dashboard_router(request):
    if not request.user.is_authenticated:
        return redirect("login")
    return redirect_user_by_role(request.user)


# COMPANIES
@method_decorator(login_required, name='dispatch')
class CompanyListView(ListView):
    allowed_roles =(User.Role.ACCOUNTS)
    model = Company
    template_name = "pipeline/company_list.html"
    context_object_name = "companies"

    def get_queryset(self):
        qs = Company.objects.order_by("-created_at")
        qs, preset, today, start, end = apply_date_filters(self.request, qs, "created_at")
        self._preset = preset
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["preset"] = getattr(self, "_preset", "this_month")
        return ctx

@method_decorator(login_required, name='dispatch')
class CompanyDetailView(DetailView):
    model = Company
    template_name = "pipeline/company_detail.html"
    context_object_name = "company"

@method_decorator(login_required, name='dispatch')
class CompanyCreateView(CreateView):
    allowed_roles = (User.Role.ACCOUNTS,)
    model = Company
    form_class = CompanyForm
    template_name = "pipeline/company_form.html"
    success_url = reverse_lazy("company_list")

@method_decorator(login_required, name='dispatch')
class CompanyUpdateView(UpdateView):
    allowed_roles = (User.Role.ACCOUNTS )
    model = Company
    form_class = CompanyForm
    template_name = "pipeline/company_form.html"
    success_url = reverse_lazy("company_list")

@method_decorator(login_required, name='dispatch')
class CompanyDeleteView(DeleteView):
    allowed_roles =(User.Role.ACCOUNTS)
    model = Company
    template_name = "pipeline/company_confirm_delete.html"
    success_url = reverse_lazy("company_list")


# COFFEE STOCK

from django.views.generic import ListView

@method_decorator(login_required, name='dispatch')
class CoffeeStockListViews(RoleRequiredMixin, ListView):
    allowed_roles = (User.Role.ACCOUNTS)
    model = CoffeeStock
    template_name = "pipeline/coffee_stock_list.html"
    context_object_name = "stocks"
    allowed_roles = (User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN, User.Role.SALES, User.Role.CASHIER, User.Role.ACCOUNTS)

    def get_queryset(self):
        # Optimized database query pulling your varieties up front
        qs = CoffeeStock.objects.select_related("variety").order_by("-created_at")

        # Apply your standard corporate date range timeline filters
        from .utils.util import apply_date_filters
        qs, preset, today, start, end = apply_date_filters(self.request, qs, "created_at")
        self._preset = preset

        # 🎯 DRILL-DOWN TOGGLE LOOKUP
        # We cache the full filtered timeline list in memory first to calculate stable counters
        self._all_records = get_stock_rows_with_cached_inventory(qs)
        
        self._current_status_filter = self.request.GET.get("status", "all")
        if self._current_status_filter == "exhausted":
            # Filter table rows to isolate only completely depleted batches
            return [s for s in self._all_records if s.quantity_available <= 0]
        elif self._current_status_filter == "low":
            # Filter table rows to isolate only items below safety thresholds
            return [s for s in self._all_records if s.quantity_available > 0 and s.quantity_available <= s.reorder_level]
        
        return self._all_records

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        
        # Calculate dynamic aggregations on the fly across full timeline records
        total_available = sum(s.quantity_available for s in self._all_records)
        low_stock_count = sum(1 for s in self._all_records if s.quantity_available > 0 and s.quantity_available <= s.reorder_level)
        out_of_stock_count = sum(1 for s in self._all_records if s.quantity_available <= 0)

        ctx.update({
            "preset": getattr(self, "_preset", "this_month"),
            "status_filter": getattr(self, "_current_status_filter", "all"),
            
            # Dashboard Metrics Counters
            "total_available": total_available,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": out_of_stock_count,
        })
        return ctx



@method_decorator(login_required, name='dispatch')
class CoffeeStockDetailView(DetailView):
    model = CoffeeStock
    template_name = "pipeline/stock_detail.html"
    context_object_name = "stock"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["movements"] = self.object.movements.select_related("created_by").order_by("-created_at")
        ctx["available_green"] = get_stage_inventory(self.object, "green_received")
        ctx["available_roasted"] = get_stage_inventory(self.object, "roasted")
        ctx["available_ground"] = get_stage_inventory(self.object, "ground")
        return ctx

class VarietyDatalistMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["existing_varieties"] = CoffeeVariety.objects.filter(is_active=True).order_by("name")
        return context

@method_decorator(login_required, name='dispatch')
class CoffeeStockCreateView(
    RoleRequiredMixin,
    VarietyDatalistMixin,
    CreateView,
):
    allowed_roles = (User.Role.MANAGER, User.Role.PRODUCTION)
    model = CoffeeStock
    form_class = CoffeeStockIntakeForm
    template_name = "pipeline/stock_form.html"
    success_url = reverse_lazy("stock_list")

    def form_valid(self, form):
        result = record_intake(
            variety_name=form.cleaned_data["variety_name"],
            batch_data=form.batch_data(),
            quantity_received=form.cleaned_data["quantity_received"],
            user=current_user(self.request),
        )
        self.object = result.stock
        messages.success(self.request, result.message)
        return redirect(self.get_success_url())

@method_decorator(login_required, name='dispatch')
class CoffeeStockUpdateView(
    RoleRequiredMixin,
    VarietyDatalistMixin,
    UpdateView,
):
    allowed_roles = (User.Role.MANAGER, User.Role.PRODUCTION)
    model = CoffeeStock
    form_class = CoffeeStockForm
    template_name = "pipeline/stock_form.html"
    success_url = reverse_lazy("stock_list")

# ===================== SAMPLES =====================
@method_decorator(login_required, name='dispatch')
class SampleListView(ListView):
    allowed_roles =(User.Role.ACCOUNTS)
    model = Sample
    template_name = "pipeline/sample_list.html"
    context_object_name = "samples"

    def get_queryset(self):
        qs = Sample.objects.select_related("company", "coffee_stock__variety").order_by("-date_sent")
        qs, preset, today, start, end = apply_date_filters(self.request, qs, "date_sent")
        self._preset = preset
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["preset"] = getattr(self, "_preset", "this_month")
        return ctx

@method_decorator(login_required, name='dispatch')
class SampleDetailView(DetailView):
    allowed_roles =(User.Role.ACCOUNTS)
    model = Sample
    template_name = "pipeline/sample_detail.html"
    context_object_name = "sample"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["followup"], _ = Followup.objects.get_or_create(sample=self.object)
        return ctx

@method_decorator(login_required, name='dispatch')
class SampleCreateView(CreateView):
    allowed_roles =(User.Role.ACCOUNTS)
    model = Sample
    form_class = SampleForm
    template_name = "pipeline/sample_form.html"
    success_url = reverse_lazy("sample_list")

    def form_valid(self, form):
        sample_weight = form.instance.sample_weight
        with transaction.atomic():
            stock = CoffeeStock.objects.select_for_update().get(pk=form.instance.coffee_stock_id)
            roasted_available = get_stage_inventory(stock, "roasted")
            if roasted_available < sample_weight:
                form.add_error("sample_weight", "Not enough roasted coffee available.")
                return self.form_invalid(form)

            response = super().form_valid(form)

            StockMovement.objects.create(
                stock=stock,
                movement_type="sample",
                from_stage="roasted",
                quantity=sample_weight,
                reference=str(self.object.id),
                created_by=current_user(self.request),
            )

            company = self.object.company
            company.pipeline_stage = "sample_sent"
            company.save(update_fields=["pipeline_stage", "updated_at"])

            create_followup_for_sample(self.object)

        return response

@method_decorator(login_required, name='dispatch')
class SampleUpdateView(UpdateView):
    model = Sample
    form_class = SampleForm
    template_name = "pipeline/sample_form.html"
    success_url = reverse_lazy("sample_list")
    allowed_roles =(User.Role.ACCOUNTS)

@method_decorator(login_required, name='dispatch')
class SampleDeleteView(DeleteView):
    model = Sample
    template_name = "pipeline/sample_confirm_delete.html"
    success_url = reverse_lazy("sample_list")
    allowed_roles =(User.Role.ACCOUNTS)


# ===================== FOLLOW-UPS =====================
@method_decorator(login_required, name='dispatch')
class FollowupListView(ListView):
    model = Followup
    template_name = "pipeline/followup_list.html"
    context_object_name = "followups"
    allowed_roles =(User.Role.ACCOUNTS)

    def get_queryset(self):
        return (Followup.objects
                .select_related("sample__company", "sample__coffee_stock__variety")
                .order_by("-created_at"))

@method_decorator(login_required, name='dispatch')
class FollowupDetailView(DetailView):
    model = Followup
    template_name = "pipeline/followup_detail.html"
    context_object_name = "followup"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        if not self.object.is_converted_to_contract:
            ctx["contract_form"] = ContractForm()
        return ctx

@method_decorator(login_required, name='dispatch')
class MarkGuideSentView(View):
    def post(self, request, pk):
        followup = get_object_or_404(Followup, pk=pk)
        mark_guide_sent(followup)
        messages.success(request, "Day-3 guide marked as sent.")
        return redirect("followup_detail", pk=followup.pk)

@method_decorator(login_required, name='dispatch')
class MarkContractSentView(View):
    allowed_roles =(User.Role.ACCOUNTS)
    def post(self, request, pk):
        followup = get_object_or_404(Followup, pk=pk)
        mark_contract_sent(followup)
        messages.success(request, "Day-7 contract prompt marked as sent.")
        return redirect("followup_detail", pk=followup.pk)

@method_decorator(login_required, name='dispatch')
class ConvertToContractView(View):
    def post(self, request, pk):
        followup = get_object_or_404(Followup, pk=pk)
        form = ContractForm(request.POST)
        if form.is_valid():
            contract = convert_to_contract(
                followup=followup,
                volume_per_cycle_kg=form.cleaned_data["volume_per_cycle_kg"],
                price_per_kg=form.cleaned_data["price_per_kg"],
                delivery_frequency=form.cleaned_data["delivery_frequency"],
                signed_name=form.cleaned_data["signed_name"],
                user=current_user(request),
            )
            messages.success(request, f"Contract {contract.id} signed with {contract.company.name}.")
            return redirect("contract_detail", pk=contract.pk)
        for errors in form.errors.values():
            for err in errors:
                messages.error(request, err)
        return redirect("followup_detail", pk=followup.pk)


# ===================== CONTRACTS =====================
@method_decorator(login_required, name='dispatch')
class ContractListView(ListView):
    model = Contract
    template_name = "pipeline/contract_list.html"
    context_object_name = "contracts"
    allowed_roles =(User.Role.ACCOUNTS)

    def get_queryset(self):
        qs = Contract.objects.select_related("company", "sample").order_by("-signed_at")
        qs, preset, today, start, end = apply_date_filters(self.request, qs, "signed_at")
        self._preset = preset
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["preset"] = getattr(self, "_preset", "this_month")
        return ctx

@method_decorator(login_required, name='dispatch')
class ContractDetailView(DetailView):
    model = Contract
    template_name = "pipeline/contract_detail.html"
    context_object_name = "contract"
    allowed_roles =(User.Role.ACCOUNTS)


# ===================== API ENDPOINTS =====================

def get_variety_details(request):
    varieties = CoffeeVariety.objects.filter(is_active=True)
    variety_id = request.GET.get("id")
    name = (request.GET.get("name") or "").strip()
    if variety_id:
        variety = varieties.filter(pk=variety_id).first()
    elif name:
        variety = varieties.filter(name__iexact=name).first()
    else:
        variety = None
    if variety is None:
        return JsonResponse({"success": False})
    return JsonResponse({
        "success": True,
        "name": variety.name,
        "coffee_type": variety.default_coffee_type,
        "grade": variety.default_grade,
        "source": variety.default_source,
        "process": variety.default_process,
        "foreign_smell": variety.default_foreign_smell,
    })


def stock_stage_inventory_api(request, pk):
    """JSON snapshot of a batch's quantity at every stage powers the processing form."""
    stock = get_object_or_404(CoffeeStock, pk=pk)
    return JsonResponse({
        "green_received": float(get_stage_inventory(stock, "green_received")),
        "roasted": float(get_stage_inventory(stock, "roasted")),
        "ground": float(get_stage_inventory(stock, "ground")),
        "available": float(stock.quantity_available),
    })

from .utils.util import apply_date_filters

@method_decorator(login_required, name='dispatch')
class StockMovementListView(ListView):
    model = StockMovement
    template_name = "pipeline/stock_movement_list.html"
    context_object_name = "movements"
    paginate_by = 50
    allowed_roles =(User.Role.ACCOUNTS, User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN, User.Role.CASHIER)

    def get_queryset(self):
        queryset = (
            StockMovement.objects
            .select_related("stock__variety", "created_by")
            .order_by("-created_at")
        )

        queryset, preset, today, start, end = apply_date_filters(
            self.request,
            queryset,
            "created_at",
        )

        self._preset = preset
        self._start = start
        self._end = end

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        preset = getattr(self, "_preset", "this_month")
        start = getattr(self, "_start", None)
        end = getattr(self, "_end", None)

        context["preset"] = preset
        context["start_date"] = start
        context["end_date"] = end

        # The shared report filter expects period.start_date/end_date
        context["period"] = {
            "start_date": start,
            "end_date": end,
        }

        return context

@method_decorator(login_required, name='dispatch')
class DashboardView(TemplateView):
    template_name = "pipeline/dashboard.html"
    allowed_roles =(User.Role.ACCOUNTS, User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        stocks = (
            CoffeeStock.objects
            .select_related("variety")
            .prefetch_related("movements")
        )

        movements = (
            StockMovement.objects
            .select_related(
                "stock",
                "stock__variety",
                "created_by",
            )
        )

        context["stocks"] = stocks
        context["recent_movements"] = movements[:10]

        context["total_stock"] = sum(
            stock.quantity_available
            for stock in stocks
        )

        context["green_stock"] = sum(
            stock.quantity_green
            for stock in stocks
        )

        context["roasted_stock"] = sum(
            stock.quantity_roasted
            for stock in stocks
        )

        context["ground_stock"] = sum(
            stock.quantity_ground
            for stock in stocks
        )

        packaged_inventory = list(PackagedInventory.objects.select_related("product__blend", "product__pack_size"))
        context["packaged_stock"] = sum(item.available for item in packaged_inventory)
        context["packaged_inventory"] = packaged_inventory

        context["low_stock"] = [
            stock
            for stock in stocks
            if stock.is_low_stock
        ]

        context["out_of_stock"] = [
            stock
            for stock in stocks
            if stock.quantity_available <= 0
        ]

        return context


def low_stock_list(request):
    stocks = get_stock_rows_with_cached_inventory(
        CoffeeStock.objects.select_related("variety")
    )
    low_stocks = [s for s in stocks if s.quantity_available <= s.reorder_level]
    # Out-of-stock first, then by lowest available
    low_stocks.sort(key=lambda s: (s.quantity_available > 0, s.quantity_available))

    return render(request, "pipeline/low_stock_list.html", {
        "low_stocks": low_stocks,
        "low_stock_count": len(low_stocks),
    })


# PROCESS STOCK VIEW
@method_decorator(login_required, name='dispatch')
class ProcessingWorkspaceView(RoleRequiredMixin, View):
    allowed_roles = (
        User.Role.MANAGER,
        User.Role.ADMIN,
        User.Role.PRODUCTION
    )

    template_name = "pipeline/processing_workspace.html"
    def get(self, request):
        stocks = get_stock_rows_with_cached_inventory(
            CoffeeStock.objects
            .select_related("variety")
            .order_by("variety__name", "batch_number")
        )

        open_runs = (
            ProcessingRun.objects
            .filter(status="open")
            .select_related("stock", "stock__variety")
            .order_by("-issued_at")
        )

        return render(
            request,
            self.template_name,
            {
                "stocks": stocks,
                "open_runs": open_runs,
            },
        )

@method_decorator(login_required, name='dispatch')
class IssueProcessingRunView(RoleRequiredMixin, View):
    """Step 1: Called when coffee is taken and loaded into the machinery."""
    allowed_roles = (User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN)

    def post(self, request, pk):
        stock = get_object_or_404(CoffeeStock, pk=pk)
        process_type = request.POST.get("process_type") # 'roasting' or 'grinding'
        input_qty = request.POST.get("input_quantity")

        if not input_qty or float(input_qty) <= 0:
            messages.error(request, "Please enter a valid input quantity.")
            return redirect("processing_run_list")

        try:
            # Open the processing run in the system (Leaves status='open')
            result = issue_for_processing(
                stock=stock,
                process_type=process_type,
                input_quantity=float(input_qty),
                user=request.user,
                notes=request.POST.get("notes", "")
            )
            messages.success(request, f"Batch {stock.batch_number} successfully loaded into the {process_type} pipeline.")
        except Exception as exc:
            messages.error(request, str(exc))

        return redirect("processing_workspace")

@method_decorator(login_required, name='dispatch')
class CompleteProcessingRunView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.PRODUCTION)

    def post(self, request, pk):
        run = get_object_or_404(ProcessingRun.objects.select_related("stock"), pk=pk)
        user = request.user
        notes = request.POST.get("notes", "")

        try:
            if run.process_type == "roasting":
                # Roasting outputs bulk roasted coffee; roasting loss (chaff/moisture) is calculated automatically
                output_qty = request.POST.get("output_quantity") or request.POST.get("good_quantity") or "0"
                
                completed_run, roasting_loss = complete_roasting(
                    processing_run=run,
                    output_quantity=output_qty,
                    user=user,
                    notes=notes,
                )
                messages.success(
                    request,
                    f"Roasting complete: {completed_run.output_quantity} kg roasted output registered "
                    f"({roasting_loss:.2f} kg roasting loss)."
                )

            elif run.process_type == "sorting":
                # Sorting is where quakers (bad beans) are separated from good roasted coffee
                good_qty = request.POST.get("good_quantity") or request.POST.get("output_quantity") or "0"
                quaker_qty = request.POST.get("quaker_quantity") or request.POST.get("bad_quantity") or "0"
                
                completed_run = complete_sorting(
                    processing_run=run,
                    good_quantity=good_qty,
                    quaker_quantity=quaker_qty,
                    user=user,
                    notes=notes,
                )
                messages.success(
                    request, 
                    f"Sorting complete: {completed_run.output_quantity} kg good coffee & "
                    f"{completed_run.secondary_output_quantity} kg quakers registered."
                )

            elif run.process_type == "grinding":
                output_qty = request.POST.get("output_quantity") or "0"
                completed_run, _ = complete_grinding(
                    processing_run=run,
                    output_quantity=output_qty,
                    user=user,
                    notes=notes,
                )
                messages.success(
                    request, 
                    f"Grinding complete: {completed_run.output_quantity} kg ground coffee produced."
                )

        except Exception as exc:
            messages.error(request, str(exc))

        return redirect("processing_workspace")

from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.views.generic import ListView

from django.utils import timezone
from django.utils.dateparse import parse_date


@method_decorator(login_required, name="dispatch")
class PackReleaseListView(InventoryRoleRequiredMixin, ListView):
    model = PackRelease
    template_name = "pipeline/pack_release_list.html"
    context_object_name = "releases"
    ordering = ["-released_at"]
    paginate_by = 25

    def get_queryset(self):
        queryset = super().get_queryset()

        today = timezone.localdate()
        preset = self.request.GET.get("period", "overall").strip()

        start_date = None
        end_date = None
        date_filter_error = ""

        if preset == "today":
            start_date = today
            end_date = today

        elif preset == "yesterday":
            start_date = today - timedelta(days=1)
            end_date = start_date

        elif preset == "this_week":
            start_date = today - timedelta(days=today.weekday())
            end_date = start_date + timedelta(days=6)

        elif preset == "this_month":
            start_date = today.replace(day=1)

            # Find the first day of the next month.
            next_month = (
                start_date.replace(day=28) + timedelta(days=4)
            ).replace(day=1)

            end_date = next_month - timedelta(days=1)

        elif preset == "custom":
            start_date = parse_date(
                self.request.GET.get("start_date", "")
            )
            end_date = parse_date(
                self.request.GET.get("end_date", "")
            )

            if (
                start_date is not None
                and end_date is not None
                and start_date > end_date
            ):
                date_filter_error = (
                    "The start date cannot be later than the end date."
                )

        elif preset != "overall":
            # Unknown preset: safely fall back to the complete ledger.
            preset = "overall"

        self.preset = preset
        self.period = {
            "start_date": start_date,
            "end_date": end_date,
        }
        self.date_filter_error = date_filter_error

        # Apply filters to the actual records shown in the ledger.
        # A custom range may contain only a start or only an end date.
        if not date_filter_error:
            if start_date is not None:
                queryset = queryset.filter(
                    released_at__date__gte=start_date
                )

            if end_date is not None:
                queryset = queryset.filter(
                    released_at__date__lte=end_date
                )

        return queryset.select_related(
            "product__blend",
            "product__pack_size",
            "released_to",
            "request_item__request",
        ).order_by("-released_at")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context["preset"] = getattr(self, "preset", "overall")
        context["period"] = getattr(
            self,
            "period",
            {"start_date": None, "end_date": None},
        )
        context["date_filter_error"] = getattr(
            self,
            "date_filter_error",
            "",
        )

        return context
    
# PACKAGED INVENTORY VIEWS
@method_decorator(login_required, name="dispatch")
class PackagedInventoryListView(InventoryRoleRequiredMixin, ListView):
    model = PackagedInventory
    template_name = "pipeline/packaged_inventory_list.html"
    context_object_name = "inventory"
    allowed_roles = (
        User.Role.ACCOUNTS,
        User.Role.MANAGER,
        User.Role.ADMIN,
        User.Role.CASHIER,
        User.Role.PRODUCTION,
    )

    
    def get_queryset(self):
        queryset = annotate_packaged_inventory(
            PackagedInventory.objects.select_related(
                "product__blend",
                "product__pack_size",
            )
        )

        search = self.request.GET.get("q", "").strip()

        if search:
            queryset = queryset.filter(
                Q(product__blend__name__icontains=search)
                | Q(product__form__icontains=search)
                | Q(product__pack_size__label__icontains=search)
            )

        return queryset.order_by(
            "available",
            "product__blend__name",
            "product_id",
        )


    def post(self, request, *args, **kwargs):
        # GET access remains available to existing inventory roles, but only an
        # ADMIN may submit either packaged-stock adjustment action.
        is_admin = (
    request.user.is_superuser
    or request.user.role == User.Role.ADMIN
)

        is_production_manager = (
            request.user.role == User.Role.PRODUCTION
        )

        if not (is_admin or is_production_manager):
            return HttpResponseForbidden(
                "You do not have permission to adjust packaged stock."
            )

        action = request.POST.get("stock_adjustment_action", "")
        reason = request.POST.get("reason", "").strip()

        try:
            if action == "set_count":
                product_id = request.POST.get("product_id", "").strip()
                if not product_id:
                    raise ValidationError("Select a packaged product.")

                product = PackagedProduct.objects.get(pk=product_id)
                adjustment = set_packaged_stock_count(
                    product=product,
                    counted_quantity=request.POST.get("counted_quantity", ""),
                    reason=reason,
                    user=request.user,
                )
                if adjustment is None:
                    messages.info(
                        request,
                        f"{product} was already at that balance; no adjustment was needed.",
                    )
                else:
                    messages.success(
                        request,
                        f"{product} adjusted from {adjustment.previous_quantity} "
                        f"to {adjustment.counted_quantity} packs. The adjustment is recorded.",
                    )

            elif action == "reset_all_zero":
                if request.POST.get("confirm_reset_all") != "yes":
                    raise ValidationError(
                        "Confirm the bulk reset before submitting it."
                    )
                adjusted_count = reset_packaged_stock_to_zero(
                    reason=reason,
                    user=request.user,
                )
                if adjusted_count:
                    messages.success(
                        request,
                        f"Stock was reset to zero for {adjusted_count} packaged SKU(s). "
                        "Production, releases, returns and prior adjustments were retained.",
                    )
                else:
                    messages.info(
                        request,
                        "All listed packaged-stock balances were already zero; no adjustments were needed.",
                    )
            else:
                raise ValidationError("Choose a valid packaged-stock adjustment action.")

        except (ValidationError, ValueError, TypeError, PackagedProduct.DoesNotExist) as exc:
            if isinstance(exc, ValidationError):
                error_message = "; ".join(str(message) for message in exc.messages)
            else:
                error_message = str(exc)
            messages.error(request, error_message or "The stock adjustment could not be saved.")

        return redirect(request.get_full_path())

    

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        # KPIs cover the entire inventory, not just the current page.
        all_inventory = annotate_packaged_inventory(
            PackagedInventory.objects.all()
        )

        totals = all_inventory.aggregate(
            total_available=Sum("available_balance"),
            total_released=Sum("released_total"),
            total_returned=Sum("returned_total"),
        )

        ctx["active_sku_count"] = PackagedProduct.objects.filter(
            is_active=True
        ).count()

        ctx["total_available"] = totals["total_available"] or 0
        ctx["total_released"] = totals["total_released"] or 0
        ctx["total_returned"] = totals["total_returned"] or 0

        ctx["search_query"] = self.request.GET.get("q", "").strip()

        return ctx



from django.shortcuts import get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.views import View

@method_decorator(login_required, name='dispatch')
class InitializeOrRestockProductView(View):
    def post(self, request, product_id):
        product = get_object_or_404(PackagedProduct, id=product_id)
        quantity_to_add = int(request.POST.get('quantity', 0))

        # Get or create the PackagedInventory row for this master product
        inventory_item, created = PackagedInventory.objects.get_or_create(
            product=product,
            defaults={'some_initial_field': 0} # Adjust defaults if your model requires them
        )

        # Add your stock calculation logic here (depending on how you recorded it yesterday)
        # For example, if you create a transaction log or update a field:
        # inventory_item.add_stock(quantity_to_add) 
        # inventory_item.save()

        messages.success(request, f"Successfully stocked {quantity_to_add} units for {product}.")
        return redirect('packaged_inventory_list') # Replace with your actual list URL name

from django.utils.decorators import method_decorator
from django.contrib.auth.decorators import login_required

@method_decorator(login_required, name='dispatch')
class InitializeUnlistedStockView(View):
    def post(self, request):
        product_id = request.POST.get('product_id')
        product = get_object_or_404(PackagedProduct, pk=product_id)
        
        # Create the inventory record so it appears on the active list
        inventory_item, created = PackagedInventory.objects.get_or_create(
            product=product
        )
        
        if created:
            messages.success(request, f"Successfully added {product} to your packaged inventory list.")
        else:
            messages.info(request, f"{product} is already on your inventory list.")
            
        return redirect('packaged_inventory_list')
    

@method_decorator(login_required, name='dispatch')
class PackagedProductDetailView(InventoryRoleRequiredMixin, DetailView):
    model = PackagedProduct
    template_name = "pipeline/packaged_product_detail.html"
    context_object_name = "product"
    allowed_roles = (User.Role.ACCOUNTS, User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        product = self.object
        
        inventory, _ = PackagedInventory.objects.get_or_create(product=product)
        ctx["inventory"] = inventory
        
        # Pass available stocks for the quick packaging card modal
        ctx["stocks"] = CoffeeStock.objects.select_related("variety").order_by("-batch_number")
        
        ctx["packaging_runs"] = (
            PackagingRun.objects
            .filter(
                Q(product=product, outputs__isnull=True)
                | Q(outputs__product=product)
            )
            .distinct()
            .select_related(
                "stock",
                "stock__variety",
                "product__blend",
                "product__pack_size",
            )
            .prefetch_related(
                "inputs__stock__variety",
                "outputs__product__blend",
                "outputs__product__pack_size",
            )
            .order_by("-issued_at")
        )
        
        release_queryset = (
    PackRelease.objects
    .filter(product=product)
    .select_related("product")
    .prefetch_related("returns")
    .order_by("-released_at", "-pk")
)

        release_paginator = Paginator(release_queryset, 50)

        ctx["releases"] = release_paginator.get_page(
            self.request.GET.get("release_page")
        )
        
        return ctx

# this one is the one that makes it possiblke to record the stock with just one button
#by linking input and output
@method_decorator(login_required, name="dispatch")
class QuickRecordPackagingView(InventoryRoleRequiredMixin, View):
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.ACCOUNTS, User.Role.PRODUCTION)

    def post(self, request, pk):
        product = get_object_or_404(PackagedProduct, pk=pk)
        stock_id = request.POST.get("stock_id")
        raw_packs = request.POST.get("packs_produced")
        notes = request.POST.get("notes", "").strip()

        try:
            stock = CoffeeStock.objects.get(pk=int(stock_id))
            packs_produced = int(raw_packs)
        except (ValueError, TypeError, CoffeeStock.DoesNotExist):
            messages.error(request, "Please select a valid source batch and enter a valid pack count.")
            return redirect("packaged_product_detail", pk=product.pk)

        # Automatically determine stage based on product form ("beans" -> "roasted", else "ground")
        source_stage = "roasted" if product.form == "beans" else "ground"
        
        # Calculate input kg required: (kg_per_pack * packs_produced)
        input_kg = product.kg_per_pack * packs_produced

        try:
            run = execute_packaging_run(
                stock=stock,
                product=product,
                source_stage=source_stage,
                input_kg=input_kg,
                packs_produced=packs_produced,
                user=request.user,
                notes=notes,
            )
            messages.success(
                request,
                f"Successfully recorded packaging of {packs_produced} packs ({input_kg} kg deducted from batch {stock.batch_number})."
            )
        except (ValidationError, ValueError) as exc:
            msg = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, msg)

        return redirect("packaged_product_detail", pk=product.pk)


@method_decorator(login_required, name="dispatch")
class ReceivePackagedStockView(InventoryRoleRequiredMixin, View):
    allowed_roles = (
        User.Role.MANAGER,
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
        User.Role.PRODUCTION,
    )

    def post(self, request, pk):
        product = get_object_or_404(PackagedProduct, pk=pk)

        quantity = request.POST.get("quantity")
        notes = request.POST.get("notes", "").strip()

        try:
            receipt = receive_packaged_stock(
                product=product,
                quantity=quantity,
                user=request.user,
                notes=notes,
            )

            messages.success(
                request,
                f"Successfully received {receipt.quantity} packs of {product} from the store.",
            )

        except (ValidationError, ValueError) as exc:
            msg = (
                "; ".join(exc.messages)
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            messages.error(request, msg)

        return redirect("packaged_product_detail", pk=product.pk)
    

@method_decorator(login_required, name='dispatch')
class PackagedProductCreateView(InventoryRoleRequiredMixin, View):
    template_name = "pipeline/packaged_product_form.html"
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.PRODUCTION)

    def get(self, request):
        formset = PackagedProductFormSet(prefix="variants")
        existing_blends = Blend.objects.all()
        return render(request, self.template_name, {
            "formset": formset,
            "existing_blends": existing_blends
        })

    def post(self, request):
        formset = PackagedProductFormSet(request.POST, prefix="variants")
        blend_name = request.POST.get("blend_input", "").strip()
        existing_blends = Blend.objects.all()

        if not blend_name:
            messages.error(request, "Blend name is required.")
            return render(request, self.template_name, {"formset": formset, "existing_blends": existing_blends})

        if formset.is_valid():
            with transaction.atomic():
                blend, _ = Blend.objects.get_or_create(name=blend_name)
                
                created_count = 0
                for form in formset:
                    if form.cleaned_data and not form.cleaned_data.get("DELETE", False):
                        grams = form.cleaned_data["grams"]
                        form_choice = form.cleaned_data["form_type"]
                        price = form.cleaned_data["selling_price"]
                        is_sachet = form.cleaned_data["is_sachet"]
                        
                        # 🎯 AUTO-CREATE PACK SIZE ON THE FLY IF IT DOESN'T EXIST YET
                        label = f"{grams}g" if grams < 1000 else f"{grams // 1000}kg"
                        if is_sachet:
                            label = f"Sachet ({grams}g)"

                        pack_size, _ = PackSize.objects.get_or_create(
                            grams=grams,
                            is_sachet=is_sachet,
                            defaults={"label": label, "is_active": True}
                        )

                        # Create or update the packaged product variant
                        PackagedProduct.objects.update_or_create(
                            blend=blend,
                            pack_size=pack_size,
                            form=form_choice,
                            defaults={"selling_price": price, "is_active": True}
                        )
                        created_count += 1

                messages.success(request, f"Successfully saved {created_count} product variant(s) for {blend.name}.")
                return redirect("packaged_inventory_list")

        return render(request, self.template_name, {"formset": formset, "existing_blends": existing_blends})


from django.views.generic import TemplateView, View

class SingleItemReturnForm(forms.Form):
    release_id = forms.IntegerField(widget=forms.HiddenInput())
    packs_returned = forms.IntegerField(
        min_value=0, 
        required=True,
        widget=forms.NumberInput(attrs={'value': 0})
    )
    condition = forms.ChoiceField(
        choices=(("good", "Good Condition"), ("damaged", "Damaged Pack")),
        initial="good"
    )

# Open web/views.py and update these specific methods inside PackReturnCreateView:

ReturnItemFormSet = formset_factory(SingleItemReturnForm, extra=0)

@method_decorator(login_required, name='dispatch')

class PackReturnCreateView(InventoryRoleRequiredMixin, TemplateView):
    template_name = "pipeline/pack_return_form.html"
    allowed_roles = (User.Role.CASHIER, User.Role.ADMIN, User.Role.ACCOUNTS)

    def get_release_from_url(self):
        release = get_object_or_404(
            PackRelease.objects.select_related(
                "product__blend",
                "product__pack_size",
                "released_to",
                "request_item__request",
                "branch",
            ),
            pk=self.kwargs["pk"],
        )
        return release

    def get_order(self):
        release = self.get_release_from_url()
        if release.purpose == "display":
            # Return a pseudo-order object or the branch/company for consignment context
            return release.branch
        if release.request_item_id and release.request_item.request_id:
            return release.request_item.request
        raise ValidationError(
            "This release batch is not tied to a valid order or branch."
        )

    def _get_releases(self, order):
        # If it's a consignment branch, fetch its display releases
        if hasattr(order, 'branch_name'): # checks if order is a CompanyBranch
            return list(
                PackRelease.objects.filter(branch=order, purpose='display')
                .select_related("product__blend", "product__pack_size", "released_to")
                .order_by("product__blend__name", "product__pack_size__grams", "pk")
            )
        # Otherwise, handle normal warehouse stock requests
        return list(
            PackRelease.objects.filter(request_item__request=order)
            .select_related("product__blend", "product__pack_size", "released_to")
            .order_by("product__blend__name", "product__pack_size__grams", "pk")
        )

    def get_order(self):
        release = self.get_release_from_url()
        if release.request_item_id and release.request_item.request_id:
            return release.request_item.request
        raise ValidationError(
            "This release batch is not tied to a valid master Stock Request order."
        )

    def _get_releases(self, order):
        return list(
            PackRelease.objects.filter(request_item__request=order)
            .select_related("product__blend", "product__pack_size", "released_to")
            .order_by("product__blend__name", "product__pack_size__grams", "pk")
        )
    

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        order = self.get_order()
        releases = self._get_releases(order)
        active_releases = [release for release in releases if release.packs_returnable > 0]

        initial_data = [
            {
                "release_id": release.pk,
                "packs_returned": 0,
                "condition": "good",
            }
            for release in active_releases
        ]

        if self.request.method == "POST":
            formset = ReturnItemFormSet(self.request.POST)
        else:
            formset = ReturnItemFormSet(initial=initial_data)

        context.update(
            {
                "order": order,
                "formset": formset,
                "form_release_pairs": zip(formset, active_releases),
                "active_releases": active_releases,
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        """
        🎯 PROCESS CUSTOM TEMPLATE FIELDS DIRECTLY (No Formset Required)
        """
        order = self.get_order()
        releases = self._get_releases(order)
        release_map = {str(release.pk): release for release in releases}
        
        # 1. Fetch the list of checked row IDs from the checklist checkboxes
        selected_ids = request.POST.getlist("selected_items")
        selections = []
        
        # 2. Extract values directly using your exact HTML field names
        for r_id in selected_ids:
            release = release_map.get(str(r_id))
            if not release:
                continue
                
            # Read your custom HTML input names: qty_XX and condition_XX
            qty_raw = request.POST.get(f"qty_{r_id}", "0")
            condition_raw = request.POST.get(f"condition_{r_id}", "good")
            
            try:
                qty = int(qty_raw)
            except (ValueError, TypeError):
                qty = 0
                
            if qty <= 0:
                messages.error(request, f"Please enter a valid return quantity for {release.product.blend.name}.")
                return self.render_to_response(self.get_context_data())
                
            max_returnable = release.packs_returnable
            if qty > max_returnable:
                messages.error(request, f"Only {max_returnable} packs of {release.product.blend.name} are currently eligible for return.")
                return self.render_to_response(self.get_context_data())
                
            # Pack payload exactly how your confirmation and review views expect them
            selections.append({
                "release_id": release.pk,
                "product": f"{release.product.blend.name} ({release.product.pack_size.label})",
                "quantity": qty,
                "condition": condition_raw,
                "max": max_returnable,
                "unit_price": str(release.selling_price),
                "value": str(qty * release.selling_price),
            })
            
        if not selections:
            messages.error(request, "Select at least one unsold product that has physically returned to the warehouse.")
            return self.render_to_response(self.get_context_data())
            
        # 3. Cache the verified payload into the session and redirect cleanly to Stage 2
        import uuid
        token = uuid.uuid4().hex
        request.session[f"return_review:{token}"] = {
            "order_id": order.pk,
            "selections": selections,
            "submitted_by": request.user.pk,
        }
        request.session.modified = True
        
        return redirect("pack_return_confirm", token=token)


from django.shortcuts import redirect
from web.models import User

def redirect_after_return_submission(user):
    """
    Routes users to role-specific destinations after submitting a return.
    """
    role = getattr(user, "role", None)

    if role == User.Role.SALES:
        return redirect("order_queue")
    elif role == User.Role.ADMIN:
        return redirect("admin_dashboard")
    elif role == User.Role.ACCOUNTS:
        return redirect("admin_dashboard")  # or "credt_control_ledger"
    elif role == User.Role.MANAGER:
        return redirect("inventory_dashboard")
    
    # Fallback default route
    return redirect("order_queue")

@method_decorator(login_required, name='dispatch')
class PackReturnConfirmationView(InventoryRoleRequiredMixin, TemplateView):
    template_name = "pipeline/pack_return_confirmation.html"
    allowed_roles = (User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN, User.Role.CASHIER, User.Role.ACCOUNTS)

    def get_payload(self, token):
        payload = self.request.session.get(f"return_review:{token}")
        if not payload:
            raise ValidationError(
                "This return review has expired. Please build the return worksheet again."
            )
        return payload

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        payload = self.get_payload(self.kwargs["token"])
        order = get_object_or_404(StockRequest, pk=payload["order_id"])
        context.update(
            {
                "order": order,
                "token": self.kwargs["token"],
                "selections": payload["selections"],
                "total_packs": sum(item["quantity"] for item in payload["selections"]),
                "total_value": sum(
                    (Decimal(item["value"]) for item in payload["selections"]),
                    Decimal("0.00"),
                ),
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        token = self.kwargs["token"]
        payload = self.get_payload(token)

        if request.POST.get("action") == "cancel":
            request.session.pop(f"return_review:{token}", None)
            return redirect(
                "pack_return_form",
                pk=self._first_release_for_order(payload["order_id"]),
            )

        if request.POST.get("action") != "confirm":
            return redirect("order_queue", token=token)

        order_id = payload["order_id"]
        selections = payload["selections"]

        with transaction.atomic():
            for item in selections:
                release = get_object_or_404(
                    PackRelease.objects.select_for_update(),
                    pk=item["release_id"],
                    request_item__request_id=order_id,
                )

            #    if release.purpose == "display":
             #       raise PermissionDenied(
              #          "Display/consignment stock cannot be returned through "
               #         "the ordinary warehouse return workflow."
                #    )

                # Revalidate against sold + approved + pending quantities immediately
                # before creating the pending row.
                if item["quantity"] > release.packs_returnable:
                    raise ValidationError(
                        f"The returnable quantity for {release.product} changed. Re-open the worksheet."
                    )

                PackReturn.objects.create(
                    release=release,
                    packs_returned=int(item["quantity"]),
                    condition=item["condition"],
                    disposition="accepted",
                    status="pending_approval",
                    submitted_by=request.user,
                    returned_at=timezone.now(),
                    reason="Un-sold stock returned to warehouse",
                    notes="Submitted from return confirmation worksheet.",
                )

        request.session.pop(f"return_review:{token}", None)
        messages.success(
            request,
            "Return submitted for approval. No stock or account balance has changed yet.",
        )
        return redirect_after_return_submission(self.request.user)

    @staticmethod
    def _first_release_for_order(order_id):
        release = (
            PackRelease.objects.filter(request_item__request_id=order_id)
            .order_by("pk")
            .first()
        )
        return release.pk if release else None

@method_decorator(login_required, name='dispatch')
class PackReturnApproveView(InventoryRoleRequiredMixin, View):
    allowed_roles = (
        User.Role.MANAGER,
        User.Role.ADMIN,
        User.Role.PRODUCTION,
        
    )

    @transaction.atomic
    def post(self, request, pk, *args, **kwargs):
        return_item = get_object_or_404(PackReturn, pk=pk)
        action = request.POST.get("action")

        try:
            if action == "approve":
                # Ensure the helper gets called cleanly
                approve_existing_pack_return(return_item=return_item, user=request.user)
                messages.success(
                    request,
                    f"Return #{return_item.pk} approved. Stock restored to warehouse.",
                )
            elif action == "reject":
                locked = PackReturn.objects.select_for_update().get(pk=return_item.pk)
                if locked.status != "pending_approval":
                    raise ValidationError("This return has already been processed.")
                
                locked.status = "rejected"
                locked.approved_by = request.user
                locked.approved_at = timezone.now()
                locked.rejection_reason = request.POST.get("rejection_reason", "Rejected by manager.")
                locked.save(
                    update_fields=[
                        "status",
                        "approved_by",
                        "approved_at",
                        "rejection_reason",
                    ]
                )
                messages.warning(request, f"Return #{return_item.pk} rejected.")
            else:
                messages.error(request, "Invalid action submitted.")

        except ValidationError as exc:
            # Clean extraction of ValidationError messages
            error_msg = exc.messages[0] if hasattr(exc, 'messages') else str(exc)
            messages.error(request, error_msg)
        except Exception as e:
            messages.error(request, f"An unexpected error occurred: {str(e)}")

        return redirect("pending_return_approvals")  

    
@method_decorator(login_required, name='dispatch')
class PendingReturnApprovalListView(InventoryRoleRequiredMixin, ListView):
    template_name = "pipeline/pack_return_approval_list.html"
    context_object_name = "pending_returns"
    allowed_roles = (
        User.Role.MANAGER,
        User.Role.CASHIER,
        User.Role.ADMIN,
        User.Role.PRODUCTION
    )

    def get_queryset(self):
        return (
            PackReturn.objects
            .filter(status="pending_approval")
            .select_related(
                "release__product__blend",
                "release__product__pack_size",
                "release__released_to",
                "release__branch__company", # Added to support consignment branches cleanly
                "release__request_item__request__company",
                "submitted_by",
            )
            .order_by("returned_at")
        )

@method_decorator(login_required, name='dispatch')
class RecordInstallmentPaymentView(RoleRequiredMixin, CreateView):
    """
    Dedicated view class to record incoming payment collections (Cash/MoMo)
    against an outstanding salesperson credit balance.
    """
    model = PaymentReceipt
    template_name = "pipeline/record_payment_form.html"
    fields = ["amount", "payment_method", "payment_reference", "notes"] 
    allowed_roles = (
        User.Role.CASHIER,
        User.Role.ACCOUNTS,
        User.Role.ADMIN,
    )
    success_url = reverse_lazy("credit_control_ledger") 

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        release = get_object_or_404(PackRelease, pk=self.kwargs["pk"])
        
        # Calculate dynamic fallback valuation metrics context safely
        if hasattr(release, "stock_value") and release.stock_value:
            calculated_total_value = release.stock_value
        elif hasattr(release, "gross_amount") and release.gross_amount:
            calculated_total_value = release.gross_amount
        else:
            calculated_total_value = Decimal(release.packs_out) * release.selling_price

        ctx.update({
            "release": release,
            "calculated_total_value": calculated_total_value,
        })
        return ctx

    # 🛡️ THE CRITICAL INTERCEPTION STEP: This method must be named EXACTLY form_valid
    def form_valid(self, form):
        with transaction.atomic():
            release = get_object_or_404(
                PackRelease.objects.select_for_update(), pk=self.kwargs['pk']
            )
            try:
                payment = record_installment_payment(
                    release=release,
                    amount=form.cleaned_data["amount"],
                    method=form.cleaned_data["payment_method"],
                    payment_reference=form.cleaned_data.get("payment_reference", ""),
                    collected_by=self.request.user,
                    notes=form.cleaned_data.get("notes", ""),
                )
            except ValidationError as exc:
                form.add_error(None, exc)
                return self.form_invalid(form)
        messages.success(self.request, f'Installment of UGX {payment.amount:,.0f} recorded.')
        return redirect(self.success_url)


@method_decorator(login_required, name='dispatch')
class CashLedgerListView(RoleRequiredMixin, ListView):
    """
    Central financial control screen.

   Cashiers collect money.
    Accounts can review/manage collections.
    Managers and Admins retain oversight.
    """


    model = PackRelease
    template_name = "pipeline/credit_control_ledger.html"
    context_object_name = "releases"

    allowed_roles = (
        User.Role.CASHIER,
        User.Role.ACCOUNTS,
        User.Role.ADMIN,
    )

    def get_queryset(self):
        from .utils.util import apply_date_filters

        qs = (
            PackRelease.objects
            .select_related(
                "product",
                "product__blend",
                "product__pack_size",
                "released_to",
            )
            .prefetch_related(
                "payments",
                "returns",
            )
            .order_by("-released_at")
        )

        # Apply timeline filter
        qs, preset, today, start, end = apply_date_filters(
            self.request,
            qs,
            "released_at",
        )

        self._preset = preset

        # Active debtors / historical records
        self._view_scope = self.request.GET.get(
            "scope",
            "active",
        )

        if self._view_scope == "active":
            qs = [
                release
                for release in qs
                if release.outstanding_balance > 0
            ]

        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        from .utils.util import apply_date_filters

        # ---------------------------------------------------------
        # ALL RELEASES FOR THE SELECTED TIMELINE
        # Used for the summary cards.
        # ---------------------------------------------------------
        all_records_qs = (
            PackRelease.objects
            .select_related(
                "product",
                "product__blend",
                "product__pack_size",
                "released_to",
            )
            .prefetch_related(
                "payments",
                "returns",
            )
            .order_by("-released_at")
        )

        all_records_qs, _, _, _, _ = apply_date_filters(
            self.request,
            all_records_qs,
            "released_at",
        )

        all_records = list(all_records_qs)

        # SUMMARY CARDS

        # Gross value of all stock dispatched
        total_value_issued = sum(
            release.gross_amount
            for release in all_records
            if not release.is_stock_transfer
        )

        # All payments collected
        total_collected_revenue = sum(
            release.total_amount_paid
            for release in all_records
        )

        # Remaining amount owed
        total_outstanding_debt = sum(
            release.outstanding_balance
            for release in all_records
        )

        # Active debts
        active_debts = [
            release
            for release in all_records
            if release.outstanding_balance > 0
        ]

        ctx.update({
            "preset": getattr(
                self,
                "_preset",
                self.request.GET.get(
                    "preset",
                    "this_month",
                ),
            ),

            "view_scope": getattr(
                self,
                "_view_scope",
                self.request.GET.get(
                    "scope",
                    "active",
                ),
            ),

            "total_value_issued": total_value_issued,
            "total_collected_revenue": total_collected_revenue,
            "total_outstanding_debt": total_outstanding_debt,

            "active_debts": active_debts,
        })

        return ctx

@method_decorator(login_required, name='dispatch')
class CancelStockRequestView(RoleRequiredMixin, View):
    """
    Completely isolated view to handle order cancellations safely 
    without impacting any fulfillment or packaging code paths.
    """
    allowed_roles = (User.Role.MANAGER, User.Role.PRODUCTION, User.Role.ADMIN)

    def post(self, request, pk):
        # Fetch the request
        stock_request = get_object_or_404(StockRequest, pk=pk)
        
        # Atomically alter the status to cancelled
        stock_request.status = "cancelled"
        stock_request.save(update_fields=["status"])
        
        messages.error(request, f"Stock request ticket {stock_request.short_number} has been cancelled and removed from the active queue.")
        return redirect("consignment_list")


from decimal import Decimal
from django.db.models import F, Sum, ExpressionWrapper, DecimalField
from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.views.generic import ListView



@method_decorator(login_required, name="dispatch")
class CreditControlLedgerView(RoleRequiredMixin, ListView):
    model = PackRelease
    template_name = "pipeline/credit_control_ledger.html"
    context_object_name = "releases"

    allowed_roles = (
        User.Role.CASHIER,
        User.Role.ACCOUNTS,
        User.Role.ADMIN,
    )

    def get_queryset(self):
        qs = (
            PackRelease.objects
            .select_related(
                "product__blend",
                "product__pack_size",
                "released_to",
                "company",
            )
            .prefetch_related("returns", "payments")
            .order_by("-released_at")
        )

        # Select credit category.
        self._release_filter = self.request.GET.get(
            "release_type",
            "all",
        )

        if self._release_filter not in {
            "regular",
            "consignments",
            "all",
        }:
            self._release_filter = "all"

        # Apply date filters.
        qs, preset, today, start, end = apply_date_filters(
            self.request,
            qs,
            "released_at",
        )

        self._preset = preset
        self._start = start
        self._end = end

        self._view_scope = self.request.GET.get("scope", "all")

        # Separate consignment releases from regular releases.
        if self._release_filter == "consignments":
            qs = qs.filter(
                purpose="display",
                billable_packs__gt=0,
            )

        elif self._release_filter == "regular":
            qs = qs.exclude(purpose="display")

        elif self._release_filter == "all":
            # Exclude unbilled display releases from the credit ledger.
            qs = qs.exclude(
                Q(purpose="display") & Q(billable_packs=0)
            )

        # Only outstanding credit records belong in this ledger.
        # This applies regardless of whether scope is "all" or "active".
        return [
            release
            for release in qs
            if release.outstanding_balance > Decimal("0.00")
        ]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        release_filter = getattr(
            self,
            "_release_filter",
            "all",
        )

        view_scope = getattr(
            self,
            "_view_scope",
            "all",
        )

        # --------------------------------------------------
        # 1. TOTAL VALUE DISPATCHED IN THE SELECTED PERIOD
        # --------------------------------------------------

        # Stock transfer receipts are excluded here.
        # A transfer changes who holds the receivable;
        # it does not create a second sale.
        dispatched_qs, preset, today, start, end = apply_date_filters(
            self.request,
            PackRelease.objects.filter(
                is_stock_transfer=False,
            ),
            "released_at",
        )

        if release_filter == "consignments":
            dispatched_qs = dispatched_qs.filter(
                purpose="display",
            )

        elif release_filter == "regular":
            dispatched_qs = dispatched_qs.exclude(
                purpose="display",
            )

        # Calculate value using net physical packs delivered.
        total_value_issued = sum(
            (
                Decimal(release.net_packs_delivered)
                * Decimal(release.selling_price or 0)
                for release in dispatched_qs
            ),
            Decimal("0.00"),
        )

        # Bulk sales belong in Regular or All, not Consignments.
        bulk_sales = []

        if release_filter != "consignments":

            bulk_dispatched_qs, _, _, _, _ = apply_date_filters(
                self.request,
                CoffeeBatchSale.objects.all(),
                "sold_at",
            )

            bulk_value = (
                bulk_dispatched_qs.aggregate(
                    total=Sum(
                        ExpressionWrapper(
                            F("kg_sold") * F("price_per_kg"),
                            output_field=DecimalField(
                                max_digits=14,
                                decimal_places=2,
                            ),
                        )
                    )
                )["total"]
                or Decimal("0.00")
            )

            total_value_issued += bulk_value

            bulk_sales_qs = (
                bulk_dispatched_qs
                .select_related(
                    "stock__variety",
                    "account_holder",
                    "company",
                    "bulk_request_item__request",
                )
                .prefetch_related("payments")
            )

            # Fully cleared bulk sales must not appear either.
            bulk_sales = [
                sale
                for sale in bulk_sales_qs
                if sale.outstanding_balance > Decimal("0.00")
            ]

        # --------------------------------------------------
        # 2. COMBINE PACKAGED AND BULK LEDGER ROWS
        # --------------------------------------------------

        ledger_rows = [
            {
                "kind": "packaged",
                "date": release.released_at,
                "record": release,
            }
            for release in ctx["object_list"]
        ]

        ledger_rows.extend(
            {
                "kind": "bulk",
                "date": sale.sold_at,
                "record": sale,
            }
            for sale in bulk_sales
        )

        ledger_rows.sort(
            key=lambda row: row["date"],
            reverse=True,
        )

        # --------------------------------------------------
        # 3. PAYMENTS COLLECTED IN THE SELECTED PERIOD
        # --------------------------------------------------

        # Keep historical collections, including payments
        # attached to stock-transfer receipts.
        payments_qs, _, _, _, _ = apply_date_filters(
            self.request,
            PaymentReceipt.objects.all(),
            "collected_at",
        )

        if release_filter == "consignments":
            payments_qs = payments_qs.filter(
                release__purpose="display",
            )

        elif release_filter == "regular":
            payments_qs = payments_qs.filter(
                Q(release__isnull=True)
                | ~Q(release__purpose="display")
            )

        total_collected_revenue = (
            payments_qs.aggregate(
                total=Sum("amount"),
            )["total"]
            or Decimal("0.00")
        )

        # --------------------------------------------------
        # 4. ALL-TIME OUTSTANDING DEBT
        # --------------------------------------------------

        # IMPORTANT:
        # Include stock-transfer receipts because the destination
        # account now carries their outstanding responsibility.
        all_releases = (
            PackRelease.objects
            .prefetch_related("returns", "payments")
            .all()
        )

        if release_filter == "consignments":
            all_releases = all_releases.filter(
                purpose="display",
                billable_packs__gt=0,
            )

        elif release_filter == "regular":
            all_releases = all_releases.exclude(
                purpose="display",
            )

        elif release_filter == "all":
            all_releases = all_releases.exclude(
                Q(purpose="display") & Q(billable_packs=0)
            )

        total_outstanding_debt = sum(
            (
                release.outstanding_balance
                for release in all_releases
                if release.outstanding_balance > Decimal("0.00")
            ),
            Decimal("0.00"),
        )

        # Do not include bulk-sale debt in the Consignments view.
        if release_filter != "consignments":
            total_outstanding_debt += sum(
                (
                    sale.outstanding_balance
                    for sale in CoffeeBatchSale.objects
                    .prefetch_related("payments")
                    if sale.outstanding_balance > Decimal("0.00")
                ),
                Decimal("0.00"),
            )

        # --------------------------------------------------
        # 5. TEMPLATE CONTEXT
        # --------------------------------------------------

        ctx.update({
            "preset": preset,
            "period": {
                "start_date": start,
                "end_date": end,
            },
            "view_scope": view_scope,
            "release_filter": release_filter,
            "total_value_issued": total_value_issued,
            "total_collected_revenue": total_collected_revenue,
            "total_outstanding_debt": total_outstanding_debt,
            "bulk_sales": bulk_sales,
            "ledger_rows": ledger_rows,
        })

        return ctx

# Ensure record_installment_payment is imported from your services/utils module where defined



@login_required
def record_order_payment(request, order_pk):
    payment_roles = (
        User.Role.CASHIER,
        User.Role.ACCOUNTS,
        User.Role.MANAGER,
        User.Role.ADMIN,
    )

    if not (
        request.user.is_superuser
        or getattr(request.user, "role", None) in payment_roles
    ):
        messages.error(
            request,
            "You do not have permission to record payments.",
        )
        return redirect("order_queue")

    if request.method != "POST":
        return redirect("order_queue")

    try:
        order_pk = int(order_pk)

        amount_str = request.POST.get("amount", "").strip()

        method = (
            request.POST.get("method", "").strip()
            or request.POST.get("payment_method", "").strip()
        )

        payment_reference = request.POST.get(
            "payment_reference", ""
        ).strip()

        notes = request.POST.get("notes", "").strip()

        is_transfer = (
            request.POST.get("is_stock_transfer") == "1"
        )

        amount = Decimal(amount_str)

        if not amount.is_finite() or amount <= Decimal("0.00"):
            raise ValidationError(
                "Enter a payment amount greater than zero."
            )

        with transaction.atomic():
            order_sales = []

            if is_transfer:
                # Retrieve and lock Joshua's actual transfer receipt.
                release = (
                    PackRelease.objects
                    .select_for_update()
                    .filter(
                        pk=order_pk,
                        stock_transfer_item__isnull=False,
                        stock_transfer_item__transfer__is_posted=True,
                    )
                    .first()
                )

                if not release:
                    raise ValidationError(
                        "The transferred order could not be found."
                    )

                if not release.released_to:
                    raise ValidationError(
                        "This transfer receipt has no destination account holder."
                    )

                order_label = (
                    f"Transfer TR-{release.stock_transfer_item.transfer_id}"
                )

                if release.outstanding_balance > Decimal("0.00"):
                    order_sales.append(
                        (
                            release.released_at,
                            "release",
                            release,
                            release.outstanding_balance,
                        )
                    )

            else:
                # Retrieve and lock the normal StockRequest.
                order = (
                    StockRequest.objects
                    .select_for_update()
                    .filter(pk=order_pk)
                    .first()
                )

                if not order:
                    raise ValidationError(
                        "The order could not be found."
                    )

                order_label = f"Order #{order.short_number}"

                for item in order.items.all():
                    for release in (
                        item.releases
                        .select_for_update()
                        .all()
                    ):
                        if release.outstanding_balance > Decimal("0.00"):
                            order_sales.append(
                                (
                                    release.released_at,
                                    "release",
                                    release,
                                    release.outstanding_balance,
                                )
                            )

                for item in order.bulk_items.all():
                    for sale in (
                        item.sales
                        .select_for_update()
                        .prefetch_related("payments")
                    ):
                        if sale.outstanding_balance > Decimal("0.00"):
                            order_sales.append(
                                (
                                    sale.sold_at,
                                    "bulk_sale",
                                    sale,
                                    sale.outstanding_balance,
                                )
                            )

            # Allocate oldest outstanding balances first.
            order_sales.sort(
                key=lambda row: (row[0], row[2].pk)
            )

            total_due = sum(
                (row[3] for row in order_sales),
                Decimal("0.00"),
            )

            if total_due <= Decimal("0.00"):
                raise ValidationError(
                    "This order has no outstanding balance to collect."
                )

            if amount > total_due:
                raise ValidationError(
                    f"Payment exceeds the order's outstanding "
                    f"balance of UGX {total_due:,.0f}."
                )

            remaining = amount

            for _, sale_type, sale, balance in order_sales:
                if remaining <= Decimal("0.00"):
                    break

                allocation = min(balance, remaining)

                if allocation <= Decimal("0.00"):
                    continue

                payment_args = {
                    "amount": allocation,
                    "method": method,
                    "payment_reference": payment_reference,
                    "collected_by": request.user,
                    "notes": notes,
                }

                if sale_type == "release":
                    record_installment_payment(
                        release=sale,
                        **payment_args,
                    )
                else:
                    record_bulk_sale_payment(
                        bulk_sale=sale,
                        **payment_args,
                    )

                remaining -= allocation

        messages.success(
            request,
            f"Payment of UGX {amount:,.0f} recorded successfully "
            f"for {order_label}.",
        )

    except (ValueError, InvalidOperation):
        messages.error(request, "Enter a valid payment amount.")

    except ValidationError as exc:
        error_msg = (
            "; ".join(exc.messages)
            if hasattr(exc, "messages")
            else str(exc)
        )
        messages.error(request, error_msg)

    except Exception as exc:
        messages.error(
            request,
            f"Error recording payment: {exc}",
        )

    return redirect("order_queue")



@method_decorator(login_required, name='dispatch')
class LowStockListView(RoleRequiredMixin, TemplateView):
    """
    Unified low stock control desk displaying both raw coffee processing lots 
    and retail packaged finished prcoducts on a single warning page.
    """
    allowed_roles = (User.Role.MANAGER, User.Role.ADMIN, User.Role.CASHIER)
    template_name = "pipeline/low_stock.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        # 🟤 1. RAW BULK COFFEE BATCHES (Kilograms)
        # Filters batches that have dropped to or below their safety levels
        bulk_stocks = get_stock_rows_with_cached_inventory(
            CoffeeStock.objects.select_related("variety")
        )
        low_bulk_batches = [
            stock for stock in bulk_stocks 
            if stock.quantity_available <= getattr(stock, "reorder_level", 10.0)
        ]

        # 📦 2. PACKAGED FINISHED GOODS (Pieces / Packets)
        # Pulls packaged inventory items that have dropped below minimum reorder points
        packaged_inventory = PackagedInventory.objects.select_related(
            "product__blend", "product__pack_size"
        ).all()
        
        # Capture low retail packs (using available stock field names)
        low_packaged_products = [
            item for item in packaged_inventory 
            if item.available <= getattr(item, "reorder_level", 10)
        ]

        # 📊 COMBINED QUANTITY FOR THE ALERT CARD COUNTER
        total_alerts_count = len(low_bulk_batches) + len(low_packaged_products)

        ctx.update({
            # Bulk Context
            "low_stocks": low_bulk_batches,
            "low_stock_count": len(low_bulk_batches),
            
            # Packaged Context (Matches template loops)
            "low_packaged_items": low_packaged_products,
            "total_alerts_count": total_alerts_count,
        })
        return ctx

"""
Additions to web/sales_workflow.py — Nonda Commodities

Adds two functions your cashier "order card" feature needs:

  1. record_card_payment — apply ONE payment across every product line
     that belongs to the same order (StockRequest), oldest outstanding
     line first, instead of forcing the cashier to pay each release
     separately.

  2. add_item_to_request — add another product line to an order that is
     still open, so a salesperson's card can keep growing instead of
     starting a brand new request every time.

Merge these two functions into web/sales_workflow.py, alongside the
existing create_stock_request / fulfill_request_item / return_packs /
settle_release / record_payment functions.
"""

from django.db import transaction
from .models import PackRelease
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST

# =========================================================================
# ⚙️ FUNCTION 1: THE CORE DATABASE CALCULATION (Keyword-only arguments)
# =========================================================================
@transaction.atomic
def record_card_payment(
    *,
    stock_request,
    amount,
    method,
    payment_reference="",
    collected_by=None,
    notes="",
):
    """
    Core database logic: Splits one payment across an order's releases.
    """
    amount = Decimal(str(amount))

    if amount <= Decimal("0.00"):
        raise ValidationError("Payment amount must be greater than zero.")

    releases = list(
        PackRelease.objects
        .select_for_update()
        .filter(request_item__request=stock_request)
        .prefetch_related("returns", "payments")
        .order_by("released_at")
    )

    if not releases:
        raise ValidationError("This order has no released stock to collect payment against.")

    total_outstanding = sum(r.outstanding_balance for r in releases)

    if total_outstanding <= Decimal("0.00"):
        raise ValidationError("This order has already been fully cleared.")

    if amount > total_outstanding:
        raise ValidationError(
            f"Payment exceeds the outstanding balance of UGX {total_outstanding:,.0f} for this order."
        )

    if collected_by is None:
        raise ValidationError("A cashier is required to record this payment.")

    remaining = amount
    receipts = []
    for release in releases:
        if remaining <= Decimal("0.00"):
            break

        owed = release.outstanding_balance
        if owed <= Decimal("0.00"):
            continue

        pay_now = min(owed, remaining)

        receipt = record_installment_payment(
            release=release,
            amount=pay_now,
            method=method,
            payment_reference=payment_reference,
            collected_by=collected_by,
            notes=notes,
        )
        receipts.append(receipt)
        remaining -= pay_now

    return receipts


# =========================================================================
# FUNCTION 2: THE WEB WRAPPER (Accepts HTTP Request and URL parameters)
# =========================================================================
@login_required
@require_POST
def record_card_payment_view(request, pk):
    """
    Web View: Catches the browser form request, extracts data, and calls database logic.
    """
    stock_request = get_object_or_404(StockRequest, pk=pk)

    try:
        amount = Decimal(request.POST.get("amount", "0"))
        method = request.POST.get("method", "").strip()
        payment_reference = request.POST.get("payment_reference", "").strip()
        notes = request.POST.get("notes", "").strip()

        if not method:
            raise ValidationError("Payment method is required.")

        # Calls the database logic function cleanly
        record_card_payment(
            stock_request=stock_request,
            amount=amount,
            method=method,
            payment_reference=payment_reference,
            collected_by=request.user,
            notes=notes,
        )

        messages.success(
            request,
            f"Payment of UGX {amount:,.0f} recorded successfully.",
        )

    except (ValidationError, ValueError, TypeError) as exc:
        messages.error(request, str(exc))
    except Exception as exc:
        messages.error(request, f"Failed to record payment: {str(exc)}")

    return redirect("order_queue")


@transaction.atomic
def add_item_to_request(*, stock_request, product, quantity, user=None):
    """
    Add another product line to an order that is still open, so the store
    keeper can release more products into the SAME order card instead of
    the sales rep having to start a brand new request.
    """
    quantity = int(quantity)

    if quantity <= 0:
        raise ValidationError("Quantity must be greater than zero.")

    if stock_request.status == "cancelled":
        raise ValidationError("This order was cancelled and cannot accept new products.")

    item, created = StockRequestItem.objects.get_or_create(
        request=stock_request,
        product=product,
        defaults={"quantity_requested": quantity},
    )

    if not created:
        item.quantity_requested = item.quantity_requested + quantity
        item.save(update_fields=["quantity_requested"])

    # Re-open the order for fulfilment if it had already been closed out.
    if stock_request.status == "fulfilled":
        stock_request.status = "partially_fulfilled"
        stock_request.fulfilled_at = None
        stock_request.save(update_fields=["status", "fulfilled_at"])

    return item

"""
Additions to web/sales_workflow.py — Nonda Commodities

Adds two functions your cashier "order card" feature needs:

  1. record_card_payment — apply ONE payment across every product line
     that belongs to the same order (StockRequest), oldest outstanding
     line first, instead of forcing the cashier to pay each release
     separately.

  2. add_item_to_request — add another product line to an order that is
     still open, so a salesperson's card can keep growing instead of
     starting a brand new request every time.

Merge these two functions into web/sales_workflow.py, alongside the
existing create_stock_request / fulfill_request_item / return_packs /
settle_release / record_payment functions.
"""


@login_required
@require_POST
def add_item_to_request_view(request, pk):
    stock_request = get_object_or_404(StockRequest, pk=pk)

    try:
        product_id = request.POST.get("product")
        quantity = request.POST.get("quantity")

        if not product_id:
            raise ValidationError("Please select a product.")

        product = get_object_or_404(
            PackagedProduct,
            pk=product_id,
            is_active=True,
        )

        add_item_to_request(
            stock_request=stock_request,
            product=product,
            quantity=quantity,
            user=request.user,
        )

        messages.success(
            request,
            f"{product} added to the order successfully.",
        )

    except (ValidationError, ValueError, TypeError) as exc:
        messages.error(request, str(exc))

    return redirect("order_queue")

@method_decorator(login_required, name='dispatch')
class ManagementReportsView(RoleRequiredMixin, TemplateView):
    """
    Management / Accounts reporting centre.

    Period-based figures use the selected reporting period.
    Inventory and outstanding receivables are live current-state figures.
    """

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS
    )

    template_name = "pipeline/reports.html"

    def get_report_dates(self):
        today = timezone.localdate()

        preset = self.request.GET.get("preset", "today")

        if preset == "today":
            start_date = today
            end_date = today

        elif preset == "last_7_days":
            start_date = today - timezone.timedelta(days=6)
            end_date = today

        elif preset == "this_month":
            start_date = today.replace(day=1)
            end_date = today

        elif preset == "custom":
            try:
                start_date = datetime.strptime(
                    self.request.GET.get("start"),
                    "%Y-%m-%d",
                ).date()

                end_date = datetime.strptime(
                    self.request.GET.get("end"),
                    "%Y-%m-%d",
                ).date()

                if start_date > end_date:
                    start_date, end_date = end_date, start_date

            except (TypeError, ValueError):
                start_date = today
                end_date = today
                preset = "today"

        else:
            preset = "today"
            start_date = today
            end_date = today

        return preset, start_date, end_date

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        preset, start_date, end_date = self.get_report_dates()

        start_dt = timezone.make_aware(
            datetime.combine(start_date, time.min)
        )

        end_dt = timezone.make_aware(
            datetime.combine(
                end_date + timezone.timedelta(days=1),
                time.min,
            )
        )

        # ==========================================================
        # SALES / RELEASES FOR PERIOD
        # ==========================================================

        releases = list(
            PackRelease.objects.filter(
                request_item__request__purpose="sale",
                released_at__gte=start_dt,
                released_at__lt=end_dt,
            )
            .select_related(
                "product__blend",
                "product__pack_size",
                "released_to",
                "request_item__request",
            )
            .prefetch_related("returns")
            .order_by("-released_at")
        )

        gross_value_released = Decimal("0.00")
        total_packs_released = 0

        product_stats = {}
        agent_stats = {}

        for release in releases:
            value = (
                Decimal(release.packs_out)
                * release.selling_price
            )

            gross_value_released += value
            total_packs_released += release.packs_out

            # ------------------------------------------
            # PRODUCT PERFORMANCE
            # ------------------------------------------

            product_id = release.product_id

            if product_id not in product_stats:
                product_stats[product_id] = {
                    "product": release.product,
                    "packs": 0,
                    "value": Decimal("0.00"),
                }

            product_stats[product_id]["packs"] += release.packs_out
            product_stats[product_id]["value"] += value

            # ------------------------------------------
            # SALES AGENT PERFORMANCE
            # ------------------------------------------

            agent_key = release.released_to_id

            if agent_key not in agent_stats:
                agent_stats[agent_key] = {
                    "name": (
                        str(release.released_to)
                        if release.released_to
                        else "Unassigned"
                    ),
                    "packs": 0,
                    "value": Decimal("0.00"),
                }

            agent_stats[agent_key]["packs"] += release.packs_out
            agent_stats[agent_key]["value"] += value

        # ==========================================================
        # RETURNS FOR PERIOD
        # ==========================================================

        returns = list(
            PackReturn.objects.filter(
                returned_at__gte=start_dt,
                returned_at__lt=end_dt,
                release__request_item__request__purpose="sale",
            ).select_related(
                "release__product__blend",
                "release__product__pack_size",
                "release__released_to",
            )
        )

        total_returned_packs = 0
        return_credit = Decimal("0.00")

        for returned in returns:
            total_returned_packs += returned.packs_returned

            return_credit += (
                Decimal(returned.packs_returned)
                * returned.release.selling_price
            )

        net_sales_value = (
            gross_value_released - return_credit
        )

        # ==========================================================
        # PAYMENT COLLECTIONS FOR PERIOD
        # ==========================================================

        payments = list(
            PaymentReceipt.objects.filter(
                collected_at__gte=start_dt,
                collected_at__lt=end_dt,
            )
        )

        total_collected = Decimal("0.00")

        payment_by_method = {
            "cash": Decimal("0.00"),
            "mobile_money": Decimal("0.00"),
            "bank": Decimal("0.00"),
            "other": Decimal("0.00"),
        }

        for payment in payments:
            amount = payment.amount
            total_collected += amount

            method = payment.payment_method

            if method == "momo":
                payment_by_method["mobile_money"] += amount
            elif method == "bank_transfer":
                payment_by_method["bank"] += amount

            elif method in payment_by_method:
                payment_by_method[method] += amount

        cash_collected = total_collected
        payment_count = len(payments)

        # ==========================================================
        # CURRENT OUTSTANDING RECEIVABLES
        # ==========================================================

        all_sale_releases = list(
            PackRelease.objects.filter(
                request_item__request__purpose="sale",
            )
            .select_related(
                "product__blend",
                "product__pack_size",
                "released_to",
                "request_item__request",
            )
            .prefetch_related(
                "returns",
                "payments",
            )
        )

        outstanding_receivables = Decimal("0.00")

        debtor_stats = {}

        for release in all_sale_releases:

            returned_packs = sum(
                ret.packs_returned
                for ret in release.returns.all()
            )

            net_packs = max(
                release.packs_out - returned_packs,
                0,
            )

            gross_due = (
                Decimal(net_packs)
                * release.selling_price
            )

            total_paid = sum(
                getattr(payment, "amount", Decimal("0.00"))
                for payment in release.payments.all()
            )

            balance = max(
                gross_due - total_paid,
                Decimal("0.00"),
            )

            if balance <= 0:
                continue

            outstanding_receivables += balance

            debtor_key = release.released_to_id

            if debtor_key not in debtor_stats:
                debtor_stats[debtor_key] = {
                    "name": (
                        str(release.released_to)
                        if release.released_to
                        else "Unassigned"
                    ),
                    "orders": set(),
                    "balance": Decimal("0.00"),
                }

            if release.request_item_id:
                debtor_stats[debtor_key]["orders"].add(
                    release.request_item.request_id
                )

            debtor_stats[debtor_key]["balance"] += balance

        debtors = sorted(
            [
                {
                    "name": value["name"],
                    "orders": len(value["orders"]),
                    "balance": value["balance"],
                }
                for value in debtor_stats.values()
            ],
            key=lambda x: x["balance"],
            reverse=True,
        )[:10]

        # ==========================================================
        # CREDIT CREATED DURING PERIOD
        # ==========================================================

        credit_created = Decimal("0.00")

        for release in releases:
            gross_due = Decimal(release.packs_out) * release.selling_price
            initial_paid = sum(
                getattr(p, "amount", Decimal("0.00"))
                for p in release.payments.all()
            )

            if initial_paid < gross_due:
                credit_created += max(
                    gross_due - initial_paid,
                    Decimal("0.00"),
                )

        # ==========================================================
        # PACKAGED INVENTORY — CURRENT STATE
        # ==========================================================

        packaged_inventory = list(
            PackagedInventory.objects.select_related(
                "product__blend",
                "product__pack_size",
            )
        )

        packaged_packs = 0
        low_packaged = []

        for inventory in packaged_inventory:

            available = inventory.available
            packaged_packs += available

            if available <= 0:
                low_packaged.append({
                    "product": inventory.product,
                    "available": available,
                })

        # ==========================================================
        # BULK / KG INVENTORY — CURRENT STATE
        # ==========================================================

        stocks = list(
            CoffeeStock.objects.select_related("variety")
        )

        green_kg = Decimal("0.00")
        roasted_kg = Decimal("0.00")
        ground_kg = Decimal("0.00")
        quaker_kg = Decimal("0.00")

        low_bulk = []

        for stock in stocks:

            green = get_stage_inventory(
                stock,
                StockStage.GREEN,
            )

            roasted = get_stage_inventory(
                stock,
                StockStage.ROASTED,
            )

            ground = get_stage_inventory(
                stock,
                StockStage.GROUND,
            )

            quakers = get_stage_inventory(
                stock,
                StockStage.QUAKERS,
            )

            green_kg += green
            roasted_kg += roasted
            ground_kg += ground
            quaker_kg += quakers

            total_stock = (
                green
                + roasted
                + ground
                + quakers
            )

            if total_stock <= stock.reorder_level:
                stock.available_kg = total_stock
                low_bulk.append(stock)

        # ==========================================================
        # ORDERS / OPERATIONS
        # ==========================================================

        orders_count = StockRequest.objects.filter(
            purpose="sale",
            requested_at__gte=start_dt,
            requested_at__lt=end_dt,
        ).count()

        open_orders_count = StockRequest.objects.filter(
            purpose="sale",
            status__in=(
                "pending",
                "partially_fulfilled",
            ),
        ).count()

        partially_fulfilled_count = StockRequest.objects.filter(
            purpose="sale",
            status="partially_fulfilled",
        ).count()

        open_processing_runs = ProcessingRun.objects.filter(
            status="open"
        ).count()

        # ==========================================================
        # CONTEXT
        # ==========================================================

        ctx.update({
            "preset": preset,
            "start_date": start_date,
            "end_date": end_date,

            # Executive summary
            "orders_count": orders_count,
            "gross_value_released": gross_value_released,
            "net_sales_value": net_sales_value,
            "cash_collected": cash_collected,

            # Packs
            "total_packs_released": total_packs_released,
            "total_packs_sold": (
                total_packs_released
                - total_returned_packs
            ),
            "total_returned_packs": total_returned_packs,

            # Finance
            "outstanding_receivables": outstanding_receivables,
            "credit_created": credit_created,
            "payment_count": payment_count,
            "return_credit": return_credit,
            "payment_by_method": payment_by_method,

            # Sales
            "top_products": sorted(
                product_stats.values(),
                key=lambda x: x["value"],
                reverse=True,
            )[:10],

            "sales_by_agent": sorted(
                agent_stats.values(),
                key=lambda x: x["value"],
                reverse=True,
            )[:10],

            # Debtors
            "debtors": debtors,

            # Packaged inventory
            "packaged_packs": packaged_packs,
            "total_packaged_available": packaged_packs,
            "low_packaged": low_packaged,
            "low_packaged_count": len(low_packaged),

            # Bulk inventory
            "green_kg": green_kg,
            "roasted_kg": roasted_kg,
            "ground_kg": ground_kg,
            "quaker_kg": quaker_kg,

            "total_bulk_kg": (
                green_kg
                + roasted_kg
                + ground_kg
                + quaker_kg
            ),

            "low_bulk": low_bulk,
            "low_bulk_count": len(low_bulk),

            # Operations
            "open_orders_count": open_orders_count,
            "partially_fulfilled_count": partially_fulfilled_count,
            "returns_count": len(returns),
            "open_processing_runs": open_processing_runs,
        })

        return ctx

@method_decorator(login_required, name='dispatch')
class CompanyAccountDetailView(RoleRequiredMixin, DetailView):
    """
    Displays complete financial ledger for Supermarkets or Restaurants:
    1. Direct Sales & Balances
    2. Stock currently out on Display / Consignment
    3. Total Payments Received
    """
model = Company
template_name = "pipeline/company_list.html"
context_object_name = "company"

allowed_roles = (
    User.Role.ADMIN,
    User.Role.ACCOUNTS,
    User.Role.CASHIER,
)

def get_context_data(self, **kwargs):
    context = super().get_context_data(**kwargs)
    company = Company.objects.first() 
    context["company"] = company
    # 1. Total releases delivered to this company
    company_releases = PackRelease.objects.filter(
        request_item__request__company=company
    ).select_related(
        "product",
        "product__blend",
        "product__pack_size",
        "request_item__request",
    ).prefetch_related("payments", "returns")

    # 2. Stock on Display vs Sold
    display_releases = company_releases.filter(
        request_item__request__purpose="display"
    )
    direct_sales_releases = company_releases.filter(
        request_item__request__purpose="sale"  # FIXED: Changed 'sales' to 'sale'
    )

    total_display_value = sum(r.gross_amount for r in display_releases)
    total_sales_value = sum(r.gross_amount for r in direct_sales_releases)

    # 3. Total Payments Received from this Company Account
    total_paid = sum(r.total_amount_paid for r in company_releases)

    context.update({
        "company_releases": company_releases,  # FIXED: Removed bracket typo 'company_rele]ases'
        "display_releases": display_releases,
        "direct_sales_releases": direct_sales_releases,
        "total_display_value": total_display_value,
        "total_sales_value": total_sales_value,
        "total_paid": total_paid,
        "net_owed": (total_sales_value + total_display_value) - total_paid,
    })
    
    return context

    # views.py

# ---------------------------------------------------------
# ACCOUNT HOLDER MANAGEMENT VIEWS
# ---------------------------------------------------------
@login_required
def account_holder_list(request):
    # 1. Get all account names or IDs that belong to corporate/supermarket companies
    company_account_ids = Company.objects.filter(account_holder__isnull=False).values_list("account_holder_id", flat=True)
    company_names = Company.objects.values_list("name", flat=True)

    # 2. Base queryset: exclude company profiles and names matching supermarkets/companies
    accounts = (
        AccountHolder.objects
        .exclude(pk__in=company_account_ids)
        .exclude(name__in=company_names)
        .select_related("system_user")
    )

    # 3. Optional Search Bar Filter (by name or phone number)
    query = request.GET.get("q", "").strip()
    if query:
        accounts = accounts.filter(
            Q(name__icontains=query) | Q(phone_number__icontains=query)
        )

    accounts = accounts.order_by("name")

    return render(
        request,
        "pipeline/account_holder_list.html",
        {"accounts": accounts, "search_query": query},
    )


@login_required
def account_holder_create(request):
    if request.method == 'POST':
        form = AccountHolderForm(request.POST)
        if form.is_valid():
            account = form.save()
            messages.success(request, f"Account Holder '{account.name}' created successfully.")
            return redirect('account_holder_list')
    else:
        form = AccountHolderForm()
    return render(request, 'pipeline/account_holder_form.html', {'form': form, 'title': 'Create Account Holder'})

import uuid

from .services.stock_transfers import execute_stock_transfer

@login_required
def account_holder_detail(request, pk):
    account = get_object_or_404(AccountHolder, pk=pk)

    payment_roles = (
        User.Role.CASHIER,
        User.Role.ACCOUNTS,
        User.Role.MANAGER,
        User.Role.ADMIN,
    )

    can_collect_payment = (
        request.user.is_superuser
        or getattr(request.user, "role", None) in payment_roles
    )

        # --------------------------------------------------
    # POST ROUTING (PAYMENTS vs STOCK TRANSFERS)
    # --------------------------------------------------
    if request.method == "POST":
        action = request.POST.get("action")

        # Handle Stock Transfer
        if action == "execute_stock_transfer":
            from .services.stock_transfers import execute_stock_transfer

            transfer_roles = (
                User.Role.ADMIN,
                User.Role.MANAGER,
                User.Role.PRODUCTION,
            )
            if not (request.user.is_superuser or request.user.role in transfer_roles):
                messages.error(
                    request,
                    "Only an administrator, manager, or production stock officer may transfer stock.",
                )
                return redirect(request.get_full_path())

            product_ids = request.POST.getlist("product[]")
            quantities = request.POST.getlist("packs_transferred[]")

            try:
                if len(product_ids) != len(quantities):
                    raise ValidationError("The transfer product rows are incomplete. Refresh and try again.")

                transfer = execute_stock_transfer(
                    # The source is the account whose detail page is open. Do not trust
                    # a user-editable source-account value from the browser.
                    source_account_id=account.pk,
                    destination_account_id=request.POST.get("destination_account") or None,
                    destination_company_id=request.POST.get("destination_company") or None,
                    destination_branch_id=request.POST.get("destination_branch") or None,
                    destination_stock_location=(
                        request.POST.get("destination_stock_location") or "shelf"
                    ),
                    submission_key=request.POST.get("submission_key"),
                    items=zip(product_ids, quantities),
                    user=request.user,
                    notes=request.POST.get("notes", "").strip(),
                )

                if getattr(transfer, "_duplicate_submission", False):
                    messages.info(
                        request,
                        f"Transfer #{transfer.pk} was already posted. The repeated submission "
                        "was ignored; stock was not moved again.",
                    )
                else:
                    messages.success(
                        request,
                        f"Transfer #{transfer.pk} posted successfully: "
                        f"{transfer.items.count()} product line(s) moved from "
                        f"{account.name}.",
                    )
            except ValidationError as exc:
                error_message = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                messages.error(request, f"Transfer not posted: {error_message}")

            return redirect(request.get_full_path())

        # Handle Account Level Payment
        if action != "record_account_payment":
            messages.error(request, "Invalid account action.")
            return redirect(request.get_full_path())

        # Keep your existing payment permission check and payment code below.

        if not can_collect_payment:
            messages.error(
                request,
                "You do not have permission to record account payments.",
            )
            return redirect(request.get_full_path())

        try:
            amount = Decimal(request.POST.get("amount", "").strip())
            method = request.POST.get("method", "").strip()
            payment_reference = request.POST.get("payment_reference", "").strip()
            notes = request.POST.get("notes", "").strip()

            if not amount.is_finite() or amount <= Decimal("0.00"):
                raise ValidationError("Enter a payment amount greater than zero.")

            with transaction.atomic():
                release_filter = Q(released_to=account)
                if hasattr(account, "company_profile") and account.company_profile:
                    release_filter |= Q(company=account.company_profile)

                bulk_filter = Q(account_holder=account)
                if hasattr(account, "company_profile") and account.company_profile:
                    bulk_filter |= Q(company=account.company_profile)

                account_releases = list(
                    PackRelease.objects
                    .select_for_update()
                    .filter(release_filter)
                    .prefetch_related("settlements", "payments", "returns")
                    .order_by("released_at", "pk")
                )
                account_bulk_sales = list(
                    CoffeeBatchSale.objects
                    .select_for_update()
                    .filter(bulk_filter)
                    .prefetch_related("payments")
                    .order_by("sold_at", "pk")
                )

                debts = [
                    (release.released_at, "release", release, release.outstanding_balance)
                    for release in account_releases
                    if release.outstanding_balance > Decimal("0.00")
                ] + [
                    (sale.sold_at, "bulk_sale", sale, sale.outstanding_balance)
                    for sale in account_bulk_sales
                    if sale.outstanding_balance > Decimal("0.00")
                ]
                debts.sort(key=lambda item: (item[0], item[2].pk))

                total_due = sum((balance for _, _, _, balance in debts), Decimal("0.00"))

                if total_due <= Decimal("0.00"):
                    raise ValidationError("This account has no outstanding debt to collect.")

                if amount > total_due:
                    raise ValidationError(
                        f"Payment exceeds the account's outstanding balance of UGX {total_due:,.0f}."
                    )

                remaining = amount
                for _, sale_type, sale, balance in debts:
                    if remaining <= Decimal("0.00"):
                        break

                    allocation = min(balance, remaining)
                    if allocation <= Decimal("0.00"):
                        continue

                    payment_args = {
                        "amount": allocation,
                        "method": method,
                        "payment_reference": payment_reference,
                        "collected_by": request.user,
                        "notes": notes,
                    }
                    if sale_type == "release":
                        record_installment_payment(release=sale, **payment_args)
                    else:
                        record_bulk_sale_payment(bulk_sale=sale, **payment_args)

                    remaining -= allocation

            messages.success(
                request,
                f"Payment of UGX {amount:,.0f} recorded successfully for {account.name}.",
            )

        except (InvalidOperation, AttributeError):
            messages.error(request, "Enter a valid payment amount.")

        except ValidationError as exc:
            error_message = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            messages.error(request, error_message)

        return redirect(request.get_full_path())

    # --------------------------------------------------
    # ALL ACCOUNT RELEASES & BULK SALES
    # --------------------------------------------------
    release_filter = Q(released_to=account)
    if hasattr(account, "company_profile") and account.company_profile:
        release_filter |= Q(company=account.company_profile)

    bulk_filter = Q(account_holder=account)
    if hasattr(account, "company_profile") and account.company_profile:
        bulk_filter |= Q(company=account.company_profile)

    all_releases_qs = (
        PackRelease.objects
        .filter(release_filter)
        .select_related("product__blend", "product__pack_size", "company")
        .prefetch_related("settlements", "payments", "returns")
        .order_by("-released_at")
    )

    releases, preset, today, start, end = apply_date_filters(
        request, all_releases_qs, date_field="released_at"
    )

    all_releases = list(all_releases_qs)

    all_bulk_sales_qs = (
        CoffeeBatchSale.objects
        .filter(bulk_filter)
        .select_related("stock__variety", "bulk_request_item__request", "created_by", "company")
        .prefetch_related("payments")
        .order_by("-sold_at", "-pk")
    )
    bulk_sales, _, _, _, _ = apply_date_filters(
        request, all_bulk_sales_qs, date_field="sold_at"
    )
    all_bulk_sales = list(all_bulk_sales_qs)

    ledger_rows = []
    for release in releases:
        ledger_rows.append({
            "kind": "packaged",
            "date": release.released_at,
            "record": release,
        })
    for sale in bulk_sales:
        ledger_rows.append({
            "kind": "bulk",
            "date": sale.sold_at,
            "record": sale,
        })
    ledger_rows.sort(key=lambda row: row["date"], reverse=True)

    # Packaged stock value must reflect returns, adjustments and
# stock transferred out of this account.
    total_value = (
        sum(
            (r.net_amount_due for r in all_releases),
            Decimal("0.00"),
        )
        + sum(
            (s.total_amount_due for s in all_bulk_sales),
            Decimal("0.00"),
        )
    )

    # Historical payments remain attached to their original releases.
    total_paid = (
        sum(
            (r.total_amount_paid for r in all_releases),
            Decimal("0.00"),
        )
        + sum(
            (s.total_amount_paid for s in all_bulk_sales),
            Decimal("0.00"),
        )
    )

    total_outstanding = (
    sum(
        (r.outstanding_balance for r in all_releases),
        Decimal("0.00"),
    )
    + sum(
        (s.outstanding_balance for s in all_bulk_sales),
        Decimal("0.00"),
    )
)

    labels = {
        "today": "Today",
        "yesterday": "Yesterday",
        "this_week": "This Week",
        "last_7_days": "Last 7 Days",
        "this_month": "This Month",
        "overall": "All Time",
    }

    range_label = (f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}" if preset == "custom" and start and end else labels.get(preset, "All Time"))

    active_accounts = AccountHolder.objects.filter(is_active=True, company_profile__isnull=True).exclude(pk=account.pk).order_by("name")
    companies = Company.objects.all().order_by("name")



    account_stock = get_account_stock_summary(account)
    receiving_branches = (
        CompanyBranch.objects
        .filter(is_active=True)
        .select_related("company")
        .order_by("company__name", "branch_name")
    )

    context = {
        "account": account,
        "releases": releases,
        "bulk_sales": bulk_sales,
        "ledger_rows": ledger_rows,
        "total_value": total_value,
        "total_paid": total_paid,
        "total_outstanding": total_outstanding,
        "preset": preset,
        "period": {"start_date": start, "end_date": end},
        "selected_range_label": range_label,
        "can_collect_payment": can_collect_payment,
        "payment_methods": PaymentReceipt._meta.get_field("payment_method").choices,
        "active_accounts": active_accounts,
        "companies": companies,
            "account_stock": account_stock,
        "receiving_branches": receiving_branches,
        "transfer_submission_key": uuid.uuid4(),
        "can_transfer_stock": (
            request.user.is_superuser
            or user_has_any_role(
                request.user,
                (
                    User.Role.ADMIN,
                    User.Role.MANAGER,
                    User.Role.PRODUCTION,
                ),
            )
        ),

    }

    return render(request, "pipeline/account_holder_detail.html", context)

# ---------------------------------------------------------
# ITEM FULFILLMENT & PACK RELEASE
# ---------------------------------------------------------
@login_required
def fulfill_item_view(request, item_pk):
    item = get_object_or_404(StockRequestItem, pk=item_pk)
    if request.method == 'POST':
        quantity = request.POST.get('quantity')
        selling_price = request.POST.get('selling_price')
        notes = request.POST.get('notes', '')
        try:
            fulfill_request_item(
                item=item,
                quantity=quantity,
                selling_price=selling_price,
                manager=request.user,
                notes=notes
            )
            messages.success(request, "Stock item fulfilled successfully.")
            return redirect('credit_control_ledger')
        except Exception as e:
            messages.error(request, str(e))
    
    return render(request, 'pipeline/fulfill_item.html', {'item': item})

    # company expenses

from django.utils.decorators import method_decorator
from django.views.generic import ListView, TemplateView

from .forms import ExpenseForm
from .models import Expense, User


@method_decorator(login_required, name="dispatch")
class ExpenseTrackerView(RoleRequiredMixin, TemplateView):
    template_name = "pipeline/expense_tracker.html"
    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
        User.Role.EXPENSES,
    )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        if "form" not in ctx:
            ctx["form"] = ExpenseForm(
                initial={
                    "expense_date": timezone.localdate()
                }
            )
        return ctx

    def post(self, request, *args, **kwargs):
        form = ExpenseForm(request.POST)
        if form.is_valid():
            expense = form.save(commit=False)
            expense.logged_by = request.user
            expense.save()
            messages.success(
                request,
                f"Expense of UGX {expense.amount:,.0f} logged successfully under "
                f"'{expense.get_category_display()}'."
            )
            return redirect("expense_list")
            
        return self.render_to_response({"form": form})


from datetime import datetime
from decimal import Decimal
from django.db.models import Sum
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.contrib.auth.decorators import login_required
from django.views.generic import ListView

from .models import Expense, User
from .utils.util import apply_date_filters


@method_decorator(login_required, name="dispatch")
class ExpenseListView(RoleRequiredMixin, ListView):
    model = Expense
    template_name = "pipeline/expense_list.html"
    context_object_name = "expenses"
    paginate_by = 20
    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
        User.Role.EXPENSES,
    )

    def get_queryset(self):
        qs = (
            Expense.objects
            .select_related("logged_by")
            .order_by("-expense_date", "-created_at")
        )

        # 1. Apply Date Filtering using utils.py on 'expense_date'
        qs, preset, today, start, end = apply_date_filters(
            self.request,
            qs,
            date_field="expense_date",
        )

        # 2. Optional Category Filter
        category_filter = self.request.GET.get("category")
        if category_filter:
            qs = qs.filter(category=category_filter)

        # Store for context calculation
        self._preset = preset
        self._start = start
        self._end = end

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        # Aggregate Total Expenses across the entire filtered queryset
        filtered_qs = self.get_queryset()
        total_expenses = filtered_qs.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

        preset = getattr(self, "_preset", "this_month")
        start = getattr(self, "_start", None)
        end = getattr(self, "_end", None)

        # Generate human-readable range label
        labels = {
            "today": "Today",
            "yesterday": "Yesterday",
            "this_week": "This Week",
            "last_7_days": "Last 7 Days",
            "this_month": "This Month",
            "overall": "All Time",
        }
        if preset == "custom" and start and end:
            range_label = f"{start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}"
        else:
            range_label = labels.get(preset, "All Time")

        # Category choices for filter dropdown
        categories = getattr(Expense, "CATEGORY_CHOICES", getattr(Expense, "CategoryChoices", None))
        if hasattr(categories, "choices"):
            categories = categories.choices

        # Build clean query string for pagination links
        query_params = self.request.GET.copy()
        if "page" in query_params:
            del query_params["page"]

        context.update({
            "total_expenses": total_expenses,
            "preset": preset,
            "period": {
                "start_date": start,
                "end_date": end,
            },
            "selected_range_label": range_label,
            "category_filter": self.request.GET.get("category", ""),
            "categories": categories or [],
            "extra_qs": query_params.urlencode(),
        })
        return context


### INTERNAL ACCOUNTS VIEW
class InternalAccountListView(
    RoleRequiredMixin,
    ListView,
):

    model = InternalAccount

    template_name = (
        "internal_stock/internal_account_list.html"
    )

    context_object_name = "accounts"

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.MANAGER,
        User.Role.ACCOUNTS,
        User.Role.CASHIER,
    )

    def get_queryset(self):

        return (
            InternalAccount.objects
            .order_by("name")
        )

class InternalAccountCreateView(
    RoleRequiredMixin,
    CreateView,
):

    model = InternalAccount

    form_class = InternalAccountForm

    template_name = (
        "internal_stock/internal_account_form.html"
    )

    success_url = reverse_lazy(
        "internal_account_list"
    )

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.MANAGER,
        User.Role.ACCOUNTS,
        User.Role.CASHIER,
    )

    def form_valid(self, form):

        messages.success(
            self.request,
            (
                f"Internal account "
                f"'{form.instance.name}' "
                f"created successfully."
            ),
        )

        return super().form_valid(form)


class InternalStockIssueListView(
    RoleRequiredMixin,
    ListView,
):
    model = InternalStockIssue
    template_name = "internal_stock/internal_stock_issue_list.html"
    context_object_name = "issues"
    paginate_by = 20
    allowed_roles = (
        User.Role.ADMIN,
        User.Role.MANAGER,
        User.Role.ACCOUNTS,
        User.Role.CASHIER,
    )

    def get_queryset(self):
        queryset = (
            InternalStockIssue.objects
            .select_related("account", "issued_by")
            .prefetch_related(
                Prefetch(
                    "items",
                    queryset=InternalStockIssueItem.objects.select_related(
                        "coffee_stock__variety",
                        "packaged_product__blend",
                        "packaged_product__pack_size",
                    ),
                ),
            )
            .order_by("-issue_date", "-created_at")
        )

        # 1. Read query parameters sent by date_filters.html
        self.period = self.request.GET.get("period", "").strip()
        self.from_date = self.request.GET.get("from_date", "").strip()
        self.to_date = self.request.GET.get("to_date", "").strip()

        today = timezone.now().date()

        # 2. Filter directly on issue_date
        if self.period == "today":
            queryset = queryset.filter(issue_date=today)

        elif self.period == "yesterday":
            queryset = queryset.filter(issue_date=today - timedelta(days=1))

        elif self.period == "this_week":
            start_of_week = today - timedelta(days=today.weekday())
            queryset = queryset.filter(issue_date__gte=start_of_week, issue_date__lte=today)

        elif self.period == "this_month":
            start_of_month = today.replace(day=1)
            queryset = queryset.filter(issue_date__gte=start_of_month, issue_date__lte=today)

        elif self.period == "custom" or self.from_date or self.to_date:
            if self.from_date:
                queryset = queryset.filter(issue_date__gte=self.from_date)
            if self.to_date:
                queryset = queryset.filter(issue_date__lte=self.to_date)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # Pass filter state to template
        context["period"] = getattr(self, "period", "")
        context["from_date"] = getattr(self, "from_date", "")
        context["to_date"] = getattr(self, "to_date", "")

        # Preserve query string across pagination links
        query_params = self.request.GET.copy()
        if "page" in query_params:
            del query_params["page"]
        context["extra_qs"] = query_params.urlencode()

        return context
    

class InternalStockIssueCreateView(
    RoleRequiredMixin,
    View,
):

    template_name = (
        "internal_stock/internal_stock_issue_form.html"
    )

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.MANAGER,
        User.Role.ACCOUNTS,
        User.Role.CASHIER,
    )

    def get(self, request):

        return render(
            request,
            self.template_name,
            self.get_context_data(),
        )

    def post(self, request):

        account_id = request.POST.get(
            "account"
        )

        account = get_object_or_404(
            InternalAccount,
            pk=account_id,
            is_active=True,
        )

        issue_date = request.POST.get(
            "issue_date"
        )

        reason = request.POST.get(
            "reason",
            "",
        ).strip()

        notes = request.POST.get(
            "notes",
            "",
        ).strip()

        item_types = request.POST.getlist(
            "item_type"
        )

        coffee_stock_ids = request.POST.getlist(
            "coffee_stock"
        )

        stock_stages = request.POST.getlist(
            "stock_stage"
        )

        quantity_kg_list = request.POST.getlist(
            "quantity_kg"
        )

        packaged_product_ids = request.POST.getlist(
            "packaged_product"
        )

        packs_list = request.POST.getlist(
            "packs"
        )

        unit_cost_list = request.POST.getlist(
            "unit_cost"
        )

        items = []

        for index, item_type in enumerate(
            item_types
        ):

            if item_type == "non_packaged":

                items.append({
                    "type": "non_packaged",

                    "coffee_stock_id": (
                        coffee_stock_ids[index]
                        if index <
                        len(coffee_stock_ids)
                        else None
                    ),

                    "stock_stage": (
                        stock_stages[index]
                        if index <
                        len(stock_stages)
                        else None
                    ),

                    "quantity_kg": (
                        quantity_kg_list[index]
                        if index <
                        len(quantity_kg_list)
                        else None
                    ),

                    "unit_cost": (
                        unit_cost_list[index]
                        if index <
                        len(unit_cost_list)
                        and unit_cost_list[index]
                        else None
                    ),
                })

            elif item_type == "packaged":

                items.append({
                    "type": "packaged",

                    "packaged_product_id": (
                        packaged_product_ids[index]
                        if index <
                        len(packaged_product_ids)
                        else None
                    ),

                    "packs": (
                        packs_list[index]
                        if index <
                        len(packs_list)
                        else None
                    ),

                    "unit_cost": (
                        unit_cost_list[index]
                        if index <
                        len(unit_cost_list)
                        and unit_cost_list[index]
                        else None
                    ),
                })

        try:

            if not issue_date:

                issue_date = timezone.localdate()

            issue = create_internal_stock_issue(
                account=account,
                issue_date=issue_date,
                reason=reason,
                notes=notes,
                user=request.user,
                items=items,
            )

            messages.success(
                request,
                (
                    f"Internal stock issue "
                    f"#{issue.pk} recorded successfully."
                ),
            )

            return redirect(
                "internal_stock_issue_detail",
                pk=issue.pk,
            )

        except (
            ValidationError,
            ValueError,
        ) as exc:

            messages.error(
                request,
                str(exc),
            )

            context = self.get_context_data()

            context["submitted"] = request.POST

            return render(
                request,
                self.template_name,
                context,
            )

    def get_context_data(self):

        stocks = get_stock_rows_with_cached_inventory(
            CoffeeStock.objects
            .select_related("variety")
            .order_by(
                "batch_number"
            )
        )

        stock_options = []

        for stock in stocks:

            for stage_value, stage_label in (
                (
                    StockStage.GREEN,
                    "Green Coffee",
                ),
                (
                    StockStage.ROASTED,
                    "Roasted Coffee",
                ),
                (
                    StockStage.GROUND,
                    "Ground Coffee",
                ),
            ):

                available = stock._stage_quantity_cache[stage_value]

                if available <= 0:
                    continue

                stock_options.append({
                    "value": (
                        f"{stock.pk}|"
                        f"{stage_value}"
                    ),
                    "stock_id": stock.pk,
                    "stage": stage_value,
                    "stage_label": stage_label,
                    "available": available,
                    "batch_number": (
                        stock.batch_number
                    ),
                    "variety": (
                        stock.variety.name
                    ),
                })

        packaged_products = []

        inventory_rows = cache_packaged_inventory_totals(
            PackagedInventory.objects
            .filter(product__is_active=True)
            .select_related(
                "product__blend",
                "product__pack_size",
            )
            .order_by(
                "product__blend__name",
                "product__pack_size__grams",
                "product__form",
            )
        )

        internal_issues_by_product = dict(
            InternalStockIssueItem.objects
            .filter(
                packaged_product_id__in=[
                    inventory.product_id
                    for inventory in inventory_rows
                ],
                packs__isnull=False,
            )
            .values("packaged_product_id")
            .annotate(total=Sum("packs"))
            .values_list("packaged_product_id", "total")
        )

        for inventory in inventory_rows:
            product = inventory.product
            available = max(
                inventory.available
                - internal_issues_by_product.get(product.pk, 0),
                0,
            )
            if available <= 0:
                continue

            packaged_products.append({
                "id": product.pk,
                "label": str(product),
                "available": available,
            })

        return {
            "accounts": (
                InternalAccount.objects
                .filter(is_active=True)
                .order_by("name")
            ),

            "stock_options": stock_options,

            "packaged_products": (
                packaged_products
            ),

            "today": timezone.localdate(),

            "stock_stages": (
                (
                    StockStage.GREEN,
                    "Green Coffee",
                ),
                (
                    StockStage.ROASTED,
                    "Roasted Coffee",
                ),
                (
                    StockStage.GROUND,
                    "Ground Coffee",
                ),
            ),
        }


from django.views.generic import DetailView


class InternalAccountDetailView(
    RoleRequiredMixin,
    DetailView,
):
  model = InternalAccount
  template_name = "internal_stock/internal_account_detail.html"
  context_object_name = "account"
  allowed_roles = (
      User.Role.ADMIN,
      User.Role.MANAGER,
      User.Role.ACCOUNTS,
  )

  def get_context_data(self, **kwargs):
    context = super().get_context_data(**kwargs)
    account = self.object

    issues = (
        account.stock_issues.select_related(
            "account",
            "issued_by",
        )
        .prefetch_related(
            "items__coffee_stock__variety",
            "items__packaged_product__blend",
            "items__packaged_product__pack_size",
        )
        .order_by(
            "-issue_date",
            "-created_at",
        )
    )

    # ---------------------------------------------
    # DATE FILTER & PERIOD HANDLING
    # ---------------------------------------------
    selected_period = self.request.GET.get("period", "all")
    from_date_raw = self.request.GET.get("from_date", "").strip()
    to_date_raw = self.request.GET.get("to_date", "").strip()

    today = timezone.now().date()
    from_date = None
    to_date = None

    if selected_period == "today":
      from_date = today
      to_date = today
    elif selected_period == "yesterday":
      from_date = today - timedelta(days=1)
      to_date = today - timedelta(days=1)
    elif selected_period == "this_week":
      from_date = today - timedelta(days=today.weekday())  # Monday start
      to_date = today
    elif selected_period == "this_month":
      from_date = today.replace(day=1)
      to_date = today
    elif selected_period == "custom" or (from_date_raw or to_date_raw):
      selected_period = "custom"
      if from_date_raw:
        from_date = parse_date(from_date_raw)
      if to_date_raw:
        to_date = parse_date(to_date_raw)
    else:
      selected_period = "all"

    # Filter QuerySet
    if from_date:
      issues = issues.filter(issue_date__gte=from_date)

    if to_date:
      # Use 23:59:59 end-of-day cutoff if issue_date is a DateTimeField
      end_datetime = datetime.combine(to_date, time.max)
      issues = issues.filter(issue_date__lte=end_datetime)

    issues = list(issues)

    # ---------------------------------------------
    # TOTALS
    # ---------------------------------------------
    total_issues = len(issues)
    total_value = sum(
        (item.total_value for issue in issues for item in issue.items.all()),
        Decimal("0.00"),
    )
    total_kg = sum(
        (
            item.quantity_kg or Decimal("0.00")
            for issue in issues
            for item in issue.items.all()
        ),
        Decimal("0.00"),
    )
    total_packs = sum(
        (item.packs or 0 for issue in issues for item in issue.items.all()),
        0,
    )

    context.update({
        "issues": issues,
        "total_issues": total_issues,
        "total_value": total_value,
        "total_kg": total_kg,
        "total_packs": total_packs,
        "selected_period": selected_period,
        "from_date": from_date.strftime("%Y-%m-%d") if from_date else "",
        "to_date": to_date.strftime("%Y-%m-%d") if to_date else "",
    })
    return context

class InternalStockIssueDetailView(
    RoleRequiredMixin,
    DetailView,
):
    model = InternalStockIssue

    template_name = (
        "internal_stock/internal_stock_issue_detail.html"
    )

    context_object_name = "issue"

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.MANAGER,
        User.Role.ACCOUNTS,
        User.Role.CASHIER,
        User.Role.PRODUCTION,
    )

    def get_queryset(self):

        return (
            InternalStockIssue.objects
            .select_related(
                "account",
                "issued_by",
            )
            .prefetch_related(
                "items__coffee_stock__variety",
                "items__packaged_product__blend",
                "items__packaged_product__pack_size",
            )
        )

    def get_context_data(self, **kwargs):

        context = super().get_context_data(**kwargs)

        items = list(
            self.object.items.all()
        )

        context["items"] = items

        context["total_value"] = sum(
            (
                item.total_value
                for item in items
            ),
            Decimal("0.00"),
        )

        return context

from datetime import timedelta

def apply_date_filter(queryset, request, date_field='issue_date'):
    period = request.GET.get('period', 'all')
    from_date = request.GET.get('from_date', '')
    to_date = request.GET.get('to_date', '')
    today = timezone.now().date()

    if period == 'today':
        queryset = queryset.filter(**{f"{date_field}": today})
    elif period == 'yesterday':
        queryset = queryset.filter(**{f"{date_field}": today - timedelta(days=1)})
    elif period == 'this_week':
        start_of_week = today - timedelta(days=today.weekday())
        queryset = queryset.filter(**{f"{date_field}__gte": start_of_week, f"{date_field}__lte": today})
    elif period == 'this_month':
        start_of_month = today.replace(day=1)
        queryset = queryset.filter(**{f"{date_field}__gte": start_of_month, f"{date_field}__lte": today})
    elif period == 'custom' or from_date or to_date:
        period = 'custom'
        if from_date:
            queryset = queryset.filter(**{f"{date_field}__gte": from_date})
        if to_date:
            queryset = queryset.filter(**{f"{date_field}__lte": to_date})

    context_data = {
        'selected_period': period,
        'from_date': from_date,
        'to_date': to_date,
    }
    return queryset, context_data

    # reports
@method_decorator(login_required, name="dispatch")
class ReportOverviewView(RoleRequiredMixin, TemplateView):
    template_name = "reports/overview.html"

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        period = resolve_report_period(self.request)

        consumption = get_stock_consumption_report(
            period
        )

        sales = get_sales_report(
            period
        )

        context.update({
            "period": period,
            "period_label": period.label,
            "preset": period.preset,

            # First executive report module
            "consumption": consumption,
            "sales": sales,
        })

        return context


@method_decorator(login_required, name="dispatch")
class StockConsumptionReportView(
    RoleRequiredMixin,
    TemplateView,
):
    template_name = "reports/stock_consumption.html"

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        period = resolve_report_period(self.request)

        report = get_stock_consumption_report(
            period
        )

        context.update({
            "period": period,
            "period_label": period.label,
            "preset": period.preset,
            **report,
        })

        return context

class SalesReportView(
    RoleRequiredMixin,
    TemplateView,
):
    template_name = "reports/sales.html"
    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
    )
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        period = resolve_report_period(self.request)
        report = get_sales_report(period)
        control = get_sales_control_report(period)
        context.update({
            "period": period,
            "period_label": period.label,
            "preset": period.preset,
            **report,
            **control,
        })
        return context

@method_decorator(login_required, name='dispatch')
class FinanceReportView(RoleRequiredMixin, TemplateView):
    template_name = 'reports/finance.html'
    allowed_roles = (User.Role.ADMIN, User.Role.ACCOUNTS)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        period = resolve_report_period(self.request)
        ctx.update(period=period, preset=period.preset, period_label=period.label,
                   **get_finance_report(period))
        return ctx
    
@method_decorator(login_required, name='dispatch')
class OperationsReportView(RoleRequiredMixin, TemplateView):
    template_name = 'reports/operations.html'
    allowed_roles = (User.Role.ADMIN, User.Role.ACCOUNTS)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        period = resolve_report_period(self.request)
        ctx.update(period=period, preset=period.preset, period_label=period.label,
                   **get_operations_report(period))
        return ctx

@method_decorator(login_required, name="dispatch")
class ExecutiveReportView(RoleRequiredMixin, TemplateView):
    template_name = "reports/executive.html"
    allowed_roles = (User.Role.ADMIN, User.Role.ACCOUNTS)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        period = resolve_report_period(self.request)
        ctx.update(period=period, preset=period.preset, period_label=period.label,
                   **get_executive_report(period))
        return ctx


@method_decorator(login_required, name='dispatch')
class ProfitabilityPlaceholderView(RoleRequiredMixin, TemplateView):
    template_name = 'reports/profitability.html'
    allowed_roles = (User.Role.ADMIN, User.Role.ACCOUNTS)


class ExecutiveExportMixin(RoleRequiredMixin):
    allowed_roles = (User.Role.ADMIN, User.Role.ACCOUNTS)

    def export_context(self):
        period = resolve_report_period(self.request)
        report = get_executive_report(period)
        return period, report


@method_decorator(login_required, name='dispatch')
class ExecutivePrintView(ExecutiveExportMixin, TemplateView):
    template_name = 'reports/executive_print.html'
    allowed_roles =(User.Role.ACCOUNTS, User.Role.ADMIN) 

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        period, report = self.export_context()
        context.update(period=period, period_label=period.label, preset=period.preset, **report)
        context['comparison_rows'] = [
            ('Sales (UGX)', report['sales_comparison']),
            ('Collections (UGX)', report['collections_comparison']),
            ('Expenses (UGX)', report['expenses_comparison']),
            ('Consumption (kg)', report['consumption_comparison']),
        ]
        for row in context['executive_operations']['process_rows']:
            row['output_kg'] = row['primary_kg'] + row['secondary_kg']
        return context


@method_decorator(login_required, name='dispatch')
class ExecutivePDFView(ExecutiveExportMixin, TemplateView):
    allowed_roles =(User.Role.ACCOUNTS, User.Role.ADMIN)
    def get(self, request, *args, **kwargs):
        period, report = self.export_context()
        pdf = pdf_bytes(period, report)
        response = HttpResponse(pdf, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="nonda-executive-{period.preset}.pdf"'
        response['Cache-Control'] = 'private, no-store'
        return response


# ============================================================
# REPORT — INTERNAL USAGE DETAIL
# ============================================================

@method_decorator(login_required, name="dispatch")
class InternalUsageReportDetailView(
    RoleRequiredMixin,
    TemplateView,
):
    template_name = "reports/internal_usage_detail.html"

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        period = resolve_report_period(self.request)

        issues = (
            InternalStockIssue.objects
            .select_related(
                "account",
                "issued_by",
            )
            .prefetch_related(
                "items__coffee_stock",
                "items__packaged_product__blend",
                "items__packaged_product__pack_size",
            )
        )

        issues = period.filter_date(
            issues,
            "issue_date",
        )

        rows = []
        account_totals = {}
        total_kg = Decimal("0.00")

        for issue in issues:

            issue_total = Decimal("0.00")
            item_rows = []

            for item in issue.items.all():

                if item.packaged_product_id:

                    kg = (
                        Decimal(item.packs or 0)
                        * Decimal(
                            str(
                                item.packaged_product.kg_per_pack
                            )
                        )
                    )

                    item_name = str(
                        item.packaged_product
                    )

                    quantity_label = (
                        f"{item.packs} packs"
                    )

                else:

                    kg = Decimal(
                        str(item.quantity_kg or 0)
                    )

                    item_name = str(
                        item.coffee_stock
                    )

                    if item.stock_stage:
                        item_name += (
                            f" · "
                            f"{item.get_stock_stage_display()}"
                        )

                    quantity_label = (
                        f"{item.quantity_kg} kg"
                    )

                issue_total += kg

                item_rows.append({
                    "name": item_name,
                    "quantity": quantity_label,
                    "kg": kg,
                })

            total_kg += issue_total

            account_name = issue.account.name

            account_totals[account_name] = (
                account_totals.get(
                    account_name,
                    Decimal("0.00"),
                )
                + issue_total
            )

            rows.append({
                "issue": issue,
                "kg": issue_total,
                "items": item_rows,
            })

        summary = [
            {
                "name": name,
                "kg": kg,
            }
            for name, kg in account_totals.items()
        ]

        summary.sort(
            key=lambda row: row["kg"],
            reverse=True,
        )

        context.update({
            "period": period,
            "period_label": period.label,
            "preset": period.preset,
            "total_kg": total_kg,
            "summary": summary,
            "rows": rows,
        })

        return context


# ============================================================
# REPORT — PRODUCTION LOSS DETAIL
# ============================================================

@method_decorator(login_required, name="dispatch")
class ProductionLossReportDetailView(
    RoleRequiredMixin,
    TemplateView,
):
    template_name = "reports/production_loss_detail.html"

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
        User.Role.MANAGER,
        User.Role.PRODUCTION,
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        period = resolve_report_period(self.request)

        processing_runs = (
            ProcessingRun.objects
            .filter(
                status="completed",
                loss_quantity__gt=0,
            )
            .select_related(
                "stock",
                "stock__variety",
                "completed_by",
            )
        )

        processing_runs = period.filter_datetime(
            processing_runs,
            "completed_at",
        ).order_by(
            "-loss_quantity",
            "-completed_at",
        )


        packaging_runs = (
            PackagingRun.objects
            .filter(
                status="completed",
                loss_kg__gt=0,
            )
            .select_related(
                "stock",
                "stock__variety",
                "product",
                "product__blend",
                "product__pack_size",
                "completed_by",
            )
        )

        packaging_runs = period.filter_datetime(
            packaging_runs,
            "completed_at",
        ).order_by(
            "-loss_kg",
            "-completed_at",
        )


        processing_total = sum(
            (
                run.loss_quantity
                for run in processing_runs
            ),
            Decimal("0.00"),
        )

        packaging_total = sum(
            (
                run.loss_kg
                for run in packaging_runs
            ),
            Decimal("0.00"),
        )

        context.update({
            "period": period,
            "period_label": period.label,
            "preset": period.preset,
            "processing_runs": processing_runs,
            "packaging_runs": packaging_runs,
            "processing_total": processing_total,
            "packaging_total": packaging_total,
            "total_loss": (
                processing_total
                + packaging_total
            ),
        })

        return context


# ============================================================
# REPORT — SALES DETAIL
# ============================================================

@method_decorator(login_required, name="dispatch")
class SalesBreakdownReportView(
    RoleRequiredMixin,
    TemplateView,
):
    template_name = "reports/sales_detail.html"

    allowed_roles = (
        User.Role.ADMIN,
        User.Role.ACCOUNTS,
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        period = resolve_report_period(
            self.request
        )

        report = get_sales_report(
            period
        )

        context.update({
            "period": period,
            "period_label": period.label,
            "preset": period.preset,
            **report,
        })

        return context

# ============================================================
# REPORT PRINT VIEWS
# Reuse the exact same report calculations.
# Only the presentation/template changes.
# ============================================================


class StockConsumptionPrintView(
    StockConsumptionReportView
):
    template_name = "reports/print/stock_consumption.html"
    allowed_roles =(User.Role.ACCOUNTS,
                     User.Role.ADMIN)


class SalesPrintView(
    SalesReportView
):
    template_name = "reports/print/sales.html"
    allowed_roles =(User.Role.ACCOUNTS,
                     User.Role.ADMIN)


class FinancePrintView(
    FinanceReportView
):
    template_name = "reports/print/finance.html"
    allowed_roles =(User.Role.ACCOUNTS,
                     User.Role.ADMIN)


class OperationsPrintView(
    OperationsReportView
):
    template_name = "reports/print/operations.html"
    allowed_roles =(User.Role.ACCOUNTS,
                     User.Role.ADMIN)


class OperationsDetailReportView(
    OperationsReportView
):
    template_name = "reports/operations_detail.html"


# views.py

def forgot_password_view(request):
    """Temporary placeholder for password reset workflow."""
    return render(request, 'auth/forgot_password.html')



# Legacy stock-transfer URL.
# New transfers are initiated from account_holder_detail.

@login_required
def process_stock_transfer(request):
    source_account_id = (
        request.POST.get("source_account")
        or request.GET.get("source_account")
    )

    if source_account_id:
        return redirect("account_holder_detail", pk=source_account_id)

    messages.info(
        request,
        "Start a stock transfer from the source account's portfolio using Transfer Stock."
    )

    return redirect("account_holder_list")
