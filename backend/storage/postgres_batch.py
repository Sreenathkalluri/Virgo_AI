"""Queue cache statements inside one PostgreSQL transaction."""

COMMANDS = frozenset({
    "ping", "get", "set", "exists", "delete", "expire", "ttl", "rename",
    "get_field", "get_fields", "has_field", "set_fields", "delete_fields", "scan_fields", "same_records",
    "queue_score", "queue_size", "put_queue_item", "queue_slice", "queue_items_by_score",
})


class TransactionBatch:
    def __init__(self, statements):
        self.statements = statements
        self.reading_immediately = False
        self.pending = []

    def lock_keys(self, *keys):
        """Lock keys in a stable order, then run validation reads immediately."""
        for key in sorted(set(keys)):
            self.statements.lock_key(key)
        self.reading_immediately = True

    def defer(self):
        """Queue the next statements for execution within the same transaction."""
        self.reading_immediately = False

    def execute(self):
        pending, self.pending = self.pending, []
        return [command(*args, **kwargs) for command, args, kwargs in pending]

    def __getattr__(self, name):
        if name not in COMMANDS:
            raise AttributeError(name)
        command = getattr(self.statements, name)

        def call(*args, **kwargs):
            if self.reading_immediately:
                return command(*args, **kwargs)
            self.pending.append((command, args, kwargs))
            return self

        return call
