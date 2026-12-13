"""The serving-store error every backend raises (D1 and Turso).

It lives in its own module, not in pipeline.sync_d1, because the workflows run sync_d1
as a script (``python -m pipeline.sync_d1``): the script is then ``__main__`` and a
second ``pipeline.sync_d1`` is imported by other modules, so a class defined there exists
twice and ``except D1Error`` in one copy misses errors raised with the other. A class in
a module that is never run as a script exists once.
"""


class D1Error(Exception):
    """A serving-store query failed (HTTP, network or SQL). The name is kept from when D1
    was the only store; Turso's TursoError subclasses it."""
