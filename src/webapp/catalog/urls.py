from django.urls import path

from catalog import mutations, search_views, views

urlpatterns = [
    path("categories/", views.categories, name="categories"),
    path("videos/", views.video_list, name="video-list"),
    # GET (деталь) и DELETE (удаление) на одном пути — REST-стиль из плана.
    path("videos/<int:video_id>/", views.video_detail_or_delete, name="video-detail"),
    path("videos/<int:video_id>/note/", mutations.edit_note, name="video-note"),
    path("search/plain/", search_views.search_plain, name="search-plain"),
    path("search/ai/", search_views.search_ai, name="search-ai"),
]
