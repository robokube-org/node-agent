"""Backward-compatibility shim. Actual implementation lives in hal/protocols/berkeley_recoil_can.py."""

from .protocols.berkeley_recoil_can import BerkeleyRecoilCanDriver
from .transports.can import ensure_socketcan_up

scan_recoil_can = BerkeleyRecoilCanDriver.scan

__all__ = ["BerkeleyRecoilCanDriver", "ensure_socketcan_up", "scan_recoil_can"]
