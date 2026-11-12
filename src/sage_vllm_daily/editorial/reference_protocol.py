"""Model selects immutable source spans; Python owns quotes and context IDs."""

import copy
import hashlib
import json


class ReferenceProtocolError(ValueError):
    pass


UNIT_ARRAYS = ("qualitative_findings", "comparisons", "numeric_measurements", "mechanisms")


def scoped_schema(schema, *, relations=False):
    result = copy.deepcopy(schema)
    result["properties"].pop("contexts", None)
    result["required"] = [key for key in result.get("required", []) if key != "contexts"]
    for name in (
        "StatementUnit",
        "ComparisonUnit",
        "ObservationUnit",
        "MechanismUnit",
        "AtomicBehavior",
    ):
        definition = result.get("$defs", {}).get(name)
        if definition is None:
            continue
        definition["properties"].pop("context_id", None)
        definition["required"] = [
            key for key in definition.get("required", []) if key != "context_id"
        ]
        definition["properties"]["version_boundary"] = {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "description": "仅属于此对象及此结果的版本边界；未说明则null。",
        }
    # Unused definition can confuse small models into recreating global contexts.
    result.get("$defs", {}).pop("WritingContext", None)
    if relations and "MechanismUnit" in result.get("$defs", {}):
        definition = result["$defs"]["MechanismUnit"]
        role = definition["properties"]["behavior_role"]
        role.pop("default", None)
        role["enum"] = [v for v in role["enum"] if v != "legacy_change"]
        definition["required"].append("behavior_role")
    return result


def restore_scopes(response, *, relations=False):
    result = copy.deepcopy(response)
    if "contexts" in result:
        raise ReferenceProtocolError("global_context_forbidden")
    contexts = []
    for array in UNIT_ARRAYS:
        for unit in result.get(array, []):
            if (
                relations
                and array == "mechanisms"
                and unit.get("behavior_role", "legacy_change") == "legacy_change"
            ):
                raise ReferenceProtocolError("behavior_role_required")
            if "context_id" in unit:
                raise ReferenceProtocolError("global_context_forbidden")
            key = unit.get("unit_id")
            if not isinstance(key, str) or not key.strip():
                raise ReferenceProtocolError("missing_unit_identity")
            unit["context_id"] = "unit:" + key
            contexts.append(
                {
                    "context_id": unit["context_id"],
                    "conditions": [],
                    "version_boundary": unit.pop("version_boundary", None),
                }
            )
    result["contexts"] = contexts
    return result


def validate_object_scopes(packet):
    expected = {"unit:" + unit.unit_id for unit in packet.units}
    if (
        len(expected) != len(packet.contexts)
        or {c.context_id for c in packet.contexts} != expected
        or any(c.conditions for c in packet.contexts)
        or any(u.context_id != "unit:" + u.unit_id for u in packet.units)
    ):
        raise ReferenceProtocolError("object_scope_mismatch")


class ReferenceProtocol:
    def __init__(self, sources, material, *, short_ids=False):
        self.sources = sources
        self.spans = {}
        self.short_ids = short_ids
        self.wire_to_span = {}
        self.span_to_wire = {}
        self.material = copy.deepcopy(material)
        for row in self.material["prose"]:
            row["span_id"] = self.add(row["source_id"], row["text"])
        self.material["tables"] = self._table_refs(self.material["tables"])
        if len(self.spans) > 1024:
            raise ReferenceProtocolError("span_catalog_budget")

    def add(self, source_id, quote):
        if source_id not in self.sources or quote not in self.sources[source_id] or not quote:
            raise ReferenceProtocolError("catalog_source_binding")
        identity = source_id + "\0" + self.sources[source_id] + "\0" + quote
        key = "p" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        ref = {"source_id": source_id, "quote": quote}
        if key in self.spans and self.spans[key] != ref:
            raise ReferenceProtocolError("span_collision")
        self.spans[key] = ref
        if key not in self.span_to_wire:
            wire = f"p{len(self.wire_to_span) + 1}" if self.short_ids else key
            self.wire_to_span[wire] = key
            self.span_to_wire[key] = wire
        return self.span_to_wire[key]

    def _table_refs(self, value):
        if isinstance(value, list):
            return [self._table_refs(v) for v in value]
        if isinstance(value, dict):
            if set(value) == {"source_id", "quote"}:
                return {"span_id": self.add(value["source_id"], value["quote"])}
            return {key: self._table_refs(v) for key, v in value.items()}
        return value

    def schema(self, schema):
        result = copy.deepcopy(schema)
        if "SourceRef" in result.get("$defs", {}):
            span = {
                "type": "string",
                "description": "复制材料中准确的span_id，不抄写quote或source_id。",
            }
            if len(self.spans) <= 64:
                span["enum"] = list(self.wire_to_span)
            result["$defs"]["SourceRef"] = {
                "type": "object",
                "additionalProperties": False,
                "properties": {"span_id": span},
                "required": ["span_id"],
            }
        return result

    def resolve(self, value, *, visible_spans=None):
        if isinstance(value, list):
            return [self.resolve(v, visible_spans=visible_spans) for v in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, v in value.items():
            if key != "source_refs":
                result[key] = self.resolve(v, visible_spans=visible_spans)
                continue
            if not isinstance(v, list):
                raise ReferenceProtocolError("span_only_reference_required")
            refs = []
            for ref in v:
                if isinstance(ref, str):
                    span_id = ref
                elif isinstance(ref, dict) and set(ref) == {"span_id"}:
                    span_id = ref["span_id"]
                else:
                    raise ReferenceProtocolError("span_only_reference_required")
                if not isinstance(span_id, str) or span_id not in self.wire_to_span:
                    raise ReferenceProtocolError("unknown_span")
                if visible_spans is not None and span_id not in visible_spans:
                    raise ReferenceProtocolError("unseen_review_span")
                refs.append(copy.deepcopy(self.spans[self.wire_to_span[span_id]]))
            result[key] = refs
        return result

    def digest(self):
        bound = (
            {"spans": self.spans, "wire_to_span": self.wire_to_span}
            if self.short_ids
            else self.spans
        )
        return hashlib.sha256(
            json.dumps(bound, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()

    def project(self, value):
        """Present already bound packet references using the same selectable IDs."""
        if isinstance(value, list):
            return [self.project(v) for v in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, v in value.items():
            if key == "source_refs":
                result[key] = []
                for ref in v:
                    found = next(
                        (span for span, stored in self.spans.items() if stored == ref), None
                    )
                    if found is None:
                        raise ReferenceProtocolError("packet_span_missing")
                    result[key].append({"span_id": self.span_to_wire[found]})
            else:
                result[key] = self.project(v)
        return result
