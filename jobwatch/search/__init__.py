"""Search vendors behind one interface; switching vendors is a config change."""

from .base import (Link, Posting, QuotaError, SearchError, SearchRequest, SearchResult,
                   build_request)
from .jsearch import JSearchAdapter, parse_response
from .recorded import RecordedAdapter, save_recording

__all__ = ["Link", "Posting", "QuotaError", "SearchError", "SearchRequest", "SearchResult",
           "build_request", "JSearchAdapter", "parse_response", "RecordedAdapter",
           "save_recording", "VENDORS"]

VENDORS = ("jsearch",)
