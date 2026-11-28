"""Read published GitHub releases and pin lightweight or annotated tags to commits."""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from telemax_maintenance.errors import MaintenanceError
from telemax_maintenance.runtime import installed

_latest_cache = {}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Do not forward a host token to a redirected URL."""

    def redirect_request(self, *args, **kwargs):
        """Repository moves must be configured explicitly by the operator."""
        return None


def github(config, path: str):
    """Use a fixed HTTPS API origin, bounded responses and a host-only token."""
    if config.update is None:
        raise MaintenanceError("Update policy is not configured")
    url = f"https://api.github.com/repos/{config.update.repository}/{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Telemax-Maintenance",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    try:
        with urllib.request.build_opener(NoRedirect).open(
            urllib.request.Request(url, headers=headers), timeout=15
        ) as response:
            payload = response.read(2_097_153)
        if len(payload) > 2_097_152:
            raise ValueError
        return json.loads(payload)
    except urllib.error.HTTPError as exc:
        if exc.code == 404 and path == "releases/latest":
            return None
        raise MaintenanceError(
            "GitHub request failed; check availability and host token"
        ) from exc
    except (OSError, ValueError) as exc:
        raise MaintenanceError("Cannot read GitHub release metadata") from exc


def resolve(config, release_id: int | None = None) -> dict | None:
    """Resolve only a published stable semver release, never a branch head."""
    if release_id is not None and (type(release_id) is not int or release_id <= 0):
        raise MaintenanceError("A positive release id is required")
    release = github(
        config, f"releases/{release_id}" if release_id else "releases/latest"
    )
    if release is None:
        return None
    if (
        not isinstance(release, dict)
        or release.get("draft") is not False
        or release.get("prerelease") is not False
        or not release.get("published_at")
        or type(release.get("id")) is not int
        or release["id"] <= 0
        or release_id is not None
        and release["id"] != release_id
        or not isinstance(release.get("tag_name"), str)
        or not re.fullmatch(
            r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", release["tag_name"]
        )
    ):
        raise MaintenanceError("Only published stable semver releases are supported")
    ref = github(
        config, "git/ref/tags/" + urllib.parse.quote(release["tag_name"], safe="")
    )["object"]
    seen = set()
    for _ in range(8):
        sha = ref.get("sha")
        if (
            not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or sha in seen
        ):
            raise MaintenanceError("Invalid release tag object")
        seen.add(sha)
        if ref.get("type") == "commit":
            return {
                "id": release["id"],
                "tag": release["tag_name"],
                "version": release["tag_name"].removeprefix("v"),
                "commit": sha,
                "url": f"https://github.com/{config.update.repository}/releases/tag/{release['tag_name']}",
            }
        if ref.get("type") != "tag":
            break
        ref = github(config, f"git/tags/{sha}")["object"]
    raise MaintenanceError("Release tag could not be pinned to a commit")


def version_tuple(version: str) -> tuple[int, ...]:
    """Compare stable versions numerically, including multi-digit components."""
    return tuple(int(part) for part in version.split("."))


def availability(config) -> dict:
    """Return UI metadata without claiming that checkout VERSION is installed."""
    current = installed(config)
    if config.update is None:
        raise MaintenanceError("Update policy is not configured")
    repository = config.update.repository
    cached = _latest_cache.get(repository)
    if cached and time.monotonic() - cached[0] < 300:
        release = cached[1]
    else:
        release = resolve(config)
        _latest_cache[repository] = (time.monotonic(), release)
    known = current is not None and current.get("version") is not None
    available = bool(
        release
        and (
            not known
            or version_tuple(release["version"]) > version_tuple(current["version"])
        )
    )
    return {
        "installed": {
            key: current.get(key) for key in ("version", "commit", "release_id")
        }
        if current
        else None,
        "latest": release,
        "update_available": available,
        "deployment": config.deployment,
    }
