"""Explicit Secret Service backend; never selects plaintext keyring plugins.

Only the logged-in desktop user's existing, unlocked default collection is
accepted. Ogygia does not create/unlock collections or prompt in a worker thread.
The JSON profile holds an opaque reference; secrets only enter Secret Service.
"""

from __future__ import annotations

from contextlib import contextmanager
import re
import uuid

from ogygia.client_settings import ClientSettingsError

_PREFIX = "secret-service-v1:"
_ERROR = (
    "Linux Secret Service is unavailable or locked. Unlock your desktop login "
    "keyring and try again, or sign in without remembering the login."
)


@contextmanager
def _collection():
    connection = None
    try:
        import secretstorage

        connection = secretstorage.dbus_init()
        collection = secretstorage.get_collection_by_alias(connection, "default")
        collection.ensure_not_locked()
        yield collection
    except ClientSettingsError:
        raise
    except Exception:
        # Provider messages may contain secret-bearing request arguments.
        raise ClientSettingsError(_ERROR) from None
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def _attributes(reference: str, profile_id: str) -> dict[str, str]:
    if not re.fullmatch(r"secret-service-v1:[0-9a-f]{32}", reference):
        raise ClientSettingsError("The saved Linux credential reference is invalid.")
    return {"application": "ogygia-mail-vault", "schema": "remote-login-v1",
            "profile": profile_id, "reference": reference[len(_PREFIX):]}


def protect_secret(secret: str, profile_id: str) -> str:
    reference = _PREFIX + uuid.uuid4().hex
    with _collection() as collection:
        collection.create_item(
            "Ogygia remote vault login", _attributes(reference, profile_id),
            secret.encode("utf-8"), replace=False,
        )
    return reference


def unprotect_secret(reference: str, profile_id: str) -> str:
    attributes = _attributes(reference, profile_id)
    with _collection() as collection:
        items = list(collection.search_items(attributes))
        if len(items) != 1:
            raise ClientSettingsError("The saved Linux credential was not found.")
        items[0].ensure_not_locked()
        return items[0].get_secret().decode("utf-8")


def delete_secret(reference: str, profile_id: str) -> None:
    attributes = _attributes(reference, profile_id)
    with _collection() as collection:
        for item in collection.search_items(attributes):
            item.ensure_not_locked()
            item.delete()
