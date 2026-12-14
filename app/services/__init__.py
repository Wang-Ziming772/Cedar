"""Service modules.

Keep this package initializer import-free. Route modules import the concrete
submodule they need, and eager re-exports here made the application fail when
the old service API changed.
"""
