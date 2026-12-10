"""Post-V13 chain-of-thought enrichment and routing."""

from cot.routing import (
    ROUTE_HACK_LONG_THOUGHT,
    ROUTE_LEIYU,
    ROUTE_NONE,
    ROUTE_Q_ONLY,
    build_routing_plan,
    validate_enriched_record,
)

__all__ = [
    "ROUTE_HACK_LONG_THOUGHT",
    "ROUTE_LEIYU",
    "ROUTE_NONE",
    "ROUTE_Q_ONLY",
    "build_routing_plan",
    "validate_enriched_record",
]
