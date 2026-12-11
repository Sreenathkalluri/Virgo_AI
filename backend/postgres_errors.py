"""Errors exposed by PostgreSQL-backed cache operations."""


class StorageError(Exception):
    pass


class StorageConflict(StorageError):
    pass


class LeaseBusy(StorageConflict):
    """Another worker holds the requested lease."""
