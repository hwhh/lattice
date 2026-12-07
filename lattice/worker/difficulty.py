"""Build and verify choices from the recorded scope: the difficulty tier each phase is routed at, and its turn limit."""

from dataclasses import dataclass, replace

DIFFICULTIES = ("low", "medium", "high", "xhigh", "max")
MAX_TURNS = 400
# A scope recorded before the scope rated difficulty chose a model word and an effort: the word picked the tier, the
# effort is ignored, and a missing turn limit was 200.
_LEGACY_TIER = {"sonnet": "medium", "opus": "high"}
_LEGACY_EFFORTS = ("low", "medium", "high")


@dataclass(frozen=True)
class Choice:
    difficulty: str
    maxTurns: int

    def __post_init__(self):
        if self.difficulty not in DIFFICULTIES:
            raise ValueError("unsupported difficulty")
        turns = self.maxTurns
        if type(turns) not in (int, float) or not 1 <= turns <= MAX_TURNS or int(turns) != turns:
            raise ValueError(f"maxTurns must be an integer from 1 to {MAX_TURNS}")
        object.__setattr__(self, "maxTurns", int(turns))


def _legacy(fields: dict) -> Choice:
    fields = {"maxTurns": 200, **fields}
    if fields.keys() != {"model", "effort", "maxTurns"} or fields["effort"] not in _LEGACY_EFFORTS:
        raise ValueError("choice fields do not match the schema")
    if fields["model"] not in tuple(_LEGACY_TIER):
        raise ValueError("unsupported model")
    return Choice(_LEGACY_TIER[fields["model"]], fields["maxTurns"])


def parse_choice(value: object, *, historical: bool = False) -> Choice:
    """A fresh choice is `{difficulty, maxTurns}`; a recorded one may also be the legacy `{model, effort, maxTurns?}`."""
    if not isinstance(value, dict):
        raise ValueError("choice must be an object")
    if historical and "model" in value:
        return _legacy(dict(value))
    if value.keys() != {"difficulty", "maxTurns"}:
        raise ValueError("choice fields do not match the schema")
    return Choice(value["difficulty"], value["maxTurns"])


DEFAULT_BUILD = Choice("medium", 200)


def at_least(choice: Choice, floor: Choice) -> Choice:
    return Choice(
        DIFFICULTIES[max(DIFFICULTIES.index(choice.difficulty), DIFFICULTIES.index(floor.difficulty))],
        max(choice.maxTurns, floor.maxTurns),
    )


def _stage(stage):
    if stage not in ("build", "verify"):
        raise ValueError("choice stage must be build or verify")


def choice_for(build: Choice, verify: Choice, stage: str) -> Choice:
    _stage(stage)
    if stage == "build":
        return build
    floored = at_least(verify, build)
    return replace(floored, maxTurns=verify.maxTurns)
