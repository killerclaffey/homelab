#!/usr/bin/env python3
"""Declarative, idempotent TrueNAS 28 RBAC & CSI API key reconciler.

Reconciles groups, privileges, users, and API key metadata declared in
`truenas/rbac/spec.yaml` against a TrueNAS host over SSH `midclt`.

Security guarantees:
  - Never prints raw API keys or Vault tokens to stdout/stderr.
  - Never writes secret values to disk.
  - Passes secrets strictly via stdin/memory directly into Kubernetes Secrets
    (`oc patch`) and HashiCorp Vault (`vault kv put ... -`).
"""

from __future__ import annotations

import argparse
import base64
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

DEFAULT_SPEC = Path(__file__).with_name("spec.yaml")


class MidcltError(RuntimeError):
    """Raised when a remote `midclt call` command fails."""


class TrueNASClient:
    """Thin SSH wrapper around TrueNAS `midclt call`."""

    def __init__(self, ssh_host: str) -> None:
        self.ssh_host = ssh_host

    def call(self, method: str, *args: Any) -> Any:
        cmd_parts = ["midclt", "call", method] + [json.dumps(a) for a in args]
        remote_cmd = " ".join(shlex.quote(p) for p in cmd_parts)
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", self.ssh_host, remote_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise MidcltError(
                f"midclt call {method} failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        out = proc.stdout.strip()
        if not out or out == "None":
            return None
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return out


def load_spec(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def fetch_state(client: TrueNASClient) -> dict[str, Any]:
    groups = {g["group"]: g for g in client.call("group.query")}
    groups_by_id = {g["id"]: g for g in groups.values()}
    privileges = {p["name"]: p for p in client.call("privilege.query")}
    users = {u["username"]: u for u in client.call("user.query")}
    api_keys = {k["name"]: k for k in client.call("api_key.query")}
    return {
        "groups": groups,
        "groups_by_id": groups_by_id,
        "privileges": privileges,
        "users": users,
        "api_keys": api_keys,
    }


def compute_group_changes(
    spec: dict[str, Any], state: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    actions: list[tuple[str, dict[str, Any]]] = []
    for desired in spec.get("groups", []):
        name = desired["name"]
        existing = state["groups"].get(name)
        if existing is None:
            actions.append(("create", desired))
            continue
        diffs: dict[str, Any] = {}
        if existing.get("gid") != desired["gid"]:
            diffs["gid"] = (existing.get("gid"), desired["gid"])
        if existing.get("smb") != desired.get("smb", False):
            diffs["smb"] = (existing.get("smb"), desired.get("smb", False))
        if sorted(existing.get("sudo_commands", [])) != sorted(
            desired.get("sudo_commands", [])
        ):
            diffs["sudo_commands"] = (
                existing.get("sudo_commands", []),
                desired.get("sudo_commands", []),
            )
        if sorted(existing.get("sudo_commands_nopasswd", [])) != sorted(
            desired.get("sudo_commands_nopasswd", [])
        ):
            diffs["sudo_commands_nopasswd"] = (
                existing.get("sudo_commands_nopasswd", []),
                desired.get("sudo_commands_nopasswd", []),
            )
        if diffs:
            actions.append(("update", {"desired": desired, "existing": existing, "diffs": diffs}))
    return actions


def compute_privilege_changes(
    spec: dict[str, Any], state: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    actions: list[tuple[str, dict[str, Any]]] = []
    for desired in spec.get("privileges", []):
        name = desired["name"]
        existing = state["privileges"].get(name)
        desired_groups = sorted(desired.get("local_groups", []))
        desired_roles = sorted(desired.get("roles", []))
        desired_web_shell = bool(desired.get("web_shell", False))
        if existing is None:
            actions.append(("create", desired))
            continue
        existing_groups = sorted(
            g["group"] for g in existing.get("local_groups", []) if isinstance(g, dict)
        )
        existing_roles = sorted(existing.get("roles", []))
        existing_web_shell = bool(existing.get("web_shell", False))
        diffs: dict[str, Any] = {}
        if existing_groups != desired_groups:
            diffs["local_groups"] = (existing_groups, desired_groups)
        if existing_roles != desired_roles:
            diffs["roles"] = (existing_roles, desired_roles)
        if existing_web_shell != desired_web_shell:
            diffs["web_shell"] = (existing_web_shell, desired_web_shell)
        if diffs:
            actions.append(("update", {"desired": desired, "existing": existing, "diffs": diffs}))
    return actions


def compute_user_changes(
    spec: dict[str, Any], state: dict[str, Any], keep_legacy_unlocked: bool = False
) -> list[tuple[str, dict[str, Any]]]:
    actions: list[tuple[str, dict[str, Any]]] = []
    for desired in spec.get("users", []):
        username = desired["username"]
        if keep_legacy_unlocked and desired.get("locked", False):
            continue
        existing = state["users"].get(username)
        if existing is None:
            actions.append(("create", desired))
            continue
        existing_primary = existing.get("group", {}).get("bsdgrp_group")
        existing_aux = sorted(
            state["groups_by_id"][gid]["group"]
            for gid in existing.get("groups", [])
            if gid in state["groups_by_id"]
        )
        desired_aux = sorted(desired.get("auxiliary_groups", []))
        diffs: dict[str, Any] = {}
        if existing.get("full_name") != desired["full_name"]:
            diffs["full_name"] = (existing.get("full_name"), desired["full_name"])
        if existing_primary != desired["primary_group"]:
            diffs["primary_group"] = (existing_primary, desired["primary_group"])
        if existing_aux != desired_aux:
            diffs["auxiliary_groups"] = (existing_aux, desired_aux)
        if existing.get("shell") != desired.get("shell", "/usr/sbin/nologin"):
            diffs["shell"] = (existing.get("shell"), desired.get("shell", "/usr/sbin/nologin"))
        if bool(existing.get("password_disabled")) != bool(
            desired.get("password_disabled", True)
        ):
            diffs["password_disabled"] = (
                bool(existing.get("password_disabled")),
                bool(desired.get("password_disabled", True)),
            )
        if bool(existing.get("locked")) != bool(desired.get("locked", False)):
            diffs["locked"] = (bool(existing.get("locked")), bool(desired.get("locked", False)))
        if bool(existing.get("smb")) != bool(desired.get("smb", False)):
            diffs["smb"] = (bool(existing.get("smb")), bool(desired.get("smb", False)))
        if sorted(existing.get("sudo_commands", [])) != sorted(
            desired.get("sudo_commands", [])
        ):
            diffs["sudo_commands"] = (
                existing.get("sudo_commands", []),
                desired.get("sudo_commands", []),
            )
        if sorted(existing.get("sudo_commands_nopasswd", [])) != sorted(
            desired.get("sudo_commands_nopasswd", [])
        ):
            diffs["sudo_commands_nopasswd"] = (
                existing.get("sudo_commands_nopasswd", []),
                desired.get("sudo_commands_nopasswd", []),
            )
        if diffs:
            actions.append(("update", {"desired": desired, "existing": existing, "diffs": diffs}))
    return actions


def compute_key_changes(
    spec: dict[str, Any], state: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    missing_keys: list[dict[str, Any]] = []
    for desired in spec.get("api_keys", []):
        existing = state["api_keys"].get(desired["name"])
        if existing is None:
            missing_keys.append(desired)
        elif existing.get("username") != desired["username"]:
            raise RuntimeError(
                f"API key {desired['name']!r} exists but belongs to "
                f"{existing.get('username')!r}, expected {desired['username']!r}"
            )
    present_absent_keys = [
        state["api_keys"][name]
        for name in spec.get("absent_keys", [])
        if name in state["api_keys"]
    ]
    return missing_keys, present_absent_keys


def print_diff(
    spec: dict[str, Any], state: dict[str, Any], keep_legacy_unlocked: bool = False
) -> bool:
    has_drift = False
    for op, item in compute_group_changes(spec, state):
        has_drift = True
        if op == "create":
            print(f"[+] Group: {item['name']} (gid={item['gid']})")
        else:
            print(f"[~] Group: {item['desired']['name']} diffs={item['diffs']}")

    for op, item in compute_privilege_changes(spec, state):
        has_drift = True
        if op == "create":
            print(
                f"[+] Privilege: {item['name']} (roles={item['roles']}, "
                f"local_groups={item['local_groups']}, web_shell={item['web_shell']})"
            )
        else:
            print(f"[~] Privilege: {item['desired']['name']} diffs={item['diffs']}")

    for op, item in compute_user_changes(spec, state, keep_legacy_unlocked):
        has_drift = True
        if op == "create":
            print(
                f"[+] User: {item['username']} (uid={item['uid']}, "
                f"group={item['primary_group']}, locked={item.get('locked', False)})"
            )
        else:
            print(f"[~] User: {item['desired']['username']} diffs={item['diffs']}")

    missing_keys, present_absent_keys = compute_key_changes(spec, state)
    for key in missing_keys:
        has_drift = True
        print(f"[+] API Key (missing): {key['name']} (username={key['username']})")
    for key in present_absent_keys:
        has_drift = True
        print(
            f"[-] API Key (should be pruned): {key['name']} "
            f"(id={key['id']}, username={key['username']})"
        )

    if not has_drift:
        print("OK: TrueNAS RBAC state matches spec.yaml (0 drift).")
    return has_drift


def apply_rbac(
    client: TrueNASClient, spec: dict[str, Any], keep_legacy_unlocked: bool = False
) -> None:
    state = fetch_state(client)

    # 1. Groups
    for op, item in compute_group_changes(spec, state):
        if op == "create":
            payload = {
                "name": item["name"],
                "gid": item["gid"],
                "smb": item.get("smb", False),
                "sudo_commands": item.get("sudo_commands", []),
                "sudo_commands_nopasswd": item.get("sudo_commands_nopasswd", []),
            }
            gid_obj = client.call("group.create", payload)
            print(f"Created group {item['name']} (id={gid_obj}, gid={item['gid']})")
        else:
            desired = item["desired"]
            existing = item["existing"]
            payload = {
                "smb": desired.get("smb", False),
                "sudo_commands": desired.get("sudo_commands", []),
                "sudo_commands_nopasswd": desired.get("sudo_commands_nopasswd", []),
            }
            client.call("group.update", existing["id"], payload)
            print(f"Updated group {desired['name']} (id={existing['id']})")

    # Refresh state so group IDs are known for privileges & users.
    state = fetch_state(client)

    # 2. Privileges
    for op, item in compute_privilege_changes(spec, state):
        desired = item if op == "create" else item["desired"]
        group_gids = [state["groups"][g]["gid"] for g in desired.get("local_groups", [])]
        payload = {
            "name": desired["name"],
            "roles": desired.get("roles", []),
            "local_groups": group_gids,
            "web_shell": bool(desired.get("web_shell", False)),
        }
        if op == "create":
            res = client.call("privilege.create", payload)
            print(f"Created privilege {desired['name']!r} (id={res.get('id')})")
        else:
            existing = item["existing"]
            client.call("privilege.update", existing["id"], payload)
            print(f"Updated privilege {desired['name']!r} (id={existing['id']})")

    # 3. Users
    for op, item in compute_user_changes(spec, state, keep_legacy_unlocked):
        desired = item if op == "create" else item["desired"]
        primary_group_id = state["groups"][desired["primary_group"]]["id"]
        aux_group_ids = [
            state["groups"][g]["id"] for g in desired.get("auxiliary_groups", [])
        ]
        if op == "create":
            payload = {
                "username": desired["username"],
                "uid": desired["uid"],
                "full_name": desired["full_name"],
                "group": primary_group_id,
                "group_create": False,
                "groups": aux_group_ids,
                "shell": desired.get("shell", "/usr/sbin/nologin"),
                "password_disabled": bool(desired.get("password_disabled", True)),
                "locked": bool(desired.get("locked", False)),
                "smb": bool(desired.get("smb", False)),
                "sudo_commands": desired.get("sudo_commands", []),
                "sudo_commands_nopasswd": desired.get("sudo_commands_nopasswd", []),
            }
            uid_obj = client.call("user.create", payload)
            created_id = uid_obj.get("id") if isinstance(uid_obj, dict) else uid_obj
            print(f"Created user {desired['username']} (id={created_id}, uid={desired['uid']})")
        else:
            existing = item["existing"]
            payload = {
                "full_name": desired["full_name"],
                "group": primary_group_id,
                "groups": aux_group_ids,
                "shell": desired.get("shell", "/usr/sbin/nologin"),
                "password_disabled": bool(desired.get("password_disabled", True)),
                "locked": bool(desired.get("locked", False)),
                "smb": bool(desired.get("smb", False)),
                "sudo_commands": desired.get("sudo_commands", []),
                "sudo_commands_nopasswd": desired.get("sudo_commands_nopasswd", []),
            }
            client.call("user.update", existing["id"], payload)
            print(f"Updated user {desired['username']} (id={existing['id']})")


def get_vault_token(vault_cfg: dict[str, Any]) -> str:
    raw = subprocess.check_output(
        [
            "oc",
            "get",
            "secret",
            vault_cfg["token_secret"],
            "-n",
            vault_cfg["namespace"],
            "-o",
            "json",
        ],
        text=True,
    )
    data = json.loads(raw)["data"]
    return base64.b64decode(data[vault_cfg["token_key"]]).decode().strip()


def write_secret_to_k8s_and_vault(
    spec: dict[str, Any], key_spec: dict[str, Any], raw_api_key: str
) -> None:
    k8s = key_spec["k8s_secret"]
    fields = dict(k8s.get("extra_fields", {}))
    fields[k8s["api_key_field"]] = raw_api_key

    # 1. Patch standalone Kubernetes Secret in-place (preserves tracking annotations).
    b64_data = {
        k: base64.b64encode(str(v).encode("utf-8")).decode("ascii")
        for k, v in fields.items()
    }
    patch_payload = json.dumps({"data": b64_data})
    subprocess.run(
        [
            "oc",
            "patch",
            "secret",
            k8s["name"],
            "-n",
            k8s["namespace"],
            "--type=merge",
            "-p",
            patch_payload,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    print(
        f"Patched K8s Secret {k8s['namespace']}/{k8s['name']} "
        f"(keys={sorted(fields.keys())})"
    )

    # 2. Write encrypted backup to Vault KV v2 via stdin (no secret in argv or stdout).
    vault_cfg = spec["vault"]
    vault_token = get_vault_token(vault_cfg)
    vault_payload = dict(fields)
    vault_payload.setdefault("username", key_spec["username"])
    vault_payload.setdefault("url", spec["target"]["truenas_url"])
    stdin_data = (vault_token + "\n" + json.dumps(vault_payload)).encode("utf-8")
    subprocess.run(
        [
            "oc",
            "exec",
            "-i",
            "-n",
            vault_cfg["namespace"],
            vault_cfg["pod"],
            "-c",
            vault_cfg["container"],
            "--",
            "sh",
            "-c",
            (
                f"IFS= read -r VAULT_TOKEN; "
                f"export VAULT_ADDR={shlex.quote(vault_cfg['addr'])} VAULT_TOKEN; "
                f"vault kv put {shlex.quote(key_spec['vault_path'])} -"
            ),
        ],
        input=stdin_data,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    print(
        f"Backed up secret to Vault {key_spec['vault_path']} "
        f"(keys={sorted(vault_payload.keys())})"
    )


def ensure_keys(client: TrueNASClient, spec: dict[str, Any]) -> None:
    state = fetch_state(client)
    missing_keys, _ = compute_key_changes(spec, state)
    if not missing_keys:
        print("All declared API keys already exist on TrueNAS.")
        return
    for key_spec in missing_keys:
        res = client.call(
            "api_key.create",
            {"name": key_spec["name"], "username": key_spec["username"]},
        )
        raw_key = res["key"]
        print(
            f"Minted TrueNAS API key {key_spec['name']!r} "
            f"(id={res['id']}, username={key_spec['username']})"
        )
        write_secret_to_k8s_and_vault(spec, key_spec, raw_key)
        targets = " ".join(key_spec.get("rollout_targets", []))
        if targets:
            ns = key_spec["k8s_secret"]["namespace"]
            print(f"Next: oc rollout restart {targets} -n {ns}")


def rotate_key(client: TrueNASClient, spec: dict[str, Any], key_name: str) -> None:
    matches = [k for k in spec.get("api_keys", []) if k["name"] == key_name]
    if not matches:
        raise SystemExit(f"Unknown API key {key_name!r} in spec.yaml")
    key_spec = matches[0]
    state = fetch_state(client)
    existing = state["api_keys"].get(key_name)
    if existing is None:
        raise SystemExit(
            f"API key {key_name!r} does not exist on TrueNAS yet; run --ensure-keys first."
        )
    res = client.call("api_key.update", existing["id"], {"reset": True})
    raw_key = res["key"]
    print(
        f"Rotated TrueNAS API key {key_name!r} "
        f"(id={existing['id']}, username={key_spec['username']})"
    )
    write_secret_to_k8s_and_vault(spec, key_spec, raw_key)
    targets = " ".join(key_spec.get("rollout_targets", []))
    if targets:
        ns = key_spec["k8s_secret"]["namespace"]
        print(f"Next: oc rollout restart {targets} -n {ns}")


def prune_keys(client: TrueNASClient, spec: dict[str, Any]) -> None:
    state = fetch_state(client)
    _, present_absent_keys = compute_key_changes(spec, state)
    if not present_absent_keys:
        print("No legacy keys to prune.")
        return
    for key in present_absent_keys:
        client.call("api_key.delete", key["id"])
        print(
            f"Deleted legacy TrueNAS API key {key['name']!r} "
            f"(id={key['id']}, username={key['username']})"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Declarative TrueNAS 28 RBAC & CSI API key reconciler."
    )
    parser.add_argument(
        "--spec",
        type=Path,
        default=DEFAULT_SPEC,
        help=f"Path to declarative RBAC spec (default: {DEFAULT_SPEC})",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--diff",
        action="store_true",
        help="Show drift between spec.yaml and TrueNAS (default, read-only).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Reconcile groups, privileges, and users on TrueNAS.",
    )
    mode.add_argument(
        "--ensure-keys",
        action="store_true",
        help="Mint missing declared API keys and store in K8s Secret + Vault.",
    )
    mode.add_argument(
        "--rotate-key",
        metavar="KEY_NAME",
        help="Reset an existing declared API key and update K8s Secret + Vault.",
    )
    mode.add_argument(
        "--prune-keys",
        action="store_true",
        help="Delete legacy API keys listed under absent_keys.",
    )
    parser.add_argument(
        "--keep-legacy-unlocked",
        action="store_true",
        help="With --diff/--apply, skip locking users marked locked=true (for zero-downtime cutover overlap).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    spec = load_spec(args.spec)
    client = TrueNASClient(spec["target"]["ssh_host"])

    if args.apply:
        apply_rbac(client, spec, keep_legacy_unlocked=args.keep_legacy_unlocked)
        return 0
    if args.ensure_keys:
        ensure_keys(client, spec)
        return 0
    if args.rotate_key:
        rotate_key(client, spec, args.rotate_key)
        return 0
    if args.prune_keys:
        prune_keys(client, spec)
        return 0

    state = fetch_state(client)
    has_drift = print_diff(spec, state, keep_legacy_unlocked=args.keep_legacy_unlocked)
    return 2 if has_drift else 0


if __name__ == "__main__":
    sys.exit(main())
