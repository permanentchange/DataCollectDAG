"""Stable topological traversal compatible with Python 3.8."""
from collections import deque


class TopologicalSorter:
    def __init__(self, dependencies):
        self.dependencies = dependencies

    def static_order(self):
        pending = {key: set(values) for key, values in self.dependencies.items()}
        for values in self.dependencies.values():
            for key in values:
                pending.setdefault(key, set())
        ready = deque(key for key, values in pending.items() if not values)
        while ready:
            key = ready.popleft()
            del pending[key]
            yield key
            for child, values in pending.items():
                if key in values:
                    values.remove(key)
                    if not values:
                        ready.append(child)
        if pending:
            raise ValueError("dependency graph contains a cycle")
