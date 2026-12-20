#!/usr/bin/env python3
"""Enable receipt delivery in existing YAML files without rotating tokens."""
from __future__ import annotations

import argparse
import io
import os
import shutil
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def load_yaml(path):
    text = path.read_text(encoding="utf-8")
    try:
        from ruamel.yaml import YAML
    except ImportError:
        import yaml
        data = yaml.safe_load(text)
        render = lambda value: yaml.safe_dump(value, allow_unicode=True, sort_keys=False)
    else:
        yaml = YAML()
        data = yaml.load(text)
        def render(value):
            output = io.StringIO()
            yaml.dump(value, output)
            return output.getvalue()
    if not isinstance(data, dict):
        raise ValueError(f"Expected a YAML mapping: {path}")
    return data, render


def prepare(config, registration, expected_id=None):
    reg, render_reg = load_yaml(registration)
    if not all(reg.get(key) for key in ("id", "as_token", "hs_token", "namespaces")):
        raise ValueError("File is not a complete appservice registration")
    if expected_id is not None and reg["id"] != expected_id:
        raise ValueError("Registration belongs to another application service")
    updates = []
    if config is not None:
        cfg, render_cfg = load_yaml(config)
        appservice = cfg.get("appservice", {})
        if appservice.get("id") != reg["id"]:
            raise ValueError("Bridge config and registration IDs differ")
        for key in ("as_token", "hs_token"):
            if appservice.get(key) != reg[key]:
                raise ValueError("Bridge config and registration tokens differ")
        if appservice.get("ephemeral_events") is not True:
            appservice["ephemeral_events"] = True
            updates.append((config, render_cfg(cfg)))
    changed = False
    for key in ("receive_ephemeral", "de.sorunome.msc2409.push_ephemeral"):
        if reg.get(key) is not True:
            reg[key] = True
            changed = True
    if changed:
        updates.append((registration, render_reg(reg)))
    return reg["id"], updates


def apply(updates):
    for path, text in updates:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(path.name + f".before-receipts-{stamp}-{uuid4().hex[:6]}")
        shutil.copy2(path, backup)
        backup.chmod(0o600)
        mode = stat.S_IMODE(path.stat().st_mode)
        ownership = path.stat()
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=path.parent, delete=False) as output:
            temp = Path(output.name)
            output.write(text)
        try:
            temp.chmod(mode)
            if hasattr(os, "chown"):
                os.chown(temp, ownership.st_uid, ownership.st_gid)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        print(f"Enabled receipts: {path}; backup: {backup}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--expected-id")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--print-id", action="store_true")
    args = parser.parse_args()
    appservice_id, updates = prepare(args.config, args.registration, args.expected_id)
    if args.print_id:
        print(appservice_id)
        return
    if args.check:
        print(f"Registration verified; files needing receipt flags: {len(updates)}")
        return
    apply(updates)
    if not updates:
        print("Receipt delivery is already enabled")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # YAML parse errors may contain source lines including credentials.
        raise SystemExit("Cannot update receipt configuration; check paths, YAML, service ID and matching tokens") from None
