from django.contrib import admin
from django.urls import include, path, re_path
from core import views as core_views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("accounts/", include("django.contrib.auth.urls")),
    re_path(r"^$", core_views.site_public, name="site_public")
    path("", include("core.urls")),
path("", include("core.urls")),]
