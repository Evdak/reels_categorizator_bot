from django.urls import path

from miniapp.views import IndexView

urlpatterns = [
    path("", IndexView.as_view(), name="index"),
]
