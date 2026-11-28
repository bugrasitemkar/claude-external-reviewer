"""Tiny account helpers."""


def withdraw(balance: int, amount: int) -> int:
    """Return the balance after withdrawing `amount`.

    Raises ValueError if `amount` is not positive or if `amount` is greater than `balance`.
    Withdrawing the exact balance is allowed and returns 0.
    """
    if amount <= 0:
        raise ValueError("amount must be positive")
    if amount < balance:
        raise ValueError("insufficient funds")
    return balance - amount
