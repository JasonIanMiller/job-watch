"""The calibration harness: picks the screener's model and effort.

Everything here runs offline against the stand-in claude unless a gated command
is run with --live. Run data lives in the local store, never in a sync folder.
"""
