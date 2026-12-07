"""What `codex exec --output-schema` accepts, as observed against Codex 0.171.0: an object at the root with no
oneOf/anyOf/allOf/enum/not there, and below it every object listing all its properties in `required` with
`additionalProperties: false`. Stdlib only: a stand-in Codex runs this under its own interpreter."""

BANNED = {"oneOf", "allOf", "not", "const"}


def _root(schema):
    found = ["$: root is not type object"] if schema.get("type") != "object" else []
    return found + [f"$: top-level {key}" for key in ("oneOf", "anyOf", "allOf", "enum", "not") if key in schema]


def violations(schema, path="$"):
    """Every way `schema` breaks the rules, each naming where."""
    if not isinstance(schema, dict):
        return [f"{path}: not an object schema"]
    found = _root(schema) if path == "$" else []
    found += [f"{path}: keyword {key}" for key in sorted(BANNED & set(schema))]
    if "type" not in schema and "anyOf" not in schema:
        found.append(f"{path}: no type")
    if schema.get("type") == "object":
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            return [*found, f"{path}: object without properties"]
        if schema.get("required") != list(properties):
            found.append(f"{path}: required is not every property")
        if schema.get("additionalProperties") is not False:
            found.append(f"{path}: additionalProperties is not false")
        for name, sub in properties.items():
            found += violations(sub, f"{path}.{name}")
    if schema.get("type") == "array":
        found += violations(schema.get("items"), f"{path}[]")
    for index, branch in enumerate(schema.get("anyOf", ())):
        found += violations(branch, f"{path}|{index}")
    return found
