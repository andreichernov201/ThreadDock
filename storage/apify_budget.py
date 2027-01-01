"""Account-wide paid-provider reservations; the Core owns the fixed route prices."""

import hashlib
import json
import logging
import re

from core.instagram_apify import FREE_CYCLE_CENTS, RUN_CENTS, validate_cycle

MICRO_PER_CENT = 10_000
# Internal namespaces only. Accepting a name here does not configure or enable its Actor.
VIDEO_PROVIDERS = frozenset(
    {"instagram", "instagramstory", "threads", "tiktok", "youtube", "vk", "rutube", "twitch", "pinterest", "x"}
)
_STATE_LIMIT = 1024 * 1024
_OBSERVED_LEDGER_FIELDS = {"start", "end", "posts", "remaining_cents"}
logger = logging.getLogger(__name__)


def _positive(value):
    return type(value) is int and 0 < value < 2**53


def _nonnegative(value):
    return type(value) is int and 0 <= value < 2**63


def _ceil_cents(micro):
    return (micro + MICRO_PER_CENT - 1) // MICRO_PER_CENT


def _denied(reason, ledger=None):
    logger.info("apify_budget outcome=%s", reason)
    return False, ledger


def _load(saved):
    if saved is None:
        return None
    if not isinstance(saved, str) or len(saved) > _STATE_LIMIT:
        raise ValueError("Invalid budget ledger")
    ledger = json.loads(saved)
    start, end = ledger["start"], ledger["end"]
    posts = ledger["posts"]
    exact = ledger.get("charges_microusd", {})
    cap = ledger.get("monthly_cap_cents", FREE_CYCLE_CENTS)
    usage = ledger.get("account_usage_microusd", 0)
    usage_peak = ledger.get("account_usage_peak_microusd", usage)
    if (
        not _positive(start)
        or not _positive(end)
        or not 0 < end - start <= 32 * 86400
        or not _positive(cap)
        or not isinstance(posts, dict)
        or not isinstance(exact, dict)
        or not set(exact) <= set(posts)
        or any(not re.fullmatch(r"[0-9a-f]{64}", key) or not _positive(cost) for key, cost in posts.items())
        or any(not _positive(cost) or _ceil_cents(cost) != posts[key] for key, cost in exact.items())
        or not _nonnegative(ledger.get("observed_at", 0))
        or not _nonnegative(usage)
        or not _nonnegative(usage_peak)
        or usage_peak < usage
    ):
        raise ValueError("Invalid budget ledger")
    old_cents = ledger.get("available_cents")
    old_spent = ledger.get("spent")  # 0.5.x observed-usage ledger.
    legacy_spend_delta = 0
    if old_spent is not None:
        if not _nonnegative(old_spent):
            raise ValueError("Invalid old budget ledger")
        pin = ledger.get("legacy_spent_pin")
        if pin is None:
            legacy_balance = max(0, FREE_CYCLE_CENTS - old_spent)
            old_cents = legacy_balance if old_cents is None else min(old_cents, legacy_balance)
        elif not _nonnegative(pin) or pin > old_spent:
            raise ValueError("Invalid old budget checkpoint")
        else:
            legacy_spend_delta = (old_spent - pin) * MICRO_PER_CENT
    if old_cents is None:
        old_cents = ledger.get("remaining_cents")
        # 0.5.3 stored the provider account balance, not a local available
        # balance. A larger account cap is valid in that exact older schema.
        if set(ledger) == _OBSERVED_LEDGER_FIELDS and _nonnegative(old_cents):
            old_cents = min(old_cents, cap)
    if not _nonnegative(old_cents) or old_cents > cap:
        raise ValueError("Invalid available balance")
    precise = ledger.get("available_microusd", old_cents * MICRO_PER_CENT)
    if not _nonnegative(precise) or precise > cap * MICRO_PER_CENT:
        raise ValueError("Invalid exact balance")
    # Old versions only know whole cents. If a rollback consumed additional
    # credit, its lower integer balance is authoritative. Otherwise keep the
    # exact fractional remainder rather than dropping it on every reservation.
    if old_cents < precise // MICRO_PER_CENT:
        precise = old_cents * MICRO_PER_CENT
    return ledger, max(0, precise - legacy_spend_delta), exact, cap


def reserve(
    saved,
    *,
    billing,
    code,
    measurement=(),
    provider="instagram",
    max_charge_cents=None,
    max_charge_microusd=None,
    monthly_cap_cents=FREE_CYCLE_CENTS,
    now,
):
    if (
        type(provider) is not str
        or provider not in VIDEO_PROVIDERS
        or type(code) is not str
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", code)
        or (max_charge_cents is not None and not _positive(max_charge_cents))
        or not _positive(monthly_cap_cents)
    ):
        return _denied("invalid_request")
    charge = (max_charge_cents or RUN_CENTS) * MICRO_PER_CENT if max_charge_microusd is None else max_charge_microusd
    cap = monthly_cap_cents * MICRO_PER_CENT
    if (
        not _positive(charge)
        or charge > cap
        or cap >= 2**63
        or (
            max_charge_cents is not None and max_charge_microusd is not None and _ceil_cents(charge) != max_charge_cents
        )
    ):
        return _denied("invalid_charge")
    start, end, remaining = billing
    try:
        validate_cycle(start, end, remaining, now)
    except ValueError:
        logger.info("apify_budget outcome=invalid_cycle")
        raise
    available_observed = min(remaining * MICRO_PER_CENT, cap)
    if measurement:
        usage, observed = measurement
        if (
            not _nonnegative(usage)
            or type(observed) is not int
            or not max(start, int(now) - 60) <= observed <= min(end, int(now) + 5)
        ):
            logger.info("apify_budget outcome=invalid_observation")
            raise ValueError("Invalid billing observation")
        available_observed = min(available_observed, max(0, cap - usage))
    try:
        prior = _load(saved)
    except (ValueError, TypeError, KeyError, RecursionError):
        # Corrupt or uncertain state must not create new credit.
        return _denied("invalid_ledger")
    if prior and start != prior[0]["start"] and start < prior[0]["end"]:
        return _denied("overlapping_cycle")
    if prior is None or start != prior[0]["start"]:
        ledger = {"start": start, "end": end, "posts": {}}
        previous, exact, previous_cap = cap, {}, monthly_cap_cents
    else:
        ledger, previous, exact, previous_cap = prior
        if ledger["end"] != end:
            return _denied("cycle_end_mismatch")
    posts = ledger["posts"]
    usage_peak = ledger.get("account_usage_peak_microusd", ledger.get("account_usage_microusd", 0))
    if measurement:
        usage_peak = max(usage_peak, usage)
    # Remember usage above the old cap as well: increasing the local ceiling
    # must not turn a delayed, lower provider reading into unspent credit.
    available_observed = min(available_observed, max(0, cap - usage_peak))
    # Preserve 0.5.x/0.6 Instagram identities. Other providers never collide
    # solely because a numeric post ID is shared by another site.
    identity = code if provider == "instagram" else f"{provider}:{code}"
    post = hashlib.sha256(f"{start}:post:{identity}".encode("ascii")).hexdigest()
    reserved = sum(exact.get(key, cost * MICRO_PER_CENT) for key, cost in posts.items())
    # Only an operator's new configured ceiling can increase the local
    # balance within a cycle; provider observations alone cannot release it.
    previous = max(0, previous + (monthly_cap_cents - previous_cap) * MICRO_PER_CENT)
    available = min(available_observed, max(0, cap - reserved), previous)
    duplicate = post in posts
    granted = not duplicate and available >= charge
    if granted:
        available -= charge
        posts[post] = _ceil_cents(charge)
        if charge % MICRO_PER_CENT:
            exact[post] = charge
    if measurement and observed >= ledger.get("observed_at", 0):
        ledger.update(account_usage_microusd=usage, observed_at=observed)
    ledger.update(
        available_microusd=available,
        available_cents=available // MICRO_PER_CENT,
        remaining_cents=remaining,
        monthly_cap_cents=monthly_cap_cents,
        charges_microusd=exact,
        account_usage_peak_microusd=usage_peak,
    )
    if "spent" in ledger:
        ledger["spent"] = max(
            ledger["spent"], FREE_CYCLE_CENTS - ledger["available_cents"], _ceil_cents(reserved + charge * granted)
        )
        ledger["legacy_spent_pin"] = ledger["spent"]
    # Bound durable state without dropping or silently resetting reservations.
    if len(json.dumps(ledger, separators=(",", ":"))) > _STATE_LIMIT:
        return _denied("ledger_size")
    if not granted:
        return _denied("duplicate" if duplicate else "insufficient_credit", ledger)
    return True, ledger
