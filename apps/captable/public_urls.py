"""Each signer's private link, and the payment request. No login: the link is the key."""

from django.urls import path

from . import agreement_views as views

app_name = "agreement"

urlpatterns = [
    path("promoter/<int:pk>/<str:key>/", views.promoter, name="promoter"),
    path("promoter/<int:pk>/<str:key>/agreement.pdf", views.promoter_pdf, name="promoter_pdf"),
    path("<str:token>/", views.public, name="read"),
    path("<str:token>/agreement.pdf", views.public_pdf, name="pdf"),
    path("<str:token>/payment-request/", views.payment_request, name="request"),
    path("<str:token>/payment-request.pdf", views.public_request_pdf, name="request_pdf"),
]
