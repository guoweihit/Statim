# SPDX-License-Identifier: GPL-3.0-or-later
"""Identify the source inputs and dynamically linked runtime used by an ns-3 run."""
import hashlib
import os
from pathlib import Path
import re
import subprocess


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1048576), b""):
            digest.update(block)
    return digest.hexdigest()


def experiment_scripts_identity(directory):
    paths = list(directory.glob("*.py")) + list((directory/"analysis").glob("*.py"))
    digest = hashlib.sha256()
    for path in sorted(paths, key=lambda p: p.relative_to(directory).as_posix()):
        digest.update(path.relative_to(directory).as_posix().encode() + b"\0" + sha(path).encode() + b"\n")
    return digest.hexdigest()


def source_identity(root):
    commit = clean = None
    if (root / ".git").exists():
        git = ["git", "-c", "safe.directory=" + str(root), "-C", str(root)]
        try:
            commit = subprocess.check_output(git + ["rev-parse", "HEAD"], stderr=subprocess.DEVNULL).decode().strip()
            clean = not subprocess.check_output(git + ["status", "--porcelain", "--untracked-files=all"],
                                                stderr=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError):
            # A bind-mounted Git worktree may refer to metadata outside the container.
            pass
    # Distributed source trees may have no Git metadata. Hash the same input set in either form.
    files = [root / name for name in ("waf", "wscript", "VERSION", "utils.py", "wutils.py",
                                      ".ns3rc", "Dockerfile.environment")]
    for subtree in ("src", "bindings", "waf-tools"):
        for parent, directories, names in os.walk(str(root / subtree)):
            directories[:] = [d for d in directories if d not in (".git", "__pycache__")]
            files.extend(Path(parent) / name for name in names if not name.endswith((".pyc", ".pyo")))
    digest = hashlib.sha256()
    for path in sorted((p for p in files if p.is_file()), key=lambda p: p.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + sha(path).encode() + b"\n")
    return dict(commit=commit, clean=clean, simulation_inputs_scheme=2, simulation_inputs_sha256=digest.hexdigest(),
                experiment_scripts_sha256=experiment_scripts_identity(root/"experiments"))


def runtime_provenance(root, binaries, env):
    image = env.get("STATIM_IMAGE_ID") or None
    if image is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("STATIM_IMAGE_ID must contain the immutable Docker image ID")
    libraries, targets = {}, {}
    for target, binary in binaries.items():
        with binary.open("rb") as stream:
            elf = stream.read(4) == b"\x7fELF"
        resolved = {}
        if elf:
            output = subprocess.check_output(["ldd", str(binary)], env=dict(env, LC_ALL="C"),
                                             stderr=subprocess.STDOUT).decode()
            for line in output.splitlines():
                name, sep, location = line.strip().partition(" => ")
                if sep and location.strip() == "not found":
                    raise RuntimeError("Unresolved runtime dependency: " + name)
                source = (location if sep else name).rsplit(" (0x", 1)[0].strip()
                if os.path.isabs(source):
                    path = str(Path(source).resolve(strict=True))
                    if path not in libraries:
                        libraries[path] = sha(Path(path))
                    resolved[name if sep else Path(source).name] = path
        targets[target] = dict(binary_sha256=sha(binary), libraries=resolved)
    return dict(source=source_identity(root), image_id=image, targets=targets, libraries=libraries)
