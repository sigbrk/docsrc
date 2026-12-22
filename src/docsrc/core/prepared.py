"""Shared exact-byte codec for private prepared acquisition results."""
from __future__ import annotations

from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path

from .commands import CoreError
from .filesystem import packet_limit, manual_media_limits, exceeds, checked_dir, verify
from .library import packet_fingerprint
from .models import AcquisitionRequest, Artifact, DocumentMetadata, DocumentPacket, Provenance, DocumentIdentity, sha256


def encode_packets(packets: tuple[DocumentPacket, ...]) -> tuple[list[dict], dict[str, bytes]]:
    if not 1 <= len(packets) <= 100 or len({p.identity for p in packets}) != len(packets):
        raise CoreError("invalid multi-document result count or duplicate identity")
    blobs: dict[str, bytes] = {}
    plan = []
    for packet in packets:
        packet_fingerprint(packet)
        def store(data: bytes) -> dict:
            digest = sha256(data)
            blobs.setdefault(digest, data)
            return {"sha256": digest, "size": len(data)}
        plan.append({
            "identity": asdict(packet.identity), "metadata": packet.metadata.record(),
            "coverage": packet.coverage, "markdown": store(packet.markdown),
            "provenance": {**asdict(packet.provenance), "observed_at": packet.provenance.observed_at.isoformat()},
            "assets": [{"role": a.role, "name": a.name, "media_type": a.media_type, **store(a.data)}
                       for a in packet.assets],
            "observation_assets": [{"role": a.role, "name": a.name, "media_type": a.media_type, **store(a.data)}
                                   for a in packet.observation_assets],
            **({"large_media_override": True} if packet.large_media_override else {}),
        })
    limit = manual_media_limits()[1] if len(packets)==1 and packets[0].large_media_override else packet_limit()
    if exceeds(sum(map(len, blobs.values())), limit):
        raise CoreError("multi-document result exceeds private byte budget")
    return plan, blobs


def decode_packet(work: Path, plan: dict) -> DocumentPacket:
    checked_dir(work)
    def read(entry: dict) -> bytes:
        return verify(work / entry["sha256"], entry["sha256"], entry["size"])
    p = plan["provenance"]
    metadata = plan["metadata"]
    return DocumentPacket(
        DocumentIdentity(**plan["identity"]),
        DocumentMetadata(**{**metadata, "authors": tuple(metadata["authors"]), "tags": tuple(metadata["tags"])}),
        read(plan["markdown"]),
        tuple(Artifact(a["role"], a["name"], a["media_type"], read(a)) for a in plan["assets"]),
        plan["coverage"], Provenance(p["producer"], datetime.fromisoformat(p["observed_at"]), p["detail"]),
        tuple(Artifact(a["role"], a["name"], a["media_type"], read(a)) for a in plan["observation_assets"]),
        large_media_override=plan.get("large_media_override",False),
    )


def encode_request(request: AcquisitionRequest) -> tuple[dict, dict[str, bytes]]:
    blobs: dict[str, bytes] = {}

    def artifact(a: Artifact) -> dict:
        digest = a.digest
        blobs.setdefault(digest, a.data)
        return {"role": a.role, "name": a.name, "media_type": a.media_type,
                "sha256": digest, "size": len(a.data)}

    plan = {field.name: getattr(request, field.name) for field in fields(request)
            if field.name not in {"file", "evidence", "observation_assets"}}
    # Preserve the prior serialized binding for ordinary caption-only requests.
    if not request.youtube_audio_fallback:
        plan.pop("youtube_audio_fallback")
    if not request.youtube_completed_only:
        plan.pop("youtube_completed_only")
    if request.tweet_caption_language is None:
        plan.pop("tweet_caption_language")
    if not request.automated_tags:
        plan.pop("automated_tags")
    if not request.large_media_override:
        plan.pop("large_media_override")
    plan["file"] = artifact(request.file) if request.file else None
    plan["evidence"] = [artifact(a) for a in request.evidence]
    plan["observation_assets"] = [artifact(a) for a in request.observation_assets]
    if exceeds(sum(map(len, blobs.values())), packet_limit()):
        raise CoreError("prepared request exceeds private byte budget")
    return plan, blobs


def decode_request(work: Path, plan: dict) -> AcquisitionRequest:
    checked_dir(work)

    return _decode_request(plan,lambda entry:verify(work / entry["sha256"], entry["sha256"], entry["size"]))


def decode_request_bytes(plan: dict, blobs: dict[str,bytes]) -> AcquisitionRequest:
    """Read a bounded private registry checkpoint using the same exact-byte codec."""
    def read(entry):
        data=blobs.get(entry["sha256"])
        if data is None or len(data)!=entry["size"] or sha256(data)!=entry["sha256"]:
            raise CoreError("prepared request checkpoint evidence changed")
        return data
    return _decode_request(plan,read)


def _decode_request(plan,read):
    def artifact(entry: dict) -> Artifact:
        return Artifact(entry["role"], entry["name"], entry["media_type"], read(entry))

    values = dict(plan)
    values["file"] = artifact(plan["file"]) if plan["file"] else None
    values["evidence"] = tuple(artifact(a) for a in plan["evidence"])
    values["observation_assets"] = tuple(artifact(a) for a in plan["observation_assets"])
    values["tags"] = tuple(plan["tags"])
    return AcquisitionRequest(**values)
