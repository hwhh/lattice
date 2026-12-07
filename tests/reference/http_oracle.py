"""Shared loopback proof helpers, imported by the Python proofs."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOOPBACK = "127.0.0.1"


class OracleFailure(Exception):
    pass


def require(condition, label):
    if not condition:
        raise OracleFailure(label)
