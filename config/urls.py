"""URL configuration for the Zaiham Bank project.

Wires up:
* Django's built-in admin site at ``/admin/``.
* A custom login flow (with optional 2FA) plus built-in logout.
* Django's built-in password-reset views (email-based) with custom templates.
* The ``bank`` app for everything else.
"""

from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from bank import views as bank_views

password_reset_patterns = [
    path(
        "password-reset/",
        auth_views.PasswordResetView.as_view(
            template_name="registration/password_reset_form.html",
            email_template_name="registration/password_reset_email.html",
            subject_template_name="registration/password_reset_subject.txt",
            success_url="/password-reset/done/",
        ),
        name="password_reset",
    ),
    path(
        "password-reset/done/",
        auth_views.PasswordResetDoneView.as_view(
            template_name="registration/password_reset_done.html"
        ),
        name="password_reset_done",
    ),
    path(
        "reset/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            template_name="registration/password_reset_confirm.html",
            success_url="/reset/done/",
        ),
        name="password_reset_confirm",
    ),
    path(
        "reset/done/",
        auth_views.PasswordResetCompleteView.as_view(
            template_name="registration/password_reset_complete.html"
        ),
        name="password_reset_complete",
    ),
]

urlpatterns = [
    path("admin/", admin.site.urls),
    path("login/", bank_views.login_view, name="login"),
    path("login/verify/", bank_views.two_factor_verify, name="two_factor_verify"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    *password_reset_patterns,
    path("", include("bank.urls")),
]
