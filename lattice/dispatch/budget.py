"""The ask's token budget: whether what the ask has spent passes what it is allowed."""


def over(spend: int, budget: int, answered: int) -> bool:
    """Each answered `over-budget` park of the ask lets it spend one more budget."""
    return spend > budget * (1 + answered)
