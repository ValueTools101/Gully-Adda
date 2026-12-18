from .base import REGISTRY, IpoListingAdapter, IpoRecord, SourceAdapter, enabled_adapters, register  # noqa: F401


def load_all() -> None:
    """Import every adapter module so @register runs."""
    from . import html_table, manual_csv, nse  # noqa: F401
