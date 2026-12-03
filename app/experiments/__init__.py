"""CLI experiment configuration and provenance; no new execution backend."""
# Registered application-owned trial assessors must load in every execution/report
# process; manifests cannot import code.
from app.experiments import dvla_objective as _dvla_objective  # noqa: F401
