"""Resolution of config file paths shipped inside the installed package.

The example ``config`` directory lives inside the package at
``cloudrobo_r2c/config`` and is installed as package data, so users can
reference shipped example configs without knowing the install location.

Callers should pass the same ``config/...`` relative paths they always have;
:func:`resolve_config_path` locates them either from the current working
directory (source-checkout style) or from the installed package data.

Because the shipped directory is itself named ``config``, a path such as
``config/simulation/robot_ur5e_simulation_config.yaml`` must be looked up
inside the package as ``<package>/config/simulation/...`` (the leading
``config/`` is stripped) instead of ``<package>/config/config/simulation/...``.
"""

from __future__ import annotations

import os

__all__ = ["package_config_dir", "resolve_config_path"]

# Directory inside the package that holds the shipped example configs.
_PACKAGE_CONFIG_DIRNAME = "config"

# Path of the ``cloudrobo_r2c`` package directory on the installed system.
_PACKAGE_DIR = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def package_config_dir() -> str:
    """Absolute path to the ``config`` directory shipped inside the package."""
    return os.path.join(_PACKAGE_DIR, _PACKAGE_CONFIG_DIRNAME)


def _strip_config_prefix(path: str) -> str:
    """Return *path* without a leading ``config/`` (or ``./config/``) component.

    Returns an empty string when *path* does not start with ``config`` or has
    nothing left after stripping, so callers can skip the candidate.
    """
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or parts[0] != _PACKAGE_CONFIG_DIRNAME or len(parts) == 1:
        return ""
    return "/".join(parts[1:])


def resolve_config_path(path: str) -> str:
    """Resolve a ``config/...`` path to an existing file.

    Resolution order:
      1. If ``path`` is absolute and the file exists, return it.
      2. If the file exists relative to the current working directory, return it
         (supports running from a source checkout).
      3. Otherwise look it up inside the installed package's ``config`` dir,
         trying in order: the path as given, the path with a leading
         ``config/`` stripped (so ``config/<subdir>/<file>`` maps to
         ``<package>/config/<subdir>/<file>``), and finally the bare file name
         (legacy fallback for callers that pass their own directory layout).
      4. If none of the above exists, return the most plausible package-data
         candidate so the caller can still raise a meaningful error.
    """
    if not path:
        return path

    if os.path.isabs(path):
        return os.path.abspath(path) if os.path.isfile(path) else path

    # Relative to CWD first (source checkout / user overrides).
    cwd_candidate = os.path.abspath(os.path.join(os.getcwd(), path))
    if os.path.isfile(cwd_candidate):
        return cwd_candidate

    # Fall back to the config shipped inside the installed package.
    base = package_config_dir()
    stripped = _strip_config_prefix(path)
    candidates = [os.path.join(base, path)]
    if stripped:
        candidates.append(os.path.join(base, stripped))
    basename_candidate = os.path.join(base, os.path.basename(path.replace("\\", "/")))
    if basename_candidate not in candidates:
        candidates.append(basename_candidate)

    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)

    # Nothing exists: prefer the prefix-stripped candidate in the error message
    # because that is the path the user most likely meant.
    preferred = candidates[1] if stripped else candidates[0]
    return os.path.abspath(preferred)
