from django.conf import settings
from django.urls import include, path

urlpatterns = [
    path("api/", include("catalog.urls")),
    path("", include("miniapp.urls")),
]

if settings.DEBUG:
    # В проде /static/ и /thumbs/ отдаёт nginx напрямую (см. docker/nginx) —
    # это только для локальной разработки без reverse-прокси.
    from django.conf.urls.static import static
    from django.contrib.staticfiles.urls import staticfiles_urlpatterns

    urlpatterns += staticfiles_urlpatterns()
    urlpatterns += static("/thumbs/", document_root=settings.THUMBS_DIR)
