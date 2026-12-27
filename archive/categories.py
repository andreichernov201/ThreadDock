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
FEED_KINDS = repr(tuple(kind for kinds in FEED_CATEGORIES.values() for kind in kinds))

# Shared by Core and offline preparation. The SQL predicate expects archive_messages AS m.
RECORD_KINDS = repr(
    tuple(kind for category, kinds in FEED_CATEGORIES.items() if category != "profile" for kind in kinds)
)
RETAINED_MESSAGE = (
    """EXISTS (SELECT 1 FROM archive_events retained
 WHERE retained.message_id=m.id AND retained.owner_id=m.owner_id
 AND retained.kind IN """
    + RECORD_KINDS
    + ")"
)


def event_category(kind: str) -> str:
    return CATEGORY_BY_KIND.get(kind, kind)


def category_sql(column: str) -> str:
    cases = " ".join(f"WHEN '{kind}' THEN '{category}'" for kind, category in CATEGORY_BY_KIND.items())
    return f"CASE {column} {cases} ELSE {column} END"
