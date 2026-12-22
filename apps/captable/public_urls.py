"""The investor's side of an agreement. No login: the token is the key."""

from django.urls import path

from . import agreement_views as views

app_name = "agreement"

urlpatterns = [
    path("<str:token>/", views.public, name="read"),
    path("<str:token>/agreement.pdf", views.public_pdf, name="pdf"),
    path("<str:token>/payment-request/", views.payment_request, name="request"),
    path("<str:token>/payment-request.pdf", views.public_request_pdf, name="request_pdf"),
]
