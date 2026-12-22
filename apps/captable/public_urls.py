"""The investor's side of an agreement. No login: the token is the key."""

from django.urls import path

from . import agreement_views as views

app_name = "agreement"

urlpatterns = [
    path("<str:token>/", views.public, name="read"),
    path("<str:token>/wire/", views.wire, name="wire"),
]
