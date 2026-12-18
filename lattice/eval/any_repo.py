"""The Any repo gate's measure: two distinct fixture folders, each with a `change` ask that passed and whose change was delivered as a branch in the
newest finished eval run. Two profiles of one folder count once."""

from lattice.eval.record import word

NEEDED = 2


def _qualifies(row: dict) -> bool:
    return row["kind"] == "change" and bool(row["verdict"]) and word(row["verdict"]) == "pass" and row["delivered"]


def measure(record: dict) -> tuple[str, str]:
    """Count folders at delivery time. A later edit to a profile cannot turn one result into two."""
    counted: dict[str, str] = {}
    for row in record["asks"]:
        if not isinstance(row.get("repo"), str) or type(row.get("delivered")) is not bool:
            return "no evidence", f"ask {row['id']} names no repo and delivery result: the run was made before they were recorded"
        if _qualifies(row):
            folder = row.get("fixtureId")
            if not isinstance(folder, str) or not folder:
                return "no evidence", f"ask {row['id']} has no recorded folder identity"
            counted.setdefault(folder, row["repo"])
    names = sorted(counted.values())
    if len(counted) >= NEEDED:
        return "pass", f"{', '.join(names)} each have a passed change ask delivered as a branch"
    return "no evidence", f"{len(counted)} of {NEEDED} distinct repos qualify ({', '.join(names) or 'none'}); a repo needs a passed change ask delivered as a branch"
