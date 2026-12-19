"""Regression test for the Drive `User` after_insert hook signature introspection.

`drive/drive/utils/users.py::assign_drive_role_and_create_settings` (now split into
`add_drive_user_role` and `create_drive_settings`, framework#451) annotated its
`user` parameter as `User` without importing it. Frappe introspects every doc-event
handler's signature via `inspect.signature()` (`_accepts_method_argument`,
frappe/model/document.py), so on EVERY `User.insert` the unresolved annotation was
evaluated and raised `NameError: name 'User' is not defined` — breaking all user
creation (and any app install that seeds a User) on sites with drive installed.

The fix makes annotations non-evaluating (`from __future__ import annotations`) plus
a `TYPE_CHECKING` import, so `inspect.signature()` sees a lazy string and never
evaluates `User`.

This test reproduces the exact broken introspection — `inspect.signature()` on the
handler — which deterministically raised before the fix and succeeds after. It
creates no documents (so it leaves no data and does not depend on ERPNext test
records). The hook's runtime side effects (Drive User role + Drive Settings on a new
User) are verified separately via the dev console — see issue PR-Foundry/framework#40.
"""

import inspect
import unittest
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from drive.utils.users import add_drive_user_role, create_drive_settings


class TestDriveUserHookSignature(unittest.TestCase):
    def test_signature_introspection_does_not_raise_nameerror(self):
        # Before the fix this raised `NameError: name 'User' is not defined` — the
        # exact failure Frappe hit in _accepts_method_argument on every User.insert.
        # Letting it raise here IS the pre-fix regression signal.
        for handler in (add_drive_user_role, create_drive_settings):
            sig = inspect.signature(handler)

            # The `user` annotation must be a lazy string (PEP 563), not an evaluated name.
            self.assertEqual(sig.parameters["user"].annotation, "User")
            self.assertIn("method", sig.parameters)


class TestDriveSettingsLinksByUserName(IntegrationTestCase):
    """PR-Foundry/framework#449: the hook linked `Drive Settings.user` by email.

    `Drive Settings.user` links to User by NAME. A user whose ID is not their email
    (frappe's `test_user(generated_id=True)`) failed to insert with LinkValidationError.
    """

    def test_settings_row_links_to_user_name_when_name_differs_from_email(self):
        first_name = frappe.generate_hash(length=8)
        email = f"{first_name}@example.com"
        name = frappe.generate_hash(length=10)
        user = frappe.new_doc("User", send_welcome_email=0, email=email, first_name=first_name)
        user.flags.skip_email_from_name = True
        try:
            user.insert(set_name=name)
            self.assertNotEqual(user.name, user.email)

            self.assertTrue(frappe.db.exists("Drive Settings", {"user": user.name}))
            self.assertEqual(frappe.db.get_value("User", name, "email"), email)
            self.assertIn("Drive User", frappe.get_roles(name))
        finally:
            frappe.db.delete("Drive Settings", {"user": ["in", [name, email]]})
            if frappe.db.exists("User", name):
                frappe.delete_doc("User", name, force=True, ignore_permissions=True)


def _delete_probe_user(name: str, email: str) -> None:
    """Remove a probe User and every row its creation made, including the Contact
    that User.on_update creates (User.on_trash only unlinks it)."""
    contacts = set(frappe.get_all("Contact", filters={"user": name}, pluck="name"))
    contacts.update(frappe.get_all("Contact Email", filters={"email_id": email}, pluck="parent"))
    frappe.db.delete("Drive Settings", {"user": ["in", [name, email]]})
    if frappe.db.exists("User", name):
        frappe.delete_doc("User", name, force=True, ignore_permissions=True)
    for contact in contacts:
        if frappe.db.exists("Contact", contact):
            frappe.delete_doc("Contact", contact, force=True, ignore_permissions=True)
    frappe.db.delete("Has Role", {"parent": name})
    frappe.db.commit()


def _new_probe_user(**fields):
    email = f"{frappe.generate_hash(length=8)}@example.test"
    return frappe.get_doc(
        {
            "doctype": "User",
            "email": email,
            "first_name": "Probe",
            "user_type": "Website User",
            "send_welcome_email": 0,
            **fields,
        }
    )


class TestDriveHookLeavesCallerUserCurrent(IntegrationTestCase):
    """PR-Foundry/framework#451: the role is given through the caller's own User, before
    User.validate, so the caller's object stays current and the role rules apply."""

    def test_add_roles_after_insert_keeps_every_hook_role(self):
        # Portal sign_up and ERPNext's set_default_role insert a User, then add_roles on the
        # same object. Upstream re-saved a fresh copy (TimestampMismatchError); a DB-only row
        # was deleted by that second save as a child the caller did not know about.
        user = _new_probe_user()
        try:
            user.insert(ignore_permissions=True)
            user.add_roles("Customer")

            roles = frappe.get_roles(user.name)
            self.assertIn("Drive User", roles)
            self.assertIn("Customer", roles)
            if "wiki" in frappe.get_installed_apps():
                self.assertIn("Wiki User", roles)  # another app's hook role survives too
            self.assertIn("Drive User", {r.role for r in user.roles})
            self.assertEqual(frappe.db.count("Has Role", {"parent": user.name, "role": "Drive User"}), 1)
            self.assertTrue(frappe.db.exists("Drive Settings", {"user": user.name}))
        finally:
            _delete_probe_user(user.name, user.email)

    def test_disabled_drive_user_role_is_not_granted(self):
        # Patch the reader in-process: writing Role.disabled would change the shared site's
        # state for every concurrent test (Role.validate on disable also strips the role
        # from every user). User.remove_disabled_roles reads through frappe.get_all.
        real_get_all = frappe.get_all

        def get_all(doctype, *args, **kwargs):
            if doctype == "Role" and kwargs.get("filters") == {"disabled": 1}:
                return [frappe._dict(name="Drive User")]
            return real_get_all(doctype, *args, **kwargs)

        user = _new_probe_user()
        try:
            with patch.object(frappe, "get_all", get_all):
                user.insert(ignore_permissions=True)

            self.assertNotIn("Drive User", frappe.get_roles(user.name))
            self.assertFalse(frappe.db.exists("Has Role", {"parent": user.name, "role": "Drive User"}))
        finally:
            _delete_probe_user(user.name, user.email)

    def test_role_profile_without_drive_user_is_respected(self):
        # User.validate (populate_role_profile_roles) keeps only the roles of the user's
        # role profiles; a hook role must not slip past that.
        profile = frappe.get_doc(
            {
                "doctype": "Role Profile",
                "role_profile": f"Probe451 {frappe.generate_hash(length=6)}",
                "roles": [{"role": "Customer"}],
            }
        ).insert(ignore_permissions=True)
        user = _new_probe_user(role_profiles=[{"role_profile": profile.name}])
        try:
            user.insert(ignore_permissions=True)

            roles = frappe.get_roles(user.name)
            self.assertIn("Customer", roles)
            self.assertNotIn("Drive User", roles)
            self.assertFalse(frappe.db.exists("Has Role", {"parent": user.name, "role": "Drive User"}))
            self.assertTrue(frappe.db.exists("Drive Settings", {"user": user.name}))
            # Without the role the user can't create a Drive Team; the hook must skip the
            # personal team instead of failing the User insert with PermissionError.
            self.assertFalse(frappe.db.exists("Drive Team", {"owner": user.name, "personal": 1}))
        finally:
            _delete_probe_user(user.name, user.email)
            frappe.delete_doc("Role Profile", profile.name, force=True, ignore_permissions=True)
            frappe.db.commit()

    def test_new_drive_user_gets_a_personal_team(self):
        # Upstream drive gives every new user a personal team; the #449/#451 split of the
        # hook must keep doing that for a user who holds Drive User.
        user = _new_probe_user()
        try:
            user.insert(ignore_permissions=True)

            self.assertTrue(
                frappe.db.exists("Drive Team", {"owner": user.name, "title": user.name, "personal": 1})
            )
        finally:
            # Row deletes, not delete_doc: DriveTeam.on_trash passes `pluck=["name"]`, which
            # the v17 query builder rejects ("Invalid field type: <class 'list'>").
            for team in frappe.get_all("Drive Team", filters={"owner": user.name}, pluck="name"):
                frappe.db.delete("File", {"team": team})
                frappe.db.delete("Drive Team Member", {"parent": team})
                frappe.db.delete("Drive Team", {"name": team})
            _delete_probe_user(user.name, user.email)


class TestMissingDriveUserRoleIsCreatedWithoutDeskAccess(IntegrationTestCase):
    """PR-Foundry/framework#451: a Role created by the hook took Role's default
    desk_access 1, and User.validate (set_system_user) made the new user a System User."""

    def test_recreated_role_has_no_desk_access_and_user_stays_website_user(self):
        frappe.db.savepoint("probe451_role")
        user = _new_probe_user()
        try:
            frappe.delete_doc("Role", "Drive User", force=True, ignore_permissions=True)
            self.assertFalse(frappe.db.exists("Role", "Drive User"))

            user.insert(ignore_permissions=True)

            self.assertEqual(int(frappe.db.get_value("Role", "Drive User", "desk_access")), 0)
            self.assertEqual(frappe.db.get_value("User", user.name, "user_type"), "Website User")
        finally:
            frappe.db.rollback(save_point="probe451_role")
            _delete_probe_user(user.name, user.email)
