"""Harmless sandbox target module for Antigravity Notifier Phase 0 tests."""


def add(a: int, b: int) -> int:
    return a + b


if __name__ == "__main__":
    print("add(2, 3) =", add(2, 3))
