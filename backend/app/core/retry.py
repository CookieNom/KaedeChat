import secrets


def retry_delay(attempt: int) -> float:
    # Equal jitter keeps recovering workers from reconnecting in lockstep.
    base = 1 << min(attempt, 3)
    return base * (1 + secrets.randbelow(1000) / 1000)
