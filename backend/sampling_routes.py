"""Plural module-name compatibility alias."""
from .sampling_route import *  # noqa: F401,F403
from . import sampling_route as _route  # noqa: F401

plan_sampling_routes = _route.plan_sampling_route
