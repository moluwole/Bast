"""The Generic Cell Rate Algorithm, as a pure function.

GCRA keeps one number per key, the theoretical arrival time (TAT): when the bucket would be empty
again if traffic stopped now. A call is allowed when the TAT is no further ahead of `now` than the
tolerance (the burst allowance); allowing it pushes the TAT forward by one interval. One integer per key
makes it cheap to store and trivial to update atomically, in memory or in Redis alike.
"""


def gcra(tat: int | None, now: int, interval: int, tolerance: int) -> tuple[bool, int, int]:
    """Decide one hit, every time in integer microseconds (floats lose a call of a full burst once `now` is
    large). Returns `(allowed, new_tat, retry_after)`; `retry_after` is 0 if allowed.

    A refused hit leaves the TAT unchanged, so hammering a limit does not push the wait further out.
    """
    base = now if tat is None else max(tat, now)
    if base - now <= tolerance:
        return True, base + interval, 0
    # Refused implies tat is set and ahead of now by more than the tolerance.
    assert tat is not None
    return False, tat, tat - tolerance - now
