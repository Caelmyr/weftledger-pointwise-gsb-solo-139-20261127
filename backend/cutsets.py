"""Alternate namespace for cut-set planning; see :mod:`backend.matchset`."""

from .matchset import (  # noqa: F401
    create_cut_set,
    get_cut_set,
    issue_set,
    list_cut_sets,
    plan_match_set,
)

plan_cut_set = plan_match_set
preview_cut_set = plan_match_set
suggest_cut_set = plan_match_set
adopt_cut_set = create_cut_set
issue_cut_set = issue_set
