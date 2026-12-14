# Python 3.12 sqlite3 · migration fixture

Source: https://docs.python.org/3.12/library/sqlite3.html

## Connection signature

sqlite3.connect(database, timeout=5.0, detect_types=0, isolation_level='DEFERRED', check_same_thread=True, factory=sqlite3.Connection, cached_statements=128, uri=False, *, autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL)

## Transaction control

autocommit currently defaults to LEGACY_TRANSACTION_CONTROL. The default will change to False in a future Python release.

Changed in version 3.12: Added the autocommit parameter.

## Connection.autocommit

This attribute controls PEP 249-compliant transaction behaviour.

LEGACY_TRANSACTION_CONTROL: Pre-Python 3.12 (non-PEP 249-compliant) transaction control. See isolation_level for more details. This is currently the default value of autocommit.

The isolation_level attribute has no effect unless autocommit is LEGACY_TRANSACTION_CONTROL.

Added in version 3.12.
