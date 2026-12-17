"""Real SMTP routing and revocation on shared authenticated endpoints."""
from __future__ import annotations

import smtplib
import unittest
from unittest.mock import patch

from ogygia.storage import OgygiaStorage, _HAS_SQLCIPHER
from tests import test_capture_service as service_tests


@unittest.skipUnless(_HAS_SQLCIPHER, "Shared SMTP acceptance requires actual SQLCipher.")
class SharedCaptureServiceTests(unittest.TestCase):
    # Reuse the disposable encrypted fixture without running the base suite a
    # second time or creating personal/default vaults.
    PASSWORD = service_tests.CaptureServiceTests.PASSWORD
    setUp = service_tests.CaptureServiceTests.setUp
    client = service_tests.CaptureServiceTests.client
    raw = staticmethod(service_tests.CaptureServiceTests.raw)
    send = service_tests.CaptureServiceTests.send

    def second(self, *, vault=None, **settings):
        vault = self.vault if vault is None else vault
        result = vault.capture_create({"name": "Second synthetic project", "enabled": True,
                                       "port": self.box["port"], **settings})
        self.manager.reconcile(vault)
        self.assertEqual(self.manager.status(vault, result["id"])["state"], "running")
        return result

    def other_vault(self):
        vault = OgygiaStorage(self.directory / "second.cbox")
        vault.open(self.PASSWORD)
        self.addCleanup(vault.close)
        self.addCleanup(vault.stop_search_index)
        self.services.enroll(vault)
        return vault

    def controller(self):
        return self.manager._listeners[self.manager.endpoint(self.box)]["controller"]

    def begin(self, client):
        self.assertEqual(client.mail("original-sender@example.test")[0], 250)
        self.assertEqual(client.rcpt("unrelated-domain@example.test")[0], 250)
        self.assertEqual(client.rcpt("blind@another.example.test")[0], 250)

    def assert_auth_denied(self, box):
        with self.client(login=False, box=box) as client:
            with self.assertRaises(smtplib.SMTPAuthenticationError) as denied:
                client.login(box["username"], box["password"])
            self.assertEqual(denied.exception.smtp_code, 535)

    def test_two_projects_share_one_socket_and_preserve_each_original_envelope(self):
        original_controller = self.controller()
        second = self.second()
        self.assertIs(self.controller(), original_controller)
        self.assertEqual(len(self.manager._listeners), 1)
        raw = self.raw("shared-projects")
        for box in (self.box, second):
            with self.client(box=box) as client:
                self.begin(client)
                self.assertEqual(client.data(raw)[0], 250)
            events = self.vault.capture_query(box["id"])
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["mail_from"], "original-sender@example.test")
            self.assertEqual(events[0]["rcpt_to"], ["unrelated-domain@example.test", "blind@another.example.test"])
            self.assertEqual(self.vault.get_original_mime_scoped(events[0]["email_id"]), raw)
        self.assert_auth_denied({**self.box, "password": second["password"]})

    def test_rotation_and_disable_reject_only_selected_mailbox_without_restarting_socket(self):
        second = self.second()
        original_controller = self.controller()
        first_client, second_client = self.client(), self.client(box=second)
        self.begin(first_client)
        self.begin(second_client)
        rotated = self.vault.capture_update(self.box["id"], {}, rotate=True)
        self.manager.reconcile(self.vault)
        self.assertIs(self.controller(), original_controller)
        self.assertEqual(first_client.data(self.raw("rotated-rejected"))[0], 451)
        self.assertEqual(first_client.mail("sender@example.test")[0], 451)
        self.assertEqual(second_client.data(self.raw("other-survives-rotation"))[0], 250)
        self.assertEqual(self.send(second_client, self.raw("other-reuses-session")), {})
        self.assert_auth_denied(self.box)
        current_client = self.client(box=rotated)
        self.begin(current_client)
        self.begin(second_client)
        self.vault.capture_update(self.box["id"], {"enabled": False})
        self.manager.reconcile(self.vault)
        self.assertIs(self.controller(), original_controller)
        self.assertEqual(current_client.data(self.raw("disabled-rejected"))[0], 451)
        self.assertEqual(second_client.data(self.raw("other-survives-disable"))[0], 250)
        self.assert_auth_denied(rotated)
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
        self.assertEqual(len(self.vault.capture_query(second["id"])), 3)
        self.assertEqual(self.manager.status(self.vault, self.box["id"])["state"], "disabled")
        self.assertEqual(self.manager.status(self.vault, second["id"])["state"], "running")

    def test_live_changes_before_reconciliation_cannot_authenticate_or_accept_mail(self):
        second = self.second()
        first_client, second_client = self.client(), self.client(box=second)
        self.vault.capture_update(self.box["id"], {}, rotate=True)
        self.assert_auth_denied(self.box)
        self.assertEqual(first_client.mail("sender@example.test")[0], 451)
        self.assertEqual(self.send(second_client), {})
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
        self.assertEqual(len(self.vault.capture_query(second["id"])), 1)

    def test_authenticated_size_bound_is_per_mailbox_for_size_and_streaming_data(self):
        small = self.second(max_message_bytes=1024)
        raw = self.raw("shared-size", size=2000)
        with self.client(box=small) as client:
            self.assertEqual(client.mail("sender@example.test", [f"SIZE={len(raw)}"])[0], 552)
            self.assertEqual(client.mail("sender@example.test")[0], 250)
            self.assertEqual(client.rcpt("recipient@example.test")[0], 250)
            self.assertEqual(client.data(raw)[0], 552)
        with self.client() as client:
            self.assertEqual(self.send(client, raw), {})
        self.assertEqual(self.vault.capture_query(small["id"]), [])
        self.assertEqual(len(self.vault.capture_query(self.box["id"])), 1)

    def test_existing_unauthenticated_connection_can_select_newly_added_project(self):
        client = self.client(login=False)
        second = self.second(max_message_bytes=20 * 1024**2)
        with self.client(login=False) as new_client:
            self.assertEqual(int(new_client.esmtp_features["size"]), second["max_message_bytes"])
        client.login(second["username"], second["password"])
        self.assertEqual(self.send(client, self.raw("new-route")), {})
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
        self.assertEqual(len(self.vault.capture_query(second["id"])), 1)

    def test_legacy_distinct_ports_keep_separate_authentication_catalogs(self):
        second = self.second(port=service_tests.available_port())
        self.assertEqual(len(self.manager._listeners), 2)
        for box in (self.box, second):
            with self.client(box=box) as client:
                self.assertEqual(self.send(client), {})
            self.assertEqual(len(self.vault.capture_query(box["id"])), 1)
        self.assert_auth_denied({**self.box, "port": second["port"]})
        self.assert_auth_denied({**second, "port": self.box["port"]})

    def test_shared_projects_count_as_one_listener_against_process_limit(self):
        with patch("ogygia.capture_service.MAX_LISTENERS", 1):
            second = self.second()
            third = self.vault.capture_create({"name": "Third synthetic project", "enabled": True,
                                               "port": service_tests.available_port()})
            self.manager.reconcile(self.vault)
        self.assertEqual(self.manager.status(self.vault, third["id"])["state"], "listener_limit")
        self.assertEqual(len(self.manager._listeners), 1)
        with self.client(box=second) as client:
            self.assertEqual(self.send(client), {})

    def test_cross_vault_equal_usernames_route_by_full_credential_and_duplicate_pairs_fail_closed(self):
        other_vault = self.other_vault()
        second = self.second(vault=other_vault)
        # Exercise legacy capture-N and restored/copied credentials even if
        # newly created usernames acquire a collision-resistant suffix later.
        with other_vault._capture_transaction() as conn:
            conn.execute("UPDATE capture_mailboxes SET username=?,revision=revision+1 WHERE account_id=?",
                         (self.box["username"], second["id"]))
        second = other_vault.capture_get(second["id"], private=True)
        self.manager.reconcile(other_vault)
        for vault, box in ((self.vault, self.box), (other_vault, second)):
            with self.client(box=box) as client:
                self.assertEqual(self.send(client, self.raw("legacy-usernames")), {})
            self.assertEqual(len(vault.capture_query(box["id"])), 1)
        with other_vault._capture_transaction() as conn:
            conn.execute("UPDATE capture_mailboxes SET password=?,revision=revision+1 WHERE account_id=?",
                         (self.box["password"], second["id"]))
        self.manager.reconcile(other_vault)
        self.assert_auth_denied(self.box)
        self.assertEqual(self.manager.status(self.vault, self.box["id"])["state"], "credential_conflict")
        with self.assertRaisesRegex(ValueError, "Rotate this mailbox credential"):
            self.manager.self_test(self.vault, self.box["id"])
        self.assertEqual(len(self.vault.capture_query(self.box["id"])), 1)
        self.assertEqual(len(other_vault.capture_query(second["id"])), 1)

    def test_service_registration_replacement_and_disable_never_cross_vault_authority(self):
        other_vault = self.other_vault()
        second = self.second(vault=other_vault)
        original_controller = self.controller()
        first_client, second_client = self.client(), self.client(box=second)
        self.begin(first_client)
        self.begin(second_client)
        # Same mailbox revision/credential, but a different service handle and
        # registration. The old session must not borrow its new authority.
        self.services.enroll(self.vault, refresh=True)
        self.manager.reconcile(self.vault)
        self.assertIs(self.controller(), original_controller)
        self.assertEqual(first_client.data(self.raw("replaced-authority"))[0], 451)
        self.assertEqual(second_client.data(self.raw("other-authority-survives"))[0], 250)
        current_client = self.client()
        self.begin(current_client)
        self.begin(second_client)
        self.services.enroll(self.vault, enabled=False)
        self.manager.reconcile(self.vault)
        self.assertIs(self.controller(), original_controller)
        self.assertEqual(current_client.data(self.raw("disabled-authority"))[0], 451)
        self.assertEqual(second_client.data(self.raw("other-disable-survives"))[0], 250)
        self.assert_auth_denied(self.box)
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
        self.assertEqual(len(other_vault.capture_query(second["id"])), 2)

    def test_shared_self_test_records_only_in_its_authenticated_project(self):
        second = self.second()
        event = self.manager.self_test(self.vault, second["id"])
        self.assertEqual(self.vault.capture_query(second["id"], run_id=event["run_id"]), [event])
        self.assertEqual(self.vault.capture_query(self.box["id"]), [])
