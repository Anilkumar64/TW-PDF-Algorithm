"""Watch reviewed source bytes without opening PDF handles in the health thread."""

import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import subprocess
import sys


def stamp(paths):
    """Capture file metadata for change detection, including missing resources."""
    result = []
    for path in paths:
        try:
            st = path.stat()
            result.append((st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)


def is_test_receipt(record):
    """Recognize the repository's disposable receipts even after copying or reformatting."""
    reviewer = " ".join(str(record.get("reviewer", "")).casefold().split())
    return reviewer in {"fixture", "synthetic test fixture"} or record.get("test_only") is True


def receipt(raw, template, mapping, *, release=False):
    """Verify the approval against both resource hashes and read its expiry."""
    record = json.loads(raw)
    if release and is_test_receipt(record):
        raise ValueError("Test approval cannot authorize a release")
    expires = datetime.fromisoformat(record["expires_at"])
    if not (
        expires.utcoffset() is not None
        and isinstance(record["reviewer"], str)
        and record["reviewer"].strip()
        and record["template_sha256"] == template
        and record["mapping_sha256"] == mapping
    ):
        raise ValueError("Invalid approval")
    return expires


class ResourceMonitor:
    def __init__(self, manager):
        """Track the latest inspection for each template variant."""
        self.manager = manager
        self.last = {}

    def inspect(self, key, paths, fingerprint):
        """Check resource hashes and approvals and validate changed layouts in an isolated process.
        """
        pdf, mapping, approval = paths
        present = [s is not None for s in fingerprint]
        details = dict(
            zip(("templatePresent", "mappingPresent", "approvalPresent"), present)
        )
        details.update(
            templateReadable=False, mappingSchemaValid=False, approvalMatches=False
        )
        expires = None
        try:
            source = pdf.read_bytes()
            raw = mapping.read_bytes()
            hashes = sha256(source).hexdigest(), sha256(raw).hexdigest()
            if json.loads(raw)["template_sha256"] != hashes[0]:
                raise ValueError("template_sha256 mismatch")
            if self.manager.require_approval or present[2]:
                expires = receipt(
                    approval.read_bytes(), *hashes,
                    release=getattr(self.manager, "production_lambda", False),
                )
                details["approvalMatches"] = True
                details["expiresAt"] = expires.isoformat()
            if hashes != self.manager.validated_pairs.get(key):
                # New reviewed bytes must pass the full geometry check. Isolate MuPDF
                # from the worker's live renderer; the child has no audit credentials to use.
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-E",
                        "-s",
                        "-m",
                        "services.resource_monitor",
                        str(self.manager.root),
                        *key[:2],
                        str(int(key[2])),
                    ],
                    cwd=Path(__file__).resolve().parents[1],
                    env={"REQUIRE_TEMPLATE_APPROVAL": str(int(self.manager.require_approval))},
                    capture_output=True,
                    timeout=5,
                )
                if result.returncode:
                    raise ValueError("template or field layout invalid")
            details.update(templateReadable=True, mappingSchemaValid=True)
            return details, expires, True
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
        ) as exc:
            details["diagnostic"] = f"{mapping.name}: {type(exc).__name__}"
            return details, None, False

    def registry(self, now):
        """Update template availability using file changes and current approval expiry."""
        registry = self.manager.cached_document_types()
        for key, initial in self.manager.fingerprints.items():
            kind, lang, single = key
            record = registry[kind]
            states = record["applicantOnlyAvailability" if single else "availability"]
            resources = record["applicantOnlyResources" if single else "resources"]
            paths = self.manager.paths(*key)
            fingerprint = stamp(paths)
            if fingerprint == initial:
                expires = self.manager.expires.get(key)
                valid = len(self.manager._cache[key]) == 2
            else:
                if self.last.get(key, (None,))[0] != fingerprint:
                    self.last[key] = (
                        fingerprint,
                        *self.inspect(key, paths, fingerprint),
                    )
                _, details, expires, valid = self.last[key]
                resources[lang] = dict(details)
            states[lang] = (
                "READY"
                if valid and (expires is None or now < expires)
                else "MAPPING_NOT_VERIFIED"
            )
        for record in registry.values():
            record["languages"] = sorted(
                k for k, v in record["availability"].items() if v == "READY"
            )
            record["status"] = "READY" if record["languages"] else "UNAVAILABLE"
        return registry


if __name__ == "__main__":
    from services.template_manager import TemplateManager
    from services.errors import DocumentError

    root, kind, lang, single = sys.argv[1:]
    try:
        TemplateManager(root).resolve(kind, lang, bool(int(single)))
    except DocumentError:
        sys.exit(1)
