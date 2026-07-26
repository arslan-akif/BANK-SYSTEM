"""URL routes for the bank app."""

from django.urls import path

from . import views

urlpatterns = [
    # Customer
    path("", views.dashboard, name="dashboard"),
    path("register/", views.register, name="register"),
    path("account/", views.account_detail, name="account_detail"),
    path("deposit/", views.deposit, name="deposit"),
    path("withdraw/", views.withdraw, name="withdraw"),
    path("transfer/", views.transfer, name="transfer"),
    path("history/", views.transaction_history, name="history"),
    path("reports/", views.reports, name="reports"),
    path("reports/export/", views.reports_csv, name="reports_csv"),
    # Loans
    path("loans/", views.loans, name="loans"),
    path("loans/<int:loan_id>/", views.loan_detail, name="loan_detail"),
    # Cards
    path("cards/", views.cards, name="cards"),
    path("cards/<int:card_id>/toggle/", views.card_toggle, name="card_toggle"),
    # Beneficiaries
    path("beneficiaries/", views.beneficiaries, name="beneficiaries"),
    path(
        "beneficiaries/<int:pk>/delete/",
        views.beneficiary_delete,
        name="beneficiary_delete",
    ),
    # Scheduled transfers
    path("scheduled/", views.scheduled_transfers, name="scheduled_transfers"),
    path(
        "scheduled/<int:pk>/cancel/",
        views.scheduled_transfer_cancel,
        name="scheduled_transfer_cancel",
    ),
    # Bill payments
    path("bills/", views.bills, name="bills"),
    # PDF statement
    path("statement/", views.statement_pdf, name="statement_pdf"),
    # Security / 2FA
    path("security/", views.security_settings, name="security_settings"),
    path("security/2fa/enable/", views.two_factor_enable, name="two_factor_enable"),
    path("security/2fa/disable/", views.two_factor_disable, name="two_factor_disable"),
    path(
        "security/2fa/recovery-codes/",
        views.two_factor_recovery_regenerate,
        name="two_factor_recovery_regenerate",
    ),
    path(
        "security/2fa/recovery-codes/pdf/",
        views.recovery_codes_pdf,
        name="recovery_codes_pdf",
    ),
    # Admin panel
    path("manage/", views.admin_dashboard, name="admin_dashboard"),
    path("manage/users/", views.admin_users, name="admin_users"),
    path("manage/accounts/", views.admin_accounts, name="admin_accounts"),
    path("manage/transactions/", views.admin_transactions, name="admin_transactions"),
    path("manage/reports/", views.admin_reports, name="admin_reports"),
    path("manage/loans/", views.admin_loans, name="admin_loans"),
    path(
        "manage/loans/<int:loan_id>/decide/",
        views.admin_loan_decide,
        name="admin_loan_decide",
    ),
    path("manage/cards/", views.admin_cards, name="admin_cards"),
    path(
        "manage/accounts/<int:account_id>/toggle/",
        views.admin_toggle_account_status,
        name="admin_toggle_account_status",
    ),
]
