from decimal import Decimal

from django.views.generic import DetailView, ListView

from .consignment_views import FIELD_ROLES, _company_releases, _display_prefetch, _has_role

from .models import Company, StockAudit, User
from .sales_views import RoleRequiredMixin


WHOLESALE_READ_ROLES = (
    User.Role.SALES,
    User.Role.CASHIER,
    User.Role.ACCOUNTS,
    User.Role.ADMIN,
)


class WholesaleListView(RoleRequiredMixin, ListView):
    allowed_roles = WHOLESALE_READ_ROLES
    model = Company
    template_name = "wholesale/wholesale_list.html"
    context_object_name = "companies"

    def get_queryset(self):
        qs = (
            Company.objects
            .filter(arrangement="wholesale")
            .prefetch_related(
                "branches__consignment_inventories__product",
                "audits",
                _display_prefetch(),
            )
            .order_by("name")
        )

        term = self.request.GET.get("q", "").strip()

        if term:
            qs = qs.filter(name__icontains=term)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        rows = []

        total_branches = 0
        total_on_hand = 0
        total_dispatched_value = Decimal("0.00")
        total_outstanding = Decimal("0.00")

        for company in context["companies"]:

            branches = list(company.branches.all())
            releases = _company_releases(company)
            audits = list(company.audits.all())

            company_on_hand = 0
            company_dispatched_value = Decimal("0.00")

            for branch in branches:
                for inventory in branch.consignment_inventories.all():

                    quantity = inventory.total_consignment_stock

                    company_on_hand += quantity

                    price = (
                        inventory.product.selling_price
                        or Decimal("0.00")
                    )

                    company_dispatched_value += (
                        Decimal(quantity) * Decimal(price)
                    )

            billed = sum(
                (release.net_amount_due for release in releases),
                Decimal("0.00"),
            )

            paid = sum(
                (release.total_amount_paid for release in releases),
                Decimal("0.00"),
            )

            outstanding = sum(
                (release.outstanding_balance for release in releases),
                Decimal("0.00"),
            )

            pending = sum(
                audit.status == "pending_approval"
                for audit in audits
            )

            rows.append({
                "company": company,
                "branch_count": len(branches),
                "on_hand": company_on_hand,
                "dispatched_value": company_dispatched_value,
                "billed": billed,
                "paid": paid,
                "outstanding": outstanding,
                "pending": pending,
            })

            total_branches += len(branches)
            total_on_hand += company_on_hand
            total_dispatched_value += company_dispatched_value
            total_outstanding += outstanding

        context.update({
            "rows": rows,
            "query": self.request.GET.get("q", "").strip(),
            "total_branches": total_branches,
            "total_on_hand": total_on_hand,
            "total_dispatched_value": total_dispatched_value,
            "total_outstanding": total_outstanding,
        })

        return context





class WholesaleDetailView(RoleRequiredMixin, DetailView):
    allowed_roles = WHOLESALE_READ_ROLES
    model = Company
    context_object_name = 'company'
    template_name = 'wholesale/wholesale_detail.html'

    def get_queryset(self):
        return Company.objects.select_related('account_holder').prefetch_related(
            'branches__consignment_inventories', _display_prefetch(), 'audits'
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        company = self.object
        releases = _company_releases(company)
        branch_rows = []
        for branch in company.branches.prefetch_related('consignment_inventories').order_by('branch_name'):
            b_releases = [r for r in releases if r.branch_id == branch.pk]
            branch_rows.append({
                'branch': branch,
                'sku_count': branch.consignment_inventories.count(),
                'on_hand': sum(i.total_consignment_stock for i in branch.consignment_inventories.all()),
                'billed': sum((r.gross_amount for r in b_releases), Decimal('0.00')),
                'outstanding': sum((r.outstanding_balance for r in b_releases), Decimal('0.00')),
                'pending': StockAudit.objects.filter(branch=branch, status='pending_approval').count(),
            })
        ctx.update(
            branch_rows=branch_rows,
            display_value=sum((r.gross_amount for r in releases), Decimal('0.00')),
            display_paid=sum((r.total_amount_paid for r in releases), Decimal('0.00')),
            display_outstanding=sum((r.outstanding_balance for r in releases), Decimal('0.00')),
            display_on_hand=sum(r['on_hand'] for r in branch_rows),
            audits=StockAudit.objects.filter(company=company).select_related('branch', 'audited_by').order_by('-audit_date')[:12],
            can_edit=_has_role(self.request.user, FIELD_ROLES),
        )
        return ctx