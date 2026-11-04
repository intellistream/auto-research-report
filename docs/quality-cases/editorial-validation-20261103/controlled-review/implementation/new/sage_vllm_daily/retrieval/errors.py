"""Typed collection failures shared by transports, budgets and adapters.

Kept in its own module so that transports and the ledger can both import it
without a cycle.
"""


class CollectionError(Exception):
    def __init__(self, code: str, response_id: str | None = None):
        super().__init__(code)
        self.code = code
        self.response_id = response_id
