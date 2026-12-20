import os
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import Field

from .api import ACCOUNT, VIDEO, now

Account = Annotated[str, Field(pattern="^" + ACCOUNT + "$")]
Vid = Annotated[str, Field(pattern="^" + VIDEO + "$")]
VideoIds = Annotated[list[Vid], Field(min_length=1, max_length=20)]
Count = Annotated[int, Field(ge=1, le=20)]
Cursor = Annotated[int, Field(ge=0)]
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
PROFILE = (
    "open_id,union_id,avatar_url,display_name,bio_description,profile_deep_link,is_verified,"
    "username,follower_count,following_count,likes_count,video_count"
)
VIDEO_FIELDS = (
    "id,create_time,title,video_description,duration,width,height,share_url,"
    "view_count,like_count,comment_count,share_count,is_aigc"
)


def configured(account):
    """The account a read is for: the one the caller names, or the server's own when it names none.
    A gateway session leaves it out, so the model never chooses the account."""
    return account or os.getenv("TT_OPEN_ID", "")


def authorized(m, api):
    @m.tool(annotations=READ)
    def tiktok_profile(account: Account | None = None) -> dict[str, object]:
        """The authorized account's profile and totals (followers, likes, public videos)."""
        auth, _ = api.identity(configured(account))
        user = api.call("user/info/", auth, method="GET", params={"fields": PROFILE})
        return {"source": "user/info", "retrieved_at": now(), "user": user.get("user", {})}

    @m.tool(annotations=READ)
    def tiktok_videos(
        cursor: Cursor | None = None, count: Count = 20, account: Account | None = None
    ) -> dict[str, object]:
        """The account's public videos, newest first, with views, likes, comments and shares."""
        auth, _ = api.identity(configured(account))
        body = {"max_count": count, **({"cursor": cursor} if cursor is not None else {})}
        data = api.call("video/list/", auth, params={"fields": VIDEO_FIELDS}, json=body)
        return {
            "source": "video/list",
            "retrieved_at": now(),
            "videos": data.get("videos", []),
            "next_cursor": data.get("cursor") if data.get("has_more") else None,
        }

    @m.tool(annotations=READ)
    def tiktok_video_stats(ids: VideoIds, account: Account | None = None) -> dict[str, object]:
        """Current numbers for up to 20 of the account's videos, by id."""
        auth, _ = api.identity(configured(account))
        data = api.call(
            "video/query/",
            auth,
            params={"fields": VIDEO_FIELDS},
            json={"filters": {"video_ids": list(dict.fromkeys(ids))}},
        )
        return {"source": "video/query", "retrieved_at": now(), "videos": data.get("videos", [])}
