"""A small numeric helper."""


def clamp(value: int, low: int, high: int) -> int:
    """Return `value` limited to the inclusive range [low, high].

    Raises ValueError if low > high.
    """
    if low > high:
        raise ValueError("low must not be greater than high")
    if value < low:
        return low
    if value > high:
        return high
    return value
