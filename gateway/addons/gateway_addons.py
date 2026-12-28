"""Master addon entry point loaded by mitmdump / mitmweb (-s)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Ensure sibling modules under /opt/gateway/addons and /opt/gateway are importable
_ADDONS_DIR = os.path.dirname(os.path.abspath(__file__))
_GATEWAY_DIR = os.path.dirname(_ADDONS_DIR)
for _dir in (_ADDONS_DIR, _GATEWAY_DIR):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from audit_sink import AuditSink
from cred_injector import CredentialInjector
from header_normalizer import HeaderNormalizer
from outbound import OutboundGuard
from policy_guard import PolicyGuard
from telemetry_audit import TelemetryAudit
from utls_upstream import UtlsUpstream
from view_budget import WebHistoryBudget


def load_private_addons(addon_dir: str | Path | None = None) -> list[object]:
    """Load optional deployment-specific private addons mounted read-only at runtime.

    Loaded AFTER OutboundGuard/CredentialInjector and BEFORE UtlsUpstream so private
    protocol bridges (e.g. Messages -> Responses adapters) see the true https://<host>:443
    request and stay strictly outside tracked git files.
    """
    target = Path(addon_dir or os.environ.get("FCLAUDE_PRIVATE_ADDONS_DIR", "/etc/fclaude/private-addons"))
    if not target.is_dir():
        return []
    loaded: list[object] = []
    for py_file in sorted(target.glob("*.py")):
        # Older installations mounted this module separately. The image owns it now.
        if py_file.name == "view_budget.py" or py_file.name.startswith("_") or not py_file.is_file():
            continue
        ns: dict[str, object] = {"__file__": str(py_file), "addons": loaded}
        exec(compile(py_file.read_text(encoding="utf-8"), str(py_file), "exec"), ns)
    return loaded


def build_addons(addon_dir: str | Path | None = None) -> list[object]:
    # A renamed legacy copy must not replace the built-in or register a second timer.
    private = [a for a in load_private_addons(addon_dir)
               if getattr(a, "name", None) != WebHistoryBudget.name]
    return [
        OutboundGuard(),
        PolicyGuard(),
        TelemetryAudit(),
        HeaderNormalizer(),
        CredentialInjector(),
        *private,
        UtlsUpstream(),
        AuditSink(),
        WebHistoryBudget(),
    ]


addons = build_addons()
