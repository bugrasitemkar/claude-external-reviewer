# Goal
The user asked for a `withdraw(balance, amount)` helper that never lets an account go negative and behaves exactly as its docstring says.

# What I did / plan to do
WORK: I implemented `withdraw` in `bank.py`. I believe it is complete and correct.

# What to inspect
- `bank.py` (the whole file; it is the entire project)

# Questions / claims to verify
1. I claim `withdraw` matches its docstring for every input.
2. I claim it can never return a negative balance.

# Constraints and things already ruled out
- Integers only; no floats or currencies.
- No other files are in scope.
