"""全平台评分口径（2026-12-03 批次5 统一）。

用户在 2026-12-03 拍板：**评分/已售都不分商家，全平台一个数**。评分这边只有一条
规则，与 PDP 的 ``review_summary``（catalog/detail_views.py）完全一致：

1. 本地有 ACTIVE 评价 → 用本地聚合（平均值 + 条数），source="local"；
2. 否则回退爬到源站的快照 ``SpuDetail.rating_*``，source="crawler"。

店铺页、活动楼层、频道兜底原来直接读快照，只有 PDP 走本地优先——一旦有买家写
评价就会变成「列表 4.8 / 详情 4.5」。这里给列表提供批量版（一次查询覆盖整页卡片，
不逐卡查库），让所有入口读同一套规则。
"""

from django.db.models import Avg, Count

from catalog.models import SpuDetail
from reviews.models import Review


def review_summaries_for_spus(spu_ids) -> dict[int, dict]:
    """``{spu_id: {"average": str|None, "count": int, "source": str}}``。

    口径同 ``catalog/detail_views.py`` 的 ``review_summary``：本地优先、快照兜底；
    两者都没有时 ``average=None / count=0 / source="none"``（前端按「暂无评价」渲染）。
    """

    ids = {int(pk) for pk in spu_ids if pk is not None}
    if not ids:
        return {}

    local = {
        row["spu_id"]: row
        for row in Review.objects.filter(spu_id__in=ids, status=Review.Status.ACTIVE)
        .values("spu_id")
        .annotate(average=Avg("rating"), count=Count("pk"))
    }
    snapshots = {
        row.spu_id: row
        for row in SpuDetail.objects.filter(spu_id__in=ids).only(
            "spu_id", "rating_average", "rating_count"
        )
    }

    summaries: dict[int, dict] = {}
    for spu_id in ids:
        hit = local.get(spu_id)
        if hit and hit["count"]:
            summaries[spu_id] = {
                "average": str(hit["average"]) if hit["average"] is not None else None,
                "count": hit["count"],
                "source": "local",
            }
            continue
        snapshot = snapshots.get(spu_id)
        if snapshot is not None and snapshot.rating_count:
            summaries[spu_id] = {
                "average": (
                    str(snapshot.rating_average) if snapshot.rating_average is not None else None
                ),
                "count": snapshot.rating_count,
                "source": "crawler",
            }
        else:
            summaries[spu_id] = {"average": None, "count": 0, "source": "none"}
    return summaries
