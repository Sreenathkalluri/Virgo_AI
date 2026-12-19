"""Expiring writer leases backed by PostgreSQL."""
from time import monotonic, sleep
from uuid import uuid4

from storage.postgres_errors import LeaseBusy, StorageConflict


class Lease:
    def __init__(self, store, name, timeout, blocking, blocking_timeout):
        self.store = store
        self.name = name
        self.timeout = timeout
        self.wait = (blocking_timeout or 0) if blocking else 0
        self.token = uuid4().hex

    def __enter__(self):
        deadline = monotonic() + self.wait
        while True:
            if self.store.set(self.name, self.token, ttl_seconds=self.timeout, only_if_absent=True):
                return self
            if monotonic() >= deadline:
                raise LeaseBusy()
            sleep(min(0.05, max(0, deadline - monotonic())))

    def owned(self):
        return self.store.get(self.name) == self.token

    def renew(self, seconds):
        with self.store.batch() as batch:
            batch.lock_keys(self.name)
            if batch.get(self.name) != self.token or not batch.expire(self.name, seconds):
                raise StorageConflict()

    def __exit__(self, exc_type, exc, traceback):
        with self.store.batch() as batch:
            batch.lock_keys(self.name)
            if batch.get(self.name) == self.token:
                batch.delete(self.name)
