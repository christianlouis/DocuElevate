"""Evidence records after RFC 4998: one time stamp over a hash tree keeps many older time stamps valid (#2108).

Only the parts that DocuElevate needs: time-stamp renewal with SHA-256. Hash-tree renewal, the answer to SHA-256 itself
becoming weak, is not here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from asn1crypto import algos, cms, core, crl, x509


class PartialHashtree(core.SequenceOf):
    """Checksums under the same node of the tree."""

    _child_spec = core.OctetString


class ReducedHashtree(core.SequenceOf):
    """The way from one leaf to the root."""

    _child_spec = PartialHashtree


class ArchiveTimeStamp(core.Sequence):
    """A time stamp and the way from the covered data to the checksum in it."""

    _fields = [
        ("digest_algorithm", algos.DigestAlgorithm, {"implicit": 0, "optional": True}),
        ("attributes", cms.CMSAttributes, {"implicit": 1, "optional": True}),
        ("reduced_hashtree", ReducedHashtree, {"implicit": 2, "optional": True}),
        ("time_stamp", cms.ContentInfo),
    ]


class ArchiveTimeStampChain(core.SequenceOf):
    """Time stamps, each of which covers the one before."""

    _child_spec = ArchiveTimeStamp


class ArchiveTimeStampSequence(core.SequenceOf):
    """Chains. A new one begins when the checksum algorithm changes."""

    _child_spec = ArchiveTimeStampChain


class DigestAlgorithms(core.SequenceOf):
    """The checksum algorithms in use. Ordered here, unlike in a signature."""

    _child_spec = algos.DigestAlgorithm


class EvidenceRecord(core.Sequence):
    """The whole proof for one file. The optional part about encrypted data is left out: there is none here."""

    _fields = [
        ("version", core.Integer),
        ("digest_algorithms", DigestAlgorithms),
        ("crypto_infos", cms.CMSAttributes, {"implicit": 0, "optional": True}),
        ("archive_time_stamp_sequence", ArchiveTimeStampSequence),
    ]


# --- the hash tree --------------------------------------------------------------------------------------------------


def _join(values: Iterable[bytes]) -> bytes:
    return hashlib.sha256(b"".join(sorted(values))).digest()


def build_tree(leaves: list[bytes]) -> tuple[bytes, list[list[bytes]]]:
    """Return the root over *leaves*, and for every leaf its siblings from the bottom to the top.

    A node without a sibling moves up unchanged, so the ways can differ in length.
    """
    if not leaves:
        raise ValueError("a hash tree needs a leaf")
    ways: list[list[bytes]] = [[] for _ in leaves]
    level = [(value, [index]) for index, value in enumerate(leaves)]
    while len(level) > 1:
        above = []
        for at in range(0, len(level) - 1, 2):
            (left, under_left), (right, under_right) = level[at], level[at + 1]
            for index in under_left:
                ways[index].append(right)
            for index in under_right:
                ways[index].append(left)
            above.append((_join((left, right)), under_left + under_right))
        if len(level) % 2:
            above.append(level[-1])
        level = above
    return level[0][0], ways


def climb(leaf: bytes, way: list[bytes]) -> bytes:
    """Return the root that *leaf* and its siblings lead to."""
    for sibling in way:
        leaf = _join((leaf, sibling))
    return leaf


# --- what goes into the tree ----------------------------------------------------------------------------------------


def certificates_in(token: cms.ContentInfo) -> list[x509.Certificate]:
    """The certificates that came with a time stamp."""
    return [one.chosen for one in token["content"]["certificates"] or [] if one.name == "certificate"]


def expiry_of(token: cms.ContentInfo) -> datetime:
    """When the first certificate behind a time stamp runs out. From then on the stamp alone proves nothing."""
    return min(one["tbs_certificate"]["validity"]["not_after"].native for one in certificates_in(token))


def with_lists(token: bytes, lists: Iterable[bytes]) -> bytes:
    """Return the time stamp with the revocation lists that belong to its certificates (RFC 4998, 4.2).

    They stand outside the signed part, so the stamp stays valid. The same input always gives the same bytes: the new
    time stamp covers their checksum.
    """
    loaded = cms.ContentInfo.load(token)
    issuers = {one.issuer.dump() for one in certificates_in(loaded)}
    fitting = sorted({one for one in lists if crl.CertificateList.load(one).issuer.dump() in issuers})
    if not fitting:
        return token
    signed = loaded["content"]
    present = [one.dump() for one in signed["crls"] or []]
    signed["crls"] = [cms.RevocationInfoChoice.load(one) for one in sorted({*present, *fitting})]
    return bytes(loaded.dump())


def evidence_record(links: list[tuple[bytes, list[bytes]]], leaves: list[bytes]) -> bytes:
    """Encode the proof. *links* are the time stamps from the first to the latest, each with its way through the tree.

    *leaves* are the checksums the time stamps start from: of the file, then of each time stamp before.
    """
    chain = []
    for (token, way), leaf in zip(links, leaves, strict=True):
        link: dict[str, Any] = {"time_stamp": cms.ContentInfo.load(token)}
        if way:
            # The first list holds the leaf as well, the others only what it is joined with.
            link["reduced_hashtree"] = [sorted((leaf, way[0])), *([one] for one in way[1:])]
        chain.append(ArchiveTimeStamp(link))
    record = EvidenceRecord(
        {
            "version": 1,
            "digest_algorithms": [{"algorithm": "sha256"}],
            "archive_time_stamp_sequence": [chain],
        }
    )
    return bytes(record.dump())
