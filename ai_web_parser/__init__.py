"""Локальный сбор публичных страниц. Точка входа — collect_site."""

from .core import Site, collect_site

__all__ = ["Site", "collect_site"]
