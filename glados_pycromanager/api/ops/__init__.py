"""Transport-free API operations: each takes an `ApiContext` and plain values.

The FastAPI routes are thin wrappers over these, so the same operations are
testable (and scriptable) without HTTP. They run on an API worker thread: never
the GUI thread, never the hardware owner thread.
"""
