import argparse
import getpass
import hmac
import logging
import os
from datetime import datetime, timezone

import yaml
from werkzeug.security import check_password_hash, generate_password_hash

from fenetre.config_file import (
    load_config_yaml,
    locked_config,
    read_locked,
    write_config_text,
    write_locked,
)

logger = logging.getLogger(__name__)

DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "admin"
ADMIN_ROLES = {"admin", "superadmin"}


def effective_user_role(user: dict | None) -> str:
    if not isinstance(user, dict):
        return "viewer"
    role = user.get("role", "viewer")
    if role == "superuser":
        return "superadmin"
    return role or "viewer"


def _load_raw_config(config_file_path: str) -> dict:
    if not os.path.exists(config_file_path):
        raise FileNotFoundError(f"Configuration file not found: {config_file_path}")
    return load_config_yaml(config_file_path)


def _get_effective_config(raw_config: dict) -> dict:
    if isinstance(raw_config, dict) and isinstance(raw_config.get("config"), dict):
        return raw_config["config"]
    return raw_config


def _merge_effective_config(raw_config: dict, effective_config: dict) -> dict:
    if isinstance(raw_config, dict) and isinstance(raw_config.get("config"), dict):
        updated = dict(raw_config)
        updated["config"] = effective_config
        return updated
    return effective_config


def _write_yaml(config_file_path: str, raw_config: dict) -> None:
    write_config_text(config_file_path, yaml.safe_dump(raw_config, sort_keys=False))


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def user_has_password(user: dict) -> bool:
    return bool(user.get("password_hash") or user.get("password"))


def verify_password(user: dict, password: str) -> bool:
    password_hash = user.get("password_hash")
    if password_hash:
        return check_password_hash(str(password_hash), password)
    legacy_password = user.get("password")
    if legacy_password is not None:
        return hmac.compare_digest(str(legacy_password), password)
    return False


def ensure_default_admin_user(config_file_path: str) -> bool:
    """Create admin/admin only for configs that do not have a users block yet.

    The check and the write happen under one exclusive lock, so a save in
    progress can't be read half-written (see config_file.py). A config with
    content but no global section is treated as damaged and left alone
    rather than "fixed" by writing it back with a default admin.
    """
    if not os.path.exists(config_file_path):
        raise FileNotFoundError(f"Configuration file not found: {config_file_path}")
    with locked_config(config_file_path, exclusive=True) as handle:
        raw_config = yaml.safe_load(read_locked(handle)) or {}
        config = _get_effective_config(raw_config)
        if "users" in config:
            return False
        if config and not isinstance(config.get("global"), dict):
            logger.error(
                "%s has no 'global' section and no users; it looks incomplete, "
                "so no default admin was added. Restore it from "
                "config_backups/ under work_dir.",
                config_file_path,
            )
            return False
        _add_default_admin(config)
        write_locked(
            handle,
            yaml.safe_dump(
                _merge_effective_config(raw_config, config), sort_keys=False
            ),
        )
    return True


def _add_default_admin(config: dict) -> None:
    config["users"] = {
        DEFAULT_ADMIN_USERNAME: {
            "role": "superadmin",
            "disabled": False,
            "ptz_access": "admin",
            "ptz_cameras": [],
            "password_hash": hash_password(DEFAULT_ADMIN_PASSWORD),
            "created_by": "default-bootstrap",
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    }


def authenticate_config_user(
    config_file_path: str, username: str, password: str
) -> bool:
    ensure_default_admin_user(config_file_path)
    user = authenticate_config_user_record(config_file_path, username, password)
    return bool(user and effective_user_role(user) in ADMIN_ROLES)


def authenticate_config_user_record(
    config_file_path: str, username: str, password: str
) -> dict | None:
    raw_config = _load_raw_config(config_file_path)
    config = _get_effective_config(raw_config)
    users = config.get("users") or {}
    user = users.get(username)
    if not isinstance(user, dict):
        return None
    if user.get("disabled", False):
        return None
    if not verify_password(user, password):
        return None
    user = dict(user)
    user["username"] = username
    user["role"] = effective_user_role(user)
    return user


def reset_admin_user(config_file_path: str, password: str) -> None:
    raw_config = _load_raw_config(config_file_path)
    config = _get_effective_config(raw_config)
    users = config.setdefault("users", {})
    existing = dict(users.get(DEFAULT_ADMIN_USERNAME) or {})
    existing.update(
        {
            "role": "superadmin",
            "disabled": False,
            "ptz_access": "admin",
            "ptz_cameras": existing.get("ptz_cameras", []),
            "password_hash": hash_password(password),
        }
    )
    existing.pop("password", None)
    users[DEFAULT_ADMIN_USERNAME] = existing
    _write_yaml(config_file_path, _merge_effective_config(raw_config, config))


def change_config_user_password(
    config_file_path: str,
    username: str,
    current_password: str,
    new_password: str,
) -> dict:
    username = (username or "").strip()
    if not username:
        raise ValueError("username is required.")
    if not current_password or not new_password:
        raise ValueError("current_password and new_password are required.")
    if len(new_password) < 8:
        raise ValueError("New password must be at least 8 characters.")

    raw_config = _load_raw_config(config_file_path)
    config = _get_effective_config(raw_config)
    users = config.get("users") or {}
    user = users.get(username)
    if not isinstance(user, dict) or user.get("disabled", False):
        raise PermissionError("Current user was not found.")
    if not verify_password(user, current_password):
        raise PermissionError("Current password is incorrect.")

    updated_user = dict(user)
    updated_user["password_hash"] = hash_password(new_password)
    updated_user.pop("password", None)
    updated_user["password_changed_at"] = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    users[username] = updated_user
    config["users"] = users
    _write_yaml(config_file_path, _merge_effective_config(raw_config, config))
    return dict(updated_user)


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage Fenetre admin users.")
    parser.add_argument("--config", default="/srv/fenetre/config.yaml")
    subparsers = parser.add_subparsers(dest="command", required=True)

    reset_parser = subparsers.add_parser("reset-admin")
    reset_parser.add_argument("--password")

    args = parser.parse_args()
    if args.command == "reset-admin":
        password = args.password
        if not password:
            password = getpass.getpass("New admin password: ")
        if not password:
            raise SystemExit("Password cannot be blank.")
        reset_admin_user(args.config, password)
        print(f"Reset {DEFAULT_ADMIN_USERNAME!r} admin password in {args.config}.")
