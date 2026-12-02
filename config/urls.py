from django.urls import path

from fleet.views import catalog, health
from fleet.accounts import account, dispatcher, sign_in, sign_out


urlpatterns = [
    path("", catalog, name="catalog"),
    path("health/", health, name="health"),
    path("login/", sign_in, name="login"),
    path("logout/", sign_out, name="logout"),
    path("account/", account, name="account"),
    path("dispatcher/", dispatcher, name="dispatcher"),
]
