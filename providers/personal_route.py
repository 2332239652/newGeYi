"""One-turn personal priority; never overrides an admin route lock."""

import time


def front_names_from_allowlist(config, candidates):
    configured = config.get('foreground_provider_allowlist')
    if not configured:
        return candidates
    if not isinstance(configured, list):
        return set()
    return candidates.intersection(name.strip() for name in configured if isinstance(name, str))


def prefer(lane, kind, name, candidates):
    """Called under the lane lock."""
    if not name or kind not in ('chat', 'passive') or lane._hold_name:
        return candidates
    ceiling = lane._anchor_priority_locked()
    match = next(
        ((p, state) for p, state in lane._pairs
         if p.name == name and p.api_key and p.serves(kind)
         and (ceiling is None or p.priority >= ceiling)
         and state.cooldown_until <= time.time()), None,
    )
    if match is None:
        return candidates
    return [match, *(pair for pair in candidates if pair[0].name != name)]
