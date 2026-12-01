"""Compatibility imports for the original deployment console API."""

from app.modules.settings.node_management import (
    edit_binding,
    manage_node,
    revoke_leases,
)

__all__ = ["edit_binding", "manage_node", "revoke_leases"]
