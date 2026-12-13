from django.contrib import admin
from django.urls import include, path, re_path
from core import views as core_views
from django.contrib.auth import views as auth_views
from core.forms import FinpilotLoginForm

urlpatterns = [
    path("admin/", admin.site.urls),
    path(
        "accounts/login/",
        auth_views.LoginView.as_view(
            template_name="registration/login.html",
            authentication_form=FinpilotLoginForm,
        ),
        name="login",
    ),
    # Les autres parcours d'authentification sont définis dans core/urls.py ;
    # seule la déconnexion est conservée ici.
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    re_path(r"^$", core_views.site_public, name="site_public"),
    path("", include("core.urls")),
]
