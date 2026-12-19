from __future__ import annotations

import os
from typing import TYPE_CHECKING

import frappe
import requests
from frappe.rate_limiter import rate_limit
from frappe.utils import now

if TYPE_CHECKING:
    from frappe.core.doctype.user.user import User


def mark_as_viewed(entity):
    return
    if (
        frappe.session.user == "Guest"
        or not frappe.has_permission(doctype="Drive Entity Log", ptype="create", user=frappe.session.user)
        or entity.is_folder
    ):
        return

    entity_log = frappe.db.get_value("Drive Entity Log", {"entity_name": entity.name, "user": frappe.session.user})
    if entity_log:
        frappe.db.set_value("Drive Entity Log", entity_log, "last_interaction", now(), update_modified=False)
        return
    doc = frappe.new_doc("Drive Entity Log")
    doc.entity_name = entity.name
    doc.user = frappe.session.user
    doc.last_interaction = now()
    doc.insert()
    return doc


def generate_otp():
    """Generates a cryptographically secure random OTP"""

    return int.from_bytes(os.urandom(5), byteorder="big") % 900000 + 100000


def get_country_info():
    ip = frappe.local.request_ip

    def _get_country_info():
        fields = [
            "status",
            "message",
            "continent",
            "continentCode",
            "country",
            "countryCode",
            "region",
            "regionName",
            "city",
            "district",
            "zip",
            "lat",
            "lon",
            "timezone",
            "offset",
            "currency",
            "isp",
            "org",
            "as",
            "asname",
            "reverse",
            "mobile",
            "proxy",
            "hosting",
            "query",
        ]

        try:
            res = requests.get(f"https://pro.ip-api.com/json/{ip}?fields={','.join(fields)}")
            data = res.json()
            if data.get("status") != "fail":
                return data
        except Exception:
            pass

        return {}

    return frappe.cache().hget("ip_country_map", ip, generator=_get_country_info)



def add_drive_user_role(user: User, method: str | None = None) -> None:
    """Give a new User the "Drive User" role (User `before_insert`).

    The role goes onto the caller's own document before User.validate runs, so the
    role rules apply (remove_disabled_roles, role profiles, user types) and the row is
    inserted with the User. Upstream saved a fresh copy in `after_insert`, which left
    the caller's object stale (TimestampMismatchError on insert-then-add_roles); a
    DB-only row would skip those rules and be deleted by the caller's next save
    (PR-Foundry/framework#451).
    """
    role_name = "Drive User"
    if (user.name or user.email) in ("Guest", "Administrator"):
        return

    if not frappe.db.exists("Role", role_name):
        frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": 0}).insert(ignore_permissions=True)

    user.append_roles(role_name)


def create_drive_settings(user: User, method: str | None = None) -> None:
    """Create the new User's Drive Settings and personal team (User `after_insert`).

    Linked by the user's name, not email: `Drive Settings.user` links to User by name
    (PR-Foundry/framework#449). The personal team is upstream drive's, kept from the
    split of `assign_drive_role_and_create_settings`.
    """
    from drive.api.product import create_team

    if not user.name or user.name in ("Guest", "Administrator"):
        return

    frappe.get_doc({"doctype": "Drive Settings", "user": user.name}).insert(ignore_permissions=True)

    # The team is inserted with the new user's own permissions, which come from the
    # Drive User role. add_drive_user_role leaves the role off when the role rules
    # refuse it (disabled role, a role profile without it), and the insert would then
    # raise PermissionError and abort the User insert.
    if not any(row.role == "Drive User" for row in user.get("roles", [])):
        return

    # Created as the new user so the team is owned by and shared with them.
    original_user = frappe.session.user
    try:
        frappe.set_user(user.name)
        create_team(user=user.name, team_name=user.name, personal=1)
    finally:
        frappe.set_user(original_user)
