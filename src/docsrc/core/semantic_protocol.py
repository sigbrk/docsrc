"""Batch-local structured classifier protocol; no registry or provider I/O.

Only the wire representation changes. Stable version/topic identities remain
in the trusted local claim; the model receives numbered documents and the
complete compact semantic taxonomy. New definitions own their memberships.
"""
from __future__ import annotations

PROTOCOL = "indexed-v1"


def _object(properties: dict) -> dict:
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


def _array(items: dict, *, empty: bool = False) -> dict:
    return {"type": "array", "items": items, **({"maxItems": 0} if empty else {})}


def _references(count: int) -> dict:
    # Numeric range rather than an enum of thousands of topic names. A single
    # shared schema definition keeps the schema small even for large taxonomies.
    return _array({"type": "integer", "minimum": 1, "maximum": max(1, count)},
                  empty=count == 0)


def output_schema(topic_count: int, document_count: int, *, final: bool = False) -> dict:
    """All result slots are required properties, not an unconstrained array."""
    string = {"type": "string"}
    doc = _object({"existing_topics": _references(0 if final else topic_count),
                   "summary": string})
    new = _object({"path": string, "label": string, "description": string,
                   "aliases": _array(string), "documents": _references(document_count)})
    schema = _object({
        "documents": _object({str(i): {"$ref": "#/$defs/document"}
                              for i in range(1, document_count + 1)}),
        "new_topics": _array(new, empty=final or document_count == 0),
    })
    schema["$defs"] = {"document": doc}
    return schema


def _path(topic: str | dict) -> str:
    return topic if isinstance(topic, str) else topic["path"]


def model_request(payload: dict) -> tuple[dict, dict]:
    """Create the actual hosted input and its strict schema from a local claim."""
    topics = sorted(payload["topics"], key=_path)
    documents = payload["documents"]
    final = bool(documents) and "section_summaries" in documents[0]
    wire = {
        "topics": {str(i): value for i, value in enumerate(topics, 1)},
        "documents": {str(i): {k: v for k, v in value.items() if k != "version_id"}
                      for i, value in enumerate(documents, 1)},
    }
    return wire, output_schema(len(topics), len(documents), final=final)


def _refs(value: object, count: int, message: str) -> tuple[int, ...]:
    if (not isinstance(value, list) or
            any(type(ref) is not int or not 1 <= ref <= count for ref in value)):
        raise ValueError(message)
    return tuple(dict.fromkeys(value))


def decode_result(response: object, versions: tuple[str, ...],
                  topic_paths: tuple[str, ...], *, final: bool = False) -> dict:
    """Rebind numeric references to the exact fenced local taxonomy and claim.

    Independently verify the schema and reference ranges: some compatible
    gateways accept a schema without enforcing it. Never fabricate, infer or
    drop an invalid assignment or missing document.
    """
    if (not isinstance(response, dict) or set(response) != {"documents", "new_topics"}
            or not isinstance(response["documents"], dict)
            or not isinstance(response["new_topics"], list)):
        raise ValueError("invalid structured classifier response")
    slots = response["documents"]
    expected = {str(i) for i in range(1, len(versions) + 1)}
    if set(slots) != expected:
        raise ValueError("invalid structured document slots")
    documents = []
    for i, version in enumerate(versions, 1):
        item = slots[str(i)]
        if (not isinstance(item, dict) or set(item) != {"existing_topics", "summary"}
                or not isinstance(item["summary"], str)):
            raise ValueError("invalid structured document result")
        refs = _refs(item["existing_topics"], 0 if final else len(topic_paths),
                     "invalid existing topic number")
        documents.append({"version_id": version, "topics": [topic_paths[r - 1] for r in refs],
                          "summary": item["summary"]})
    additions = []
    if final and response["new_topics"]:
        raise ValueError("section synthesis must not change topic membership")
    for item in response["new_topics"]:
        if (not isinstance(item, dict) or
                set(item) != {"path", "label", "description", "aliases", "documents"}
                or not isinstance(item["path"], str)
                or not isinstance(item["label"], str)
                or not isinstance(item["description"], str)
                or not isinstance(item["aliases"], list)
                or any(not isinstance(alias, str) for alias in item["aliases"])):
            raise ValueError("invalid structured new topic")
        refs = _refs(item["documents"], len(versions), "invalid new topic document number")
        additions.append({key: item[key] for key in ("path", "label", "description", "aliases")})
        for ref in refs:
            documents[ref - 1]["topics"].append(item["path"])
    return {"new_topics": additions, "documents": documents}
