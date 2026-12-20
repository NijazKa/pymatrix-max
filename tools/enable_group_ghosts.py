#!/usr/bin/env python3
"""Switch existing group messages to individual MAX ghosts, preserving YAML."""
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


def prepare(config):
    data, render = load_yaml(config)
    bridge = data.get("bridge")
    if not isinstance(bridge, dict):
        raise ValueError(f"Expected a bridge mapping: {config}")
    if bridge.get("group_messages_via_bot") is False:
        return None
    bridge["group_messages_via_bot"] = False
    return render(data)


def apply(config, text):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup = config.with_name(
        config.name + f".before-group-ghosts-{stamp}-{uuid4().hex[:6]}"
    )
    shutil.copy2(config, backup)
    backup.chmod(0o600)
    mode = stat.S_IMODE(config.stat().st_mode)
    ownership = config.stat()
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=config.parent, delete=False
    ) as output:
        temporary = Path(output.name)
        output.write(text)
    try:
        temporary.chmod(mode)
        if hasattr(os, "chown"):
            os.chown(temporary, ownership.st_uid, ownership.st_gid)
        os.replace(temporary, config)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Enabled individual MAX ghost group senders: {config}; backup: {backup}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    text = prepare(args.config)
    if args.check:
        state = "already enabled" if text is None else "needs enabling"
        print(f"Individual MAX ghost group senders: {state}")
        return
    if text is None:
        print("Individual MAX ghost group senders are already enabled")
        return
    apply(args.config, text)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Do not echo YAML errors: config files contain appservice credentials.
        raise SystemExit(
            "Cannot update group sender configuration; check the config path and YAML"
        ) from None
