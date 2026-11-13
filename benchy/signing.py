"""Evidence attestation seam: bundle signing + SBOM sidecars.

Phase 5 owns *signed evidence attestations* (Sigstore/cosign/SBOM); this
module provides the additive seam today without breaking unsigned v1
bundles:

- ``signature.json`` sidecar with a ``signature`` + ``sbom`` reference.
  Unsigned bundles carry no sidecar and ``benchy verify`` semantics are
  unchanged (verification passes; the signature status is reported as
  ``unsigned`` — never as invalid).
- Honest algorithms: the local signer is ``hmac-sha256`` (dev-only,
  explicitly labelled — it proves integrity against accidental edits, not
  against a key holder). Ed25519 and Sigstore/cosign signers are seams
  that engage real libraries/binaries when present and raise honestly
  when absent; they are never faked.
- SBOM sidecar (``sbom.json``, CycloneDX-lite): lists the bundle's
  artifacts (name/sha256/size) and any image digest the caller supplies.
  It never invents container SBOM data.

Wiring for the orchestrator (additive, no ``report.py`` change needed):
after ``EvidenceService.export_bundle`` writes ``manifest.json`` +
``verification.json``, call :func:`sign_bundle` / :func:`write_sbom` to
add the sidecars, and :func:`check_bundle_signature` from any
``verify_bundle`` wrapper to report signature status. The manifest
``digest`` is *not* recomputed by signing — the signature covers that
digest, so a tampered manifest invalidates the signature.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from benchy.hashing import canonical_json, now, sha256_file, sha256_json

SIGNATURE_FILENAME = "signature.json"
SBOM_FILENAME = "sbom.json"

ALGORITHM_HMAC = "hmac-sha256"
ALGORITHM_ED25519 = "ed25519"
ALGORITHM_SIGSTORE = "sigstore-cosign"

# Honest labelling: the HMAC signer is a placeholder, not Sigstore.
HMAC_LABEL = "hmac-sha256 (dev-only placeholder, not Sigstore)"


# ---------------------------------------------------------------------------
# Signers
# ---------------------------------------------------------------------------


@dataclass
class Signature:
    algorithm: str
    key_id: str
    signature: str  # hex (HMAC) or base64 (Ed25519/cosign)
    signed_at: float = field(default_factory=now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm,
            "key_id": self.key_id,
            "signature": self.signature,
            "signed_at": self.signed_at,
        }


class HmacSigner:
    """Local HMAC-SHA256 signer — honest dev placeholder, not Sigstore."""

    algorithm = ALGORITHM_HMAC

    def __init__(self, key: bytes, *, key_id: str = "dev-local"):
        if not key:
            raise ValueError("HMAC signer requires a non-empty key")
        self._key = key
        self.key_id = key_id
        self.label = HMAC_LABEL

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "HmacSigner":
        env = dict(os.environ if env is None else env)
        key = (env.get("BENCHY_SIGNING_HMAC_KEY") or "").strip()
        if not key:
            raise ValueError(
                "BENCHY_SIGNING_HMAC_KEY is not set; refusing to sign with an implicit key"
            )
        key_id = (env.get("BENCHY_SIGNING_KEY_ID") or "dev-local").strip() or "dev-local"
        return cls(key.encode("utf-8"), key_id=key_id)

    def sign_bytes(self, data: bytes) -> Signature:
        sig = hmac.new(self._key, data, hashlib.sha256).hexdigest()
        return Signature(algorithm=self.algorithm, key_id=self.key_id, signature=sig)

    def verify_bytes(self, data: bytes, signature_hex: str) -> bool:
        expected = hmac.new(self._key, data, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, (signature_hex or "").strip().lower())


class Ed25519Signer:
    """Ed25519 seam over the ``cryptography`` library (honest when absent)."""

    algorithm = ALGORITHM_ED25519

    def __init__(self, private_key: Any, *, key_id: str = "ed25519"):
        self._private_key = private_key
        self.key_id = key_id

    @classmethod
    def generate(cls, *, key_id: str = "ed25519") -> "Ed25519Signer":
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError as exc:
            raise RuntimeError(
                "Ed25519 signing requires the 'cryptography' package "
                "(pip install cryptography); it is not installed"
            ) from exc
        private_key = Ed25519PrivateKey.generate()
        return cls(private_key, key_id=key_id)

    @property
    def public_key_b64(self) -> str:
        from cryptography.hazmat.primitives import serialization

        raw = self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        return base64.b64encode(raw).decode("ascii")

    def sign_bytes(self, data: bytes) -> Signature:
        sig = self._private_key.sign(data)
        return Signature(
            algorithm=self.algorithm,
            key_id=self.key_id,
            signature=base64.b64encode(sig).decode("ascii"),
        )

    def verify_bytes(self, data: bytes, signature_b64: str) -> bool:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        raw = base64.b64decode(self.public_key_b64)
        public_key = Ed25519PublicKey.from_public_bytes(raw)
        try:
            public_key.verify(base64.b64decode(signature_b64), data)
            return True
        except (InvalidSignature, ValueError):
            return False


class SigstoreSigner:
    """Sigstore/cosign seam — engages the ``cosign`` binary when present.

    Without ``cosign`` on PATH (or without a keyless/OIDC identity) this
    raises honestly; it never produces a fake attestation.
    """

    algorithm = ALGORITHM_SIGSTORE

    def __init__(self, *, cosign: str = "cosign", key: str = ""):
        if not shutil.which(cosign):
            raise RuntimeError(
                "Sigstore signing requires the 'cosign' binary on PATH; "
                "it was not found — install sigstore/cosign to enable signed attestations"
            )
        self.cosign = cosign
        self.key = key
        self.key_id = key or "keyless"

    def sign_file(self, path: str | Path, *, output: str | Path = "") -> Path:
        cmd = [self.cosign, "sign-blob", str(path)]
        if self.key:
            cmd += ["--key", self.key]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise RuntimeError(f"cosign sign-blob failed: {result.stderr.strip()[:500]}")
        return Path(output) if output else Path(str(path) + ".sig")


# ---------------------------------------------------------------------------
# Bundle signing (sidecar only — manifest digest is covered, not changed)
# ---------------------------------------------------------------------------


def _manifest_digest(bundle: Path) -> str:
    manifest_path = bundle / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"missing manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload = {k: v for k, v in manifest.items() if k != "digest"}
    stored = str(manifest.get("digest", ""))
    recomputed = sha256_json(payload)
    if stored and recomputed != stored:
        raise ValueError("manifest digest mismatch (manifest was modified)")
    return stored or recomputed


def _signed_payload(bundle: Path) -> bytes:
    """Canonical bytes covered by the signature: manifest digest + file list."""
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    digest = _manifest_digest(bundle)
    files = sorted(
        str(p.relative_to(bundle)) for p in bundle.rglob("*") if p.is_file() and p.name != SIGNATURE_FILENAME
    )
    return canonical_json({"manifest_digest": digest, "files": files, "run_id": manifest.get("run_id", "")}).encode("utf-8")


def signer_from_env(
    env: Mapping[str, str] | None = None,
) -> HmacSigner | None:
    """Build the configured bundle signer, or ``None`` when signing is off.

    Signing is opt-in: with no ``BENCHY_SIGNING_HMAC_KEY`` (the default) no
    sidecar is written and unsigned bundles keep verifying. Set
    ``BENCHY_SIGNING_ENABLED=0`` to disable an otherwise configured key.
    Only the local HMAC placeholder is constructible from environment
    variables; Ed25519/Sigstore remain explicit programmatic seams.
    """
    env = dict(os.environ if env is None else env)
    enabled = (env.get("BENCHY_SIGNING_ENABLED") or "1").strip().lower()
    if enabled in {"0", "false", "no", "off", "disabled"}:
        return None
    if not (env.get("BENCHY_SIGNING_HMAC_KEY") or "").strip():
        return None
    algorithm = (env.get("BENCHY_SIGNING_ALGORITHM") or ALGORITHM_HMAC).strip().lower()
    if algorithm not in {"", "hmac", "hmac-sha256", ALGORITHM_HMAC}:
        raise ValueError(
            f"BENCHY_SIGNING_ALGORITHM={algorithm!r} is not constructible from the "
            "environment; use 'hmac-sha256' or sign programmatically"
        )
    return HmacSigner.from_env(env)


def sbom_enabled_from_env(env: Mapping[str, str] | None = None) -> bool:
    """SBOM sidecars default on when signing; ``BENCHY_SIGNING_SBOM=0`` skips."""
    env = dict(os.environ if env is None else env)
    value = (env.get("BENCHY_SIGNING_SBOM") or "1").strip().lower()
    return value not in {"0", "false", "no", "off", "disabled"}


def verify_sidecar_from_env(
    bundle_dir: str | Path,
    env: Mapping[str, str] | None = None,
) -> SignatureVerification:
    """Check an existing sidecar using the configured verification key.

    An unsigned bundle is ``unsigned`` (never invalid). A signed bundle with
    no configured key is reported ``unverified`` rather than pretending the
    signature is invalid; configuring the key makes the result authoritative.
    """
    sidecar = load_signature_sidecar(bundle_dir)
    if sidecar is None:
        return SignatureVerification(
            status="unsigned", ok=False,
            warnings=["bundle is unsigned; v1 bundles may be unsigned"],
        )
    env = dict(os.environ if env is None else env)
    if not (env.get("BENCHY_SIGNING_HMAC_KEY") or "").strip():
        return SignatureVerification(
            status="unverified", ok=False,
            warnings=[
                "bundle carries a signature sidecar but no BENCHY_SIGNING_HMAC_KEY "
                "is configured; set the key to verify it"
            ],
            algorithm=str(sidecar.get("algorithm", "")),
            key_id=str(sidecar.get("key_id", "")),
        )
    try:
        signer = signer_from_env(env)
    except ValueError as exc:
        return SignatureVerification(
            status="invalid", ok=False, errors=[str(exc)],
            algorithm=str(sidecar.get("algorithm", "")),
            key_id=str(sidecar.get("key_id", "")),
        )
    if signer is None:
        return SignatureVerification(
            status="unverified", ok=False,
            warnings=["bundle signing is disabled; signature not checked"],
            algorithm=str(sidecar.get("algorithm", "")),
            key_id=str(sidecar.get("key_id", "")),
        )
    return verify_signature(bundle_dir, signer)


def sign_bundle(
    bundle_dir: str | Path,
    signer: HmacSigner | Ed25519Signer,
    *,
    sbom_sha256: str = "",
) -> Path:
    """Write ``signature.json`` covering the manifest digest.

    Additive: no existing bundle file is modified. Returns the sidecar
    path. The sidecar carries the ``signature`` + ``sbom`` fields future
    bundle metadata expects, labelled with the honest algorithm.
    """
    bundle = Path(bundle_dir)
    digest = _manifest_digest(bundle)
    payload = _signed_payload(bundle)
    signature = signer.sign_bytes(payload)
    record = {
        "schema_version": 1,
        "algorithm": signature.algorithm,
        "algorithm_label": HMAC_LABEL if signature.algorithm == ALGORITHM_HMAC else signature.algorithm,
        "key_id": signature.key_id,
        "signature": signature.signature,
        "signed_at": signature.signed_at,
        "manifest_digest": digest,
        "sbom": sbom_sha256 or None,
        "run_id": json.loads((bundle / "manifest.json").read_text(encoding="utf-8")).get("run_id", ""),
    }
    sidecar = bundle / SIGNATURE_FILENAME
    sidecar.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    return sidecar


@dataclass
class SignatureVerification:
    status: str  # unsigned | valid | invalid
    ok: bool = False  # True only for "valid"
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    algorithm: str = ""
    key_id: str = ""

    @property
    def unsigned(self) -> bool:
        return self.status == "unsigned"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ok": self.ok,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "algorithm": self.algorithm,
            "key_id": self.key_id,
        }


def load_signature_sidecar(bundle_dir: str | Path) -> dict[str, Any] | None:
    path = Path(bundle_dir) / SIGNATURE_FILENAME
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"signature.json is not valid JSON: {exc}") from exc


def verify_signature(
    bundle_dir: str | Path,
    signer: HmacSigner | Ed25519Signer | bytes,
) -> SignatureVerification:
    """Verify ``signature.json`` if present. Absent → ``unsigned`` (validity unknown).

    ``signer`` is a signer/verifier instance or a raw HMAC key for the
    local placeholder. A tampered manifest or missing key yields
    ``invalid``; an unsigned bundle yields ``unsigned`` and the caller
    must *not* fail verification for that alone (additive contract).
    """
    sidecar = load_signature_sidecar(bundle_dir)
    if sidecar is None:
        return SignatureVerification(status="unsigned", ok=False,
                                     warnings=["bundle is unsigned; v1 bundles may be unsigned"])
    algorithm = str(sidecar.get("algorithm", ""))
    sig_hex = str(sidecar.get("signature", ""))
    try:
        payload = _signed_payload(Path(bundle_dir))
    except (FileNotFoundError, ValueError) as exc:
        return SignatureVerification(status="invalid", ok=False,
                                     errors=[str(exc)], algorithm=algorithm)
    verifier: Any = signer
    if isinstance(verifier, bytes):
        verifier = HmacSigner(verifier, key_id=str(sidecar.get("key_id", "dev-local")))
    if algorithm == ALGORITHM_HMAC:
        if not isinstance(verifier, HmacSigner):
            return SignatureVerification(status="invalid", ok=False,
                                         errors=["HMAC signature requires an HmacSigner or key"],
                                         algorithm=algorithm)
        if verifier.verify_bytes(payload, sig_hex):
            return SignatureVerification(status="valid", ok=True, algorithm=algorithm,
                                         key_id=str(sidecar.get("key_id", "")))
    elif algorithm == ALGORITHM_ED25519:
        if not isinstance(verifier, Ed25519Signer):
            return SignatureVerification(status="invalid", ok=False,
                                         errors=["Ed25519 signature requires an Ed25519Signer"],
                                         algorithm=algorithm)
        if verifier.verify_bytes(payload, sig_hex):
            return SignatureVerification(status="valid", ok=True, algorithm=algorithm,
                                         key_id=str(sidecar.get("key_id", "")))
    else:
        return SignatureVerification(status="invalid", ok=False,
                                     errors=[f"unsupported signature algorithm: {algorithm!r}"],
                                     algorithm=algorithm)
    return SignatureVerification(status="invalid", ok=False,
                                 errors=["signature mismatch (bundle was modified after signing)"],
                                 algorithm=algorithm,
                                 key_id=str(sidecar.get("key_id", "")))


def check_bundle_signature(
    bundle_dir: str | Path,
    signer: HmacSigner | Ed25519Signer | bytes | None = None,
) -> SignatureVerification:
    """``benchy verify`` extension entry point (additive, unsigned-safe).

    - Unsigned bundle → ``status == "unsigned"``; callers must not fail
      the bundle for this alone.
    - Signed + valid → ``status == "valid"``.
    - Signed + tampered/mismatched → ``status == "invalid"`` (fail).

    When no signer/key is supplied and the bundle is HMAC-signed, an
    HMAC verifier is built from ``BENCHY_SIGNING_HMAC_KEY`` if set;
    otherwise a signed bundle is reported ``invalid`` with an honest
    "no key" error rather than a fake pass.
    """
    sidecar = load_signature_sidecar(bundle_dir)
    if sidecar is None:
        return SignatureVerification(status="unsigned", ok=False,
                                     warnings=["bundle is unsigned; v1 bundles may be unsigned"])
    if signer is None:
        try:
            signer = HmacSigner.from_env()
        except ValueError as exc:
            return SignatureVerification(
                status="invalid", ok=False, errors=[str(exc)],
                algorithm=str(sidecar.get("algorithm", "")),
                key_id=str(sidecar.get("key_id", "")),
            )
    return verify_signature(bundle_dir, signer)


def verify_bundle_with_signature(
    service: Any,
    bundle_dir: str | Path,
    signer: HmacSigner | Ed25519Signer | bytes | None = None,
    *,
    check_secrets: bool = True,
) -> dict[str, Any]:
    """Run the v1 ``verify_bundle`` plus the additive signature check.

    The v1 result is never weakened: any v1 error fails. Signature
    status is reported alongside; ``unsigned`` never fails the bundle.
    """
    result = service.verify_bundle(bundle_dir, check_secrets=check_secrets)
    signature = check_bundle_signature(bundle_dir, signer)
    ok = result.ok and signature.status != "invalid"
    errors = list(result.errors) + list(signature.errors)
    payload = result.to_dict()
    payload["signature"] = signature.to_dict()
    payload["ok"] = ok
    payload["errors"] = errors
    return payload


# ---------------------------------------------------------------------------
# SBOM sidecar (CycloneDX-lite over bundle artifacts)
# ---------------------------------------------------------------------------


def generate_sbom_from_manifest(
    manifest: Mapping[str, Any],
    *,
    image_digests: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the SBOM dict for a bundle manifest (pure; no I/O, no invention).

    Only artifacts listed in the manifest appear. Image digests are
    included only when the caller supplies them (e.g. from the sandbox
    recipe); this function never fabricates a container SBOM.
    """
    image_digests = image_digests or {}
    components = [
        {
            "name": str(a.get("name", "")),
            "sha256": str(a.get("sha256", "")),
            "size": a.get("size", 0),
            "media_type": a.get("media_type", "application/octet-stream"),
            "kind": a.get("kind", "artifact"),
        }
        for a in (manifest.get("artifacts") or [])
    ]
    for label, digest in sorted(image_digests.items()):
        components.append({"name": label, "sha256": digest, "size": 0,
                           "media_type": "application/vnd.docker.distribution.manifest.v2+json",
                           "kind": "image"})
    return {
        "bom-format": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:benchy-{manifest.get('run_id', 'run')}",
        "metadata": {
            "component": {"type": "application", "name": f"benchy-bundle:{manifest.get('run_id', '')}",
                          "bom-ref": manifest.get("run_id", "")},
            "tools": [{"vendor": "benchy", "name": "sbom-lite", "version": "1.0"}],
        },
        "components": components,
    }


def write_sbom(
    bundle_dir: str | Path,
    *,
    image_digests: Mapping[str, str] | None = None,
) -> Path:
    """Write ``sbom.json`` for an exported bundle. Returns the path + digest sidecar."""
    bundle = Path(bundle_dir)
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sbom = generate_sbom_from_manifest(manifest, image_digests=image_digests)
    sidecar = bundle / SBOM_FILENAME
    sidecar.write_text(json.dumps(sbom, indent=2, sort_keys=True), encoding="utf-8")
    return sidecar


def sbom_sha256(bundle_dir: str | Path) -> str:
    path = Path(bundle_dir) / SBOM_FILENAME
    return sha256_file(path) if path.exists() else ""


def sign_bundle_with_sbom(
    bundle_dir: str | Path,
    signer: "HmacSigner | Ed25519Signer",
    *,
    image_digests: Mapping[str, str] | None = None,
) -> dict[str, Path]:
    """Generate the SBOM sidecar then sign the bundle (signature cites it)."""
    sbom_path = write_sbom(bundle_dir, image_digests=image_digests)
    sig_path = sign_bundle(bundle_dir, signer, sbom_sha256=sbom_sha256(bundle_dir))
    return {"sbom": sbom_path, "signature": sig_path}


__all__ = [
    "ALGORITHM_ED25519",
    "ALGORITHM_HMAC",
    "ALGORITHM_SIGSTORE",
    "HMAC_LABEL",
    "SBOM_FILENAME",
    "SIGNATURE_FILENAME",
    "Ed25519Signer",
    "HmacSigner",
    "SigstoreSigner",
    "Signature",
    "SignatureVerification",
    "check_bundle_signature",
    "generate_sbom_from_manifest",
    "load_signature_sidecar",
    "sbom_enabled_from_env",
    "sbom_sha256",
    "sign_bundle",
    "sign_bundle_with_sbom",
    "signer_from_env",
    "verify_bundle_with_signature",
    "verify_sidecar_from_env",
    "verify_signature",
    "write_sbom",
]
