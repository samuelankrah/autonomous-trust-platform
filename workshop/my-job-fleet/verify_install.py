#!/usr/bin/env python3
"""Standalone install verifier for My Job Fleet.

Built 2026-12-28 for the streamlined release, under the My Job Fleet
Operating System section 10A (Procedure A, gate G1). This verifier is
NOT part of the package it verifies: it is published beside the maker's
record, and it is the only verification path a new install uses. It
replaces the retired combined fetch-install command, which fetched,
verified, and installed in one step; verification and installation are
now two separate steps, and this tool performs only the first one,
plus the pre-unpack recheck that begins the second.

VERIFY mode (step one):
    verify_install.py verify --record <agent_install.json URL or path>
                             --package <zip URL or path>
                             --keep <folder>
Fetches the record (agent_install.json, plus product.json, the signed
release manifest, the anchor bundle, and the release status statement
published beside it) and the package, then reports each check in plain
words as PASSED, FAILED, or NOT CHECKED:

  1. record read          the record documents arrived and parse.
  2. package fingerprint  the package's SHA-256 equals the fingerprint
                          the record states (fingerprint.value).
  3. signature chain      the release manifest's ML-DSA signature
                          verifies through the release key's
                          certificate to the maker's offline root key,
                          the anchor's root hashes to the maker's
                          pinned root fingerprint below (and to the
                          fingerprint the record itself publishes),
                          and the maker's signature over the package
                          bytes verifies.
  4. release current      the manifest's sequence is the current
                          sequence the record publishes, and the
                          manifest is unexpired (all times UTC; no
                          clock-skew allowance is applied to expiry,
                          mirroring the fleet's shipped verifier).
  5. revocation status    the record's release status statement is
                          present, unexpired, and does not revoke this
                          release's sequence or signing key. A missing
                          statement is NOT CHECKED and stops the
                          install (OS 10A A7: a missing or stale status
                          statement stops new installs). The statement's
                          own signature is not verified by this tool:
                          the record does not yet publish a status key,
                          so presence, freshness, and content are what
                          can be checked today; that limit is stated in
                          the report rather than hidden.

FAILED blocks. NOT CHECKED blocks. There is no downgrade path and no
partial proceed. On full success the verifier keeps ONE local copy of
the exact bytes it checked in the --keep folder, with a
verify-receipt.json naming the fingerprint, the sequence, and the root
fingerprint, and exits 0. It never unpacks or installs anything.

RECHECK mode (the start of step two, run immediately before
unpacking):
    verify_install.py recheck --record <...> --keep <folder>
Re-reads the record fresh and confirms the kept copy is still the
verified copy: its hash still equals the verify receipt and the
record's fingerprint, the manifest sequence is still the record's
current sequence and unexpired, and the revocation status is still
present, fresh, and not revoking. Any change is a named refusal. A
missing receipt is refused as NOT_VERIFIED: installation never
proceeds on a skipped verification.

Refusals are named: FETCH_BLOCKED, FINGERPRINT_MISMATCH,
SIGNATURE_INVALID, ROOT_NOT_THE_MAKERS, RELEASE_NOT_CURRENT,
RELEASE_REVOKED, REVOCATION_NOT_CHECKED, PACKAGE_CHANGED,
NOT_VERIFIED, VERIFY_INCOMPLETE (any check NOT CHECKED).

The root pin: PINNED_ROOT_SHA256 below is the maker's offline root
public key fingerprint, the same value the public record publishes
(product.json, signing.root.public_key_sha256). A record or anchor
naming any other root is refused, however self-consistent its chain.
Test hooks: MJF_VERIFIER_TEST_HOOKS=1 together with
MJF_VERIFIER_TEST_ROOT_SHA256 lets the maker's own attack-test
fixtures substitute a throwaway root; without both variables the pin
is always the maker's. This mirrors the fleet package's own test-hook
isolation pattern.

Transport: https URLs and local paths only (http is accepted for
localhost only, for local fixture work). Standard library only, plus
the optional `cryptography` library (>= 47) for ML-DSA, loaded by
name at verification time; if it is unavailable the signature check
reports NOT CHECKED and the install stops, per A1.
"""
import argparse
import base64
import hashlib
import hmac
import importlib
import json
import os
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlparse

PINNED_ROOT_SHA256 = ("e111750275a39432b146733b396a80429a5a37"
                      "bd6e7920dc6cccb08bd5b7ccea")
MAX_PACKAGE_BYTES = 64 * 1024 * 1024
MAX_DOC_BYTES = 16 * 1024 * 1024
UA = "my-job-fleet-verify-install/1.0"

PASSED = "PASSED"
FAILED = "FAILED"
NOT_CHECKED = "NOT CHECKED"


# ----------------------------------------------------------------------
# Sources: a record or package reference is a local path or an https URL.

def _is_url(ref):
    return ref.startswith("https://") or ref.startswith("http://")


def _check_ref(ref, what):
    if _is_url(ref):
        u = urlparse(ref)
        if u.scheme == "https":
            return
        if u.hostname in ("127.0.0.1", "localhost", "::1"):
            return
        raise Refusal("FETCH_BLOCKED",
                      "the %s address is not one this verifier will fetch "
                      "(web addresses must be https). Nothing was verified "
                      "and nothing was installed." % what)
    if not os.path.isfile(ref):
        raise Refusal("FETCH_BLOCKED",
                      "the %s could not be found at %s. Nothing was "
                      "verified and nothing was installed." % (what, ref))


def _read_bytes(ref, what, limit):
    _check_ref(ref, what)
    if _is_url(ref):
        req = urllib.request.Request(ref, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = resp.read(limit + 1)
        except (urllib.error.URLError, OSError) as e:
            raise Refusal("FETCH_BLOCKED",
                          "the %s could not be fetched (%s). Nothing was "
                          "verified and nothing was installed."
                          % (what, e))
    else:
        try:
            with open(ref, "rb") as f:
                data = f.read(limit + 1)
        except OSError as e:
            raise Refusal("FETCH_BLOCKED",
                          "the %s could not be read (%s). Nothing was "
                          "verified and nothing was installed." % (what, e))
    if len(data) > limit:
        raise Refusal("FETCH_BLOCKED",
                      "the %s is larger than this verifier accepts. "
                      "Nothing was verified and nothing was installed."
                      % what)
    return data


def _read_json(ref, what):
    raw = _read_bytes(ref, what, MAX_DOC_BYTES)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Refusal("FETCH_BLOCKED",
                      "the %s did not arrive as the expected document. "
                      "Nothing was verified and nothing was installed."
                      % what)
    if not isinstance(obj, dict):
        raise Refusal("FETCH_BLOCKED",
                      "the %s is not the expected document. Nothing was "
                      "verified and nothing was installed." % what)
    return obj


def _sibling(ref, name):
    if _is_url(ref):
        return ref.rsplit("/", 1)[0] + "/" + name
    return os.path.join(os.path.dirname(os.path.abspath(ref)), name)


class Refusal(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__("%s: %s" % (code, message))


# ----------------------------------------------------------------------
# Small helpers, mirroring the maker's canonical signing form.

def _canonical(obj):
    return json.dumps(obj, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _parse_ts(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc)


def _now():
    return datetime.now(timezone.utc)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _root_fingerprint(root_b64):
    try:
        return hashlib.sha256(
            base64.b64decode(root_b64, validate=True)).hexdigest()
    except Exception:
        return None


def _expected_root():
    if os.environ.get("MJF_VERIFIER_TEST_HOOKS") == "1":
        pin = os.environ.get("MJF_VERIFIER_TEST_ROOT_SHA256")
        if pin:
            return pin.strip().lower()
    return PINNED_ROOT_SHA256


def _is_hex64(value):
    return isinstance(value, str) and len(value.strip()) == 64 and \
        all(c in "0123456789abcdefABCDEF" for c in value.strip())


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


# ----------------------------------------------------------------------
# The record: agent_install.json plus the documents published beside it.

class Record:
    def __init__(self, ref):
        self.ref = ref
        self.install = _read_json(ref, "maker's record")
        self.product = _read_json(_sibling(ref, "product.json"),
                                  "product record")
        self.manifest = None
        self.anchor = None
        self.status = None
        self.status_state = "absent"
        try:
            self.manifest = _read_json(
                _sibling(ref, "release-manifest.json"),
                "signed release manifest")
        except Refusal:
            self.manifest = None
        try:
            self.anchor = _read_json(_sibling(ref, "anchor-bundle.json"),
                                     "anchor bundle")
        except Refusal:
            self.anchor = None
        try:
            self.status = _read_json(
                _sibling(ref, "release-status.json"),
                "release status statement")
            self.status_state = "present"
        except Refusal:
            self.status = None
            self.status_state = "absent"

    def fingerprint(self):
        """The fingerprint the record states for the current package:
        agent_install.json's fingerprint.value when it carries a real
        value, else product.json's artifact.sha256 (the record states
        the value in at least one of its documents; a placeholder in
        one does not hide a real value in the other)."""
        value = (self.install.get("fingerprint") or {}).get("value")
        if _is_hex64(value):
            return value
        artifact = self.product.get("artifact") or {}
        sha = artifact.get("sha256")
        if _is_hex64(sha):
            return sha
        return value

    def current_sequence(self):
        signing = self.product.get("signing") or {}
        rel = signing.get("release_manifest") or {}
        return _as_int(rel.get("sequence"))

    def published_root_fingerprint(self):
        signing = self.product.get("signing") or {}
        root = signing.get("root") or {}
        return root.get("public_key_sha256")

    def published_root_key(self):
        signing = self.product.get("signing") or {}
        root = signing.get("root") or {}
        return root.get("public_key_base64")


# ----------------------------------------------------------------------
# Check 3: the signature chain, standalone (no package code is imported).

def check_signature_chain(record, package_path):
    """Returns (status, detail). Verifies, in order: the anchor's root
    is the maker's pinned root and agrees with the root the record
    publishes; the release key's certificate verifies against that
    root; the manifest's signature verifies under the release key; the
    maker's signature over the package bytes verifies."""
    manifest, anchor = record.manifest, record.anchor
    if manifest is None or anchor is None:
        return NOT_CHECKED, ("the signed release manifest or the anchor "
                             "bundle could not be read from the record, "
                             "so the signature chain cannot be checked.")
    for key in ("release_version", "sha256", "size_bytes", "signer_serial",
                "release_public_key", "package_signature",
                "manifest_signature", "expires", "sequence"):
        if key not in manifest:
            return FAILED, ("the signed release manifest is missing its "
                            "%s, so the package cannot be verified."
                            % key)
    if _as_int(manifest.get("sequence")) is None:
        return FAILED, ("the signed release manifest's sequence is not a "
                        "non-negative integer, so the release cannot be "
                        "placed in the maker's ordering.")
    root_b64 = anchor.get("root_public_key")
    certs = anchor.get("certificates")
    if not root_b64 or not isinstance(certs, list):
        return FAILED, ("the maker's anchor bundle is incomplete, so the "
                        "signature chain cannot be checked.")
    anchor_fp = _root_fingerprint(root_b64)
    if anchor_fp is None:
        return FAILED, ("the anchor bundle's root key is not readable, "
                        "so the signature chain cannot be checked.")
    published_fp = record.published_root_fingerprint()
    if published_fp and not hmac.compare_digest(
            anchor_fp, str(published_fp).strip().lower()):
        return FAILED, ("the anchor bundle's root does not match the "
                        "root fingerprint this record publishes (%s... "
                        "vs %s...), so the chain cannot be trusted."
                        % (anchor_fp[:12], str(published_fp)[:12]))
    pub_key = record.published_root_key()
    if pub_key and _root_fingerprint(pub_key) != anchor_fp:
        return FAILED, ("the root public key this record publishes does "
                        "not hash to the anchor bundle's root, so the "
                        "chain cannot be trusted.")
    if not hmac.compare_digest(anchor_fp, _expected_root()):
        raise Refusal(
            "ROOT_NOT_THE_MAKERS",
            "the root key behind this record is not the maker's root: "
            "its fingerprint is %s..., and this verifier trusts only the "
            "maker's pinned root (%s...). A signature chain is only "
            "worth what its root is worth, so nothing was installed. "
            "Check that the record address came from a surface you chose "
            "yourself: the maker's site, or the register you paid at."
            % (anchor_fp[:12], _expected_root()[:12]))
    try:
        _mldsa = importlib.import_module(
            "cryptography.hazmat.primitives.asymmetric.mldsa")
        MLDSA65PublicKey = _mldsa.MLDSA65PublicKey
        MLDSA87PublicKey = _mldsa.MLDSA87PublicKey
    except ImportError:
        return NOT_CHECKED, ("this environment does not have the "
                             "post-quantum verifier library (cryptography "
                             "47 or newer), so the maker's signature "
                             "cannot be checked. An unverifiable package "
                             "is never installed.")
    cert = None
    for c in certs:
        if isinstance(c, dict) and \
                str(c.get("serial")) == str(manifest["signer_serial"]):
            cert = c
            break
    if cert is None:
        return FAILED, ("the anchor bundle holds no certificate for the "
                        "key that signed this release (serial %s)."
                        % manifest["signer_serial"])
    if cert.get("root_public_key") != root_b64:
        return FAILED, ("the release key's certificate names a different "
                        "root than the anchor bundle.")
    if cert.get("release_public_key") != manifest["release_public_key"]:
        return FAILED, ("the signed manifest's release key is not the "
                        "key its certificate vouches for.")
    try:
        if _parse_ts(cert["expires"]) <= _now():
            return FAILED, ("the release key's certificate expired on %s."
                            % cert["expires"])
    except (ValueError, TypeError, KeyError):
        return FAILED, ("the release key's certificate carries an "
                        "unreadable expiry.")
    try:
        root_pub = MLDSA87PublicKey.from_public_bytes(
            base64.b64decode(root_b64))
        rel_pub = MLDSA65PublicKey.from_public_bytes(
            base64.b64decode(manifest["release_public_key"]))
    except Exception:
        return FAILED, ("the signature keys in the manifest or the "
                        "anchor bundle are not readable post-quantum "
                        "keys.")
    cert_body = {k: v for k, v in cert.items() if k != "root_signature"}
    try:
        root_pub.verify(base64.b64decode(cert.get("root_signature", "")),
                        _canonical(cert_body))
    except Exception:
        return FAILED, ("the release key's certificate does not verify "
                        "against the maker's offline root key.")
    manifest_body = {k: v for k, v in manifest.items()
                     if k != "manifest_signature"}
    try:
        rel_pub.verify(base64.b64decode(manifest["manifest_signature"]),
                       _canonical(manifest_body))
    except Exception:
        return FAILED, ("the release manifest's own signature does not "
                        "verify. The manifest may have been altered "
                        "after signing.")
    digest = _sha256_file(package_path)
    size = os.path.getsize(package_path)
    if _as_int(manifest["size_bytes"]) != size or \
            str(manifest["sha256"]).lower() != digest.lower():
        return FAILED, ("the package is not the package the signed "
                        "manifest describes: the manifest expects %s "
                        "bytes with fingerprint %s..., and the package "
                        "is %d bytes with fingerprint %s...."
                        % (manifest["size_bytes"],
                           str(manifest["sha256"])[:12], size,
                           digest[:12]))
    try:
        with open(package_path, "rb") as f:
            data = f.read()
        rel_pub.verify(base64.b64decode(manifest["package_signature"]),
                       data)
    except Exception:
        return FAILED, ("the maker's signature over the package itself "
                        "does not verify.")
    return PASSED, ("the release key's certificate verifies against the "
                    "maker's offline root (fingerprint %s...), the "
                    "manifest signature verifies, and the maker's "
                    "signature over the package bytes verifies."
                    % anchor_fp[:12])


def check_release_current(record):
    manifest = record.manifest
    if manifest is None:
        return NOT_CHECKED, ("the signed release manifest could not be "
                             "read, so the release's currency cannot be "
                             "checked."), None
    seq = _as_int(manifest.get("sequence"))
    current = record.current_sequence()
    if current is None:
        return NOT_CHECKED, ("this record does not publish a current "
                             "sequence, so the release cannot be placed "
                             "in the maker's ordering."), seq
    if seq != current:
        return FAILED, ("the package belongs to release sequence %s, "
                        "but the maker's record names sequence %s as "
                        "current. An old release, even a genuinely "
                        "signed one, is not installed."
                        % (seq, current)), seq
    try:
        if _parse_ts(manifest["expires"]) <= _now():
            return FAILED, ("the signed release manifest expired on %s, "
                            "so it can no longer vouch for a package."
                            % manifest["expires"]), seq
    except (ValueError, TypeError, KeyError):
        return FAILED, ("the signed release manifest carries an "
                        "unreadable expiry."), seq
    return PASSED, ("sequence %d is the record's current sequence, and "
                    "the manifest is unexpired (expires %s)."
                    % (seq, manifest["expires"])), seq


def check_revocation(record):
    """Returns (status, detail). The status statement's own signature
    is not verified (the record publishes no status key yet); presence,
    freshness, and content are checked, and the limit is reported."""
    manifest = record.manifest
    if record.status_state == "absent" or record.status is None:
        return NOT_CHECKED, ("the record publishes no release status "
                             "statement, so this release cannot be "
                             "confirmed as unrevoked. Under the maker's "
                             "procedure a missing status statement stops "
                             "new installs.")
    status = record.status
    expires = status.get("expires")
    if expires:
        try:
            if _parse_ts(expires) <= _now():
                return FAILED, ("the release status statement is stale "
                                "(it expired on %s). A stale statement "
                                "stops new installs." % expires)
        except (ValueError, TypeError):
            return FAILED, ("the release status statement carries an "
                            "unreadable expiry.")
    if manifest is not None:
        seq = _as_int(manifest.get("sequence"))
        revoked_seqs = [_as_int(x) for x in
                        status.get("revoked_sequences") or []]
        if seq is not None and seq in revoked_seqs:
            raise Refusal(
                "RELEASE_REVOKED",
                "the maker's release status statement revokes release "
                "sequence %s. A revoked release is never installed. Get "
                "the current release from the maker's record."
                % seq)
        serial = str(manifest.get("signer_serial"))
        revoked_serials = [str(x) for x in
                           status.get("revoked_serials") or []]
        if serial in revoked_serials:
            raise Refusal(
                "RELEASE_REVOKED",
                "the maker's release status statement revokes the "
                "signing key (serial %s) behind this release. A revoked "
                "release is never installed. Get the current release "
                "from the maker's record." % serial)
    return PASSED, ("the release status statement is present and "
                    "current, and it does not revoke this release. "
                    "(Checked for presence, freshness, and content; the "
                    "statement's own signature is not verified, because "
                    "the record does not yet publish a status key.)")


# ----------------------------------------------------------------------
# Report assembly.

class Report:
    def __init__(self):
        self.checks = []
        self.refusal = None

    def add(self, name, status, detail):
        self.checks.append({"check": name, "status": status,
                            "detail": detail})

    def verdict_ok(self):
        return self.refusal is None and all(
            c["status"] == PASSED for c in self.checks)

    def render(self, title, record_ref):
        lines = [title, "Record: %s" % record_ref, ""]
        for i, c in enumerate(self.checks, 1):
            lines.append("%d. %s: %s" % (i, c["check"], c["status"]))
            lines.append("   %s" % c["detail"])
        lines.append("")
        if self.refusal is not None:
            lines.append("REFUSAL: %s" % self.refusal)
            lines.append("Nothing was installed.")
        elif self.verdict_ok():
            lines.append("All checks PASSED.")
        else:
            bad = [c for c in self.checks if c["status"] != PASSED]
            names = ", ".join("%s (%s)" % (c["check"], c["status"])
                              for c in bad)
            lines.append("REFUSAL: VERIFY_INCOMPLETE: these checks did "
                         "not pass: %s. A check that fails or cannot be "
                         "run stops the install; there is no partial "
                         "proceed." % names)
            lines.append("Nothing was installed.")
        return "\n".join(lines)


# ----------------------------------------------------------------------
# Modes.

def _fetch_package(ref, keep_dir):
    _check_ref(ref, "package")
    part = os.path.join(keep_dir, "job-fleet.zip.part")
    dest = os.path.join(keep_dir, "job-fleet.zip")
    if _is_url(ref):
        req = urllib.request.Request(ref, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp, \
                    open(part, "wb") as f:
                n = 0
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    n += len(chunk)
                    if n > MAX_PACKAGE_BYTES:
                        raise Refusal(
                            "FETCH_BLOCKED",
                            "the download grew past the size limit for "
                            "one package. The partial download was "
                            "deleted; nothing was installed.")
                    f.write(chunk)
        except Refusal:
            _silent_remove(part)
            raise
        except (urllib.error.URLError, OSError) as e:
            _silent_remove(part)
            raise Refusal("FETCH_BLOCKED",
                          "the package could not be fetched (%s). "
                          "Nothing was installed." % e)
    else:
        shutil.copyfile(ref, part)
    os.replace(part, dest)
    return dest


def _silent_remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def do_verify(args):
    report = Report()
    record = Record(args.record)
    report.add("Record read", PASSED,
               "the record and its product record were read from %s."
               % args.record)
    os.makedirs(args.keep, exist_ok=True)
    package_path = _fetch_package(args.package, args.keep)
    try:
        return _verify_checks(args, report, record, package_path)
    except Refusal:
        # A refusal raised mid-check (the root pin) must not leave the
        # unverified bytes sitting in the keep folder, where they could
        # be mistaken for the verified copy.
        _silent_remove(package_path)
        _silent_remove(os.path.join(args.keep, "verify-receipt.json"))
        raise


def _verify_checks(args, report, record, package_path):
    digest = _sha256_file(package_path)
    stated = record.fingerprint()
    if not stated or len(str(stated).strip()) != 64 or \
            any(c not in "0123456789abcdefABCDEF"
                for c in str(stated).strip()):
        report.add("Package fingerprint", NOT_CHECKED,
                   "this record does not state a package fingerprint "
                   "value (it reads %r), so the fingerprint check cannot "
                   "be run. A record that cannot name its package's "
                   "fingerprint cannot vouch for a package."
                   % (stated,))
    elif hmac.compare_digest(digest, str(stated).strip().lower()):
        report.add("Package fingerprint", PASSED,
                   "the package's SHA-256 is %s, exactly the fingerprint "
                   "this record states." % digest)
    else:
        report.add("Package fingerprint", FAILED,
                   "the package's SHA-256 is %s..., but this record "
                   "states %s.... The package is not the package the "
                   "maker published." % (digest[:12],
                                          str(stated)[:12]))
        report.refusal = (
            "FINGERPRINT_MISMATCH: the package did not match the maker's "
            "published fingerprint, so nothing was installed. Next step: "
            "use the download in your purchase receipt, or write to "
            "support@myjobfleet.com.")
    status, detail = check_signature_chain(record, package_path)
    report.add("Maker's signature chain", status, detail)
    if status == FAILED and report.refusal is None:
        report.refusal = (
            "SIGNATURE_INVALID: the maker's signature did not check "
            "out, so nothing was installed. Next step: use the download "
            "in your purchase receipt, or write to "
            "support@myjobfleet.com.")
    status, detail, seq = check_release_current(record)
    report.add("Release current", status, detail)
    if status == FAILED and report.refusal is None:
        report.refusal = (
            "RELEASE_NOT_CURRENT: the release the package belongs to "
            "is not the current signed release in the maker's record, "
            "or its manifest has expired, so nothing was installed. "
            "Next step: read the current record and verify the current "
            "release, or write to support@myjobfleet.com.")
    try:
        status, detail = check_revocation(record)
    except Refusal as e:
        status, detail = FAILED, str(e)
        report.refusal = str(e)
    report.add("Revocation status", status, detail)
    if status == NOT_CHECKED and report.refusal is None:
        report.refusal = (
            "REVOCATION_NOT_CHECKED: the maker's release status could "
            "not be checked, so this release cannot be confirmed as "
            "current and unrevoked, and nothing was installed. Next "
            "step: try again in a little while, or write to "
            "support@myjobfleet.com.")
    if report.verdict_ok():
        receipt = {
            "record": args.record,
            "package_file": "job-fleet.zip",
            "fingerprint": digest,
            "size_bytes": os.path.getsize(package_path),
            "sequence": seq,
            "root_fingerprint": _expected_root(),
            "verified_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "checks": report.checks,
        }
        with open(os.path.join(args.keep, "verify-receipt.json"),
                  "w", encoding="utf-8") as f:
            json.dump(receipt, f, indent=1, sort_keys=True)
        text = report.render("My Job Fleet install verification",
                             args.record)
        text += ("\nThe verified copy is kept at %s. Installing is a "
                 "separate step, taken by the owner with these results "
                 "in front of them; immediately before unpacking, run "
                 "this verifier's recheck against the kept copy."
                 % package_path)
    else:
        _silent_remove(package_path)
        _silent_remove(os.path.join(args.keep, "verify-receipt.json"))
        text = report.render("My Job Fleet install verification",
                             args.record)
    return report, text


def do_recheck(args):
    report = Report()
    receipt_path = os.path.join(args.keep, "verify-receipt.json")
    package_path = os.path.join(args.keep, "job-fleet.zip")
    if not os.path.isfile(receipt_path) or \
            not os.path.isfile(package_path):
        report.refusal = (
            "NOT_VERIFIED: no verify receipt or no verified copy is "
            "present in %s, so there is nothing this recheck can clear "
            "for unpacking. Verification is never skipped: run the "
            "verifier's verify step first." % args.keep)
        return report, report.render("My Job Fleet pre-install recheck",
                                     args.record)
    with open(receipt_path, encoding="utf-8") as f:
        receipt = json.load(f)
    report.add("Verify receipt", PASSED,
               "a verify receipt is present (verified %s, sequence %s)."
               % (receipt.get("verified_at"), receipt.get("sequence")))
    digest = _sha256_file(package_path)
    if hmac.compare_digest(digest, str(receipt.get("fingerprint", ""))):
        report.add("Kept copy unchanged", PASSED,
                   "the kept copy's SHA-256 still equals the verified "
                   "fingerprint %s." % digest)
    else:
        report.add("Kept copy unchanged", FAILED,
                   "the kept copy's SHA-256 is %s..., but the verify "
                   "receipt names %s.... The bytes changed after "
                   "verification, so they are not the verified bytes."
                   % (digest[:12],
                      str(receipt.get("fingerprint"))[:12]))
        report.refusal = (
            "PACKAGE_CHANGED: the package changed after it was "
            "verified, so nothing was installed. Next step: run the "
            "verify step again on a fresh copy from the maker's record.")
    record = Record(args.record)
    stated = record.fingerprint()
    if stated and hmac.compare_digest(
            digest, str(stated).strip().lower()):
        report.add("Record fingerprint", PASSED,
                   "the record still states this copy's fingerprint.")
    else:
        report.add("Record fingerprint", FAILED,
                   "the record no longer states this copy's "
                   "fingerprint, so the copy is no longer the package "
                   "the record vouches for.")
        if report.refusal is None:
            report.refusal = (
                "FINGERPRINT_MISMATCH: the package did not match the "
                "maker's published fingerprint, so nothing was "
                "installed.")
    status, detail, seq = check_release_current(record)
    if status == PASSED and seq != receipt.get("sequence"):
        status = FAILED
        detail = ("the record's current sequence is now %s, but the "
                  "verified copy belongs to sequence %s. The release "
                  "moved after verification."
                  % (seq, receipt.get("sequence")))
    report.add("Release current", status, detail)
    if status == FAILED and report.refusal is None:
        report.refusal = (
            "RELEASE_NOT_CURRENT: the release the package belongs to "
            "is not the current signed release in the maker's record, "
            "or its manifest has expired, so nothing was installed.")
    try:
        status, detail = check_revocation(record)
    except Refusal as e:
        status, detail = FAILED, str(e)
        report.refusal = str(e)
    report.add("Revocation status", status, detail)
    if status == NOT_CHECKED and report.refusal is None:
        report.refusal = (
            "REVOCATION_NOT_CHECKED: the maker's release status could "
            "not be checked, so this release cannot be confirmed as "
            "current and unrevoked, and nothing was installed.")
    text = report.render("My Job Fleet pre-install recheck", args.record)
    if report.verdict_ok():
        text += ("\nThe kept copy at %s is cleared for the owner's "
                 "install decision: the bytes are the verified bytes, "
                 "and the release is still current and unrevoked."
                 % package_path)
    return report, text


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Standalone install verifier for My Job Fleet "
                    "(verify and install are separate steps; this tool "
                    "performs only verification and the pre-unpack "
                    "recheck).")
    sub = ap.add_subparsers(dest="mode", required=True)
    v = sub.add_parser("verify", help="step one: verify a package "
                                      "against the maker's record")
    v.add_argument("--record", required=True,
                   help="the maker's record (agent_install.json URL or "
                        "local path)")
    v.add_argument("--package", required=True,
                   help="the package zip (URL or local path)")
    v.add_argument("--keep", required=True,
                   help="folder where the one verified copy and its "
                        "receipt are kept")
    v.add_argument("--json", action="store_true",
                   help="print the report as JSON")
    r = sub.add_parser("recheck", help="step two opener: re-check the "
                                       "kept copy immediately before "
                                       "unpacking")
    r.add_argument("--record", required=True)
    r.add_argument("--keep", required=True)
    r.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.mode == "verify":
            report, text = do_verify(args)
        else:
            report, text = do_recheck(args)
    except Refusal as e:
        if getattr(args, "json", False):
            print(json.dumps({"refusal": str(e), "code": e.code},
                             indent=1))
        else:
            print("REFUSAL: %s" % e)
            print("Nothing was installed.")
        return 2
    if args.json:
        print(json.dumps({"checks": report.checks,
                          "refusal": report.refusal,
                          "ok": report.verdict_ok()}, indent=1))
    else:
        print(text)
    return 0 if report.verdict_ok() else 2


if __name__ == "__main__":
    sys.exit(main())
