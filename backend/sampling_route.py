"""Compatibility module for code that names the sampling-route workflow."""
from .routeplanner import (  # noqa: F401
    arrange_sampling_route,
    arrange_route,
    solve_route,
)
from .samples import (  # noqa: F401
    build_sample_plan,
    create_sampling_route,
    get_sampling_route,
    latest_sampling_route,
    plan_route,
    plan_sampling_route,
    replace_route_photo,
    sample_plan,
    set_station_approval,
)

# Common verb aliases.
plan_route_for_roll = plan_sampling_route
adopt_sampling_route = create_sampling_route
approve_station = set_station_approval
replace_photo_and_replan = replace_route_photo
