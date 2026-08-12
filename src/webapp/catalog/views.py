from __future__ import annotations

from django.db.models import Count
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET, require_http_methods

from catalog.models import Analysis, Video
from catalog.mutations import delete_video_by_id
from catalog.serialization import video_card

DEFAULT_LIMIT = 30
MAX_LIMIT = 100


@require_GET
async def categories(request: HttpRequest) -> JsonResponse:
    rows = [
        item
        async for item in Analysis.objects.filter(
            video__tg_user_id=request.tg_user_id, category__isnull=False
        )
        .values("category")
        .annotate(n=Count("video"))
        .order_by("category")
    ]
    return JsonResponse({"categories": rows})


@require_GET
async def video_list(request: HttpRequest) -> JsonResponse:
    try:
        limit = min(int(request.GET.get("limit", DEFAULT_LIMIT)), MAX_LIMIT)
        offset = max(int(request.GET.get("offset", 0)), 0)
    except ValueError:
        return JsonResponse({"error": "limit/offset должны быть числами"}, status=400)

    qs = Video.objects.filter(tg_user_id=request.tg_user_id).select_related("analysis")
    category = request.GET.get("category")
    if category:
        qs = qs.filter(analysis__category=category)
    qs = qs.order_by("-added_at")

    videos = [item async for item in qs[offset : offset + limit]]
    return JsonResponse(
        {"videos": [video_card(v) for v in videos], "offset": offset, "limit": limit}
    )


@require_http_methods(["GET", "DELETE"])
async def video_detail_or_delete(request: HttpRequest, video_id: int) -> JsonResponse:
    if request.method == "DELETE":
        return await delete_video_by_id(request, video_id)

    try:
        video = await Video.objects.select_related("analysis").aget(
            id=video_id, tg_user_id=request.tg_user_id
        )
    except Video.DoesNotExist:
        return JsonResponse({"error": "not_found"}, status=404)
    return JsonResponse(video_card(video))
