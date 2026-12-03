"""Minimal JSON Schema validation for the subset the harness schemas use.

Supports: type (string or list, incl. null), enum, required, properties,
additionalProperties: false, items, minimum, maximum. Stdlib only, so the harness runs on
any Python >= 3.9 without installs. If the `jsonschema` package is importable it is used
instead (same verdicts on this subset; better messages).
"""
_TYPES = {"string": str, "boolean": bool, "object": dict, "array": list, "null": type(None)}


def _is(t, v):
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    return isinstance(v, _TYPES[t])


def _check(schema, v, path, errs):
    t = schema.get("type")
    if t is not None:
        ts = t if isinstance(t, list) else [t]
        if not any(_is(x, v) for x in ts):
            errs.append("%s: expected %s, got %s" % (path or "/", "|".join(ts), type(v).__name__))
            return
    if "enum" in schema and v not in schema["enum"]:
        errs.append("%s: %r not in %r" % (path or "/", v, schema["enum"]))
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if "minimum" in schema and v < schema["minimum"]:
            errs.append("%s: %r < minimum %r" % (path, v, schema["minimum"]))
        if "maximum" in schema and v > schema["maximum"]:
            errs.append("%s: %r > maximum %r" % (path, v, schema["maximum"]))
    if isinstance(v, dict):
        props = schema.get("properties", {})
        for r in schema.get("required", []):
            if r not in v:
                errs.append("%s/%s: required field missing" % (path, r))
        if schema.get("additionalProperties") is False:
            for k in v:
                if k not in props:
                    errs.append("%s/%s: unknown field" % (path, k))
        for k, sub in props.items():
            if k in v:
                _check(sub, v[k], "%s/%s" % (path, k), errs)
    if isinstance(v, list) and "items" in schema:
        for i, x in enumerate(v):
            _check(schema["items"], x, "%s/%d" % (path, i), errs)


def validate(schema, value):
    """Return a list of error strings; empty means valid."""
    try:
        import jsonschema  # noqa: F401
        from jsonschema import Draft7Validator
        return ["%s: %s" % ("/" + "/".join(map(str, e.path)), e.message)
                for e in Draft7Validator(schema).iter_errors(value)]
    except ImportError:
        errs = []
        _check(schema, value, "", errs)
        return errs
