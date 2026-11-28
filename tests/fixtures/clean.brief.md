# Goal
The user asked for an integer `clamp(value, low, high)` helper that behaves exactly as its docstring says, with unit tests.

# What I did / plan to do
WORK: I implemented `clamp` in `clamp.py` and tests in `test_clamp.py`.

# What to inspect
- `clamp.py` and `test_clamp.py` (the whole project)

# Questions / claims to verify
1. I claim `clamp` matches its docstring for every integer input, including inclusive bounds, equal bounds and inverted bounds.
2. I claim the tests cover those cases.

# Constraints and things already ruled out
- Integers only. Floats, NaN and non-numeric types are explicitly out of scope.
- No packaging, typing tools or CI setup are in scope.
