"""Archive event categories shared by the timeline and aggregate statistics."""

FEED_CATEGORIES = {
    "deleted": ("deleted", "unknown_deleted"),
    "edited": ("edited",),
    "view_once": ("view_once",),
    "disappearing": ("reply_media",),
    "attachment": ("protected_media",),
    "profile": ("profile",),
}
CATEGORY_BY_KIND = {kind: category for category, kinds in FEED_CATEGORIES.items() for kind in kinds if kind != category}


def event_category(kind: str) -> str:
    return CATEGORY_BY_KIND.get(kind, kind)


def category_sql(column: str) -> str:
    cases = " ".join(f"WHEN '{kind}' THEN '{category}'" for kind, category in CATEGORY_BY_KIND.items())
    return f"CASE {column} {cases} ELSE {column} END"
