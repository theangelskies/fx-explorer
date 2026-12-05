"""Will this eval run fit in what is left of today's OpenRouter free-tier requests?"""

from __future__ import annotations

import sys

from fx_explorer.agent.usage import remaining_today, requests_today
from fx_explorer.config import Settings


def fits_in_quota(settings: Settings, n_items: int, per_item: int, noun: str, force: bool) -> bool:
    """Prints the estimate. Returns False (and says how to continue) if it does not fit.
    Only applies to OpenRouter with a real model; a fake model costs nothing."""
    if settings.agent_provider != "openrouter" or settings.agent_fake:
        return True
    estimate = n_items * per_item
    left = remaining_today(settings.openrouter_daily_limit)
    used = requests_today()
    print(f"Request estimate: {n_items} {noun}s x about {per_item} model calls = about {estimate}. "
          f"Counted today: {used} of {settings.openrouter_daily_limit} (an estimate: only this app's calls are counted); about {left} left.")
    if estimate <= left or force:
        return True
    fit = left // per_item
    print(f"\nThat does not fit today. About {fit} {noun}(s) would fit. Options:\n"
          f"  * run a subset now:  --only <id>,<id>   (about {fit} {noun}s)\n"
          f"  * run the rest tomorrow (the free tier resets at 00:00 UTC), with --only for the ones not yet run\n"
          f"  * or add $10 credit on OpenRouter (the limit becomes about 1000/day) and set OPENROUTER_DAILY_LIMIT=1000\n"
          f"  * or ignore this check with --force (a daily-limit error then fails the remaining {noun}s)", file=sys.stderr)
    return False
