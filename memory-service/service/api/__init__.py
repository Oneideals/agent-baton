"""Memory API v1 transport and dispatcher (M2).

``service.api.app`` is the framework-agnostic dispatcher; ``service.api.server``
is the loopback-only stdlib HTTP/1.1 server.  Third-party web frameworks remain
absent from the runtime dependency set.
"""
