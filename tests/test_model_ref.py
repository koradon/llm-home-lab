"""The names a catalog model answers to, owned by ``ModelRef``.

Intent (issue #185): one value object matches a requested name against a model's id and
aliases, in place of the separate lookups the gateway had before.
"""

from llm_home_lab.placement.model_ref import ModelRef, position_of


def test_a_model_answers_to_its_id_and_its_aliases_and_nothing_else() -> None:
    # A llama-cpp model as the node client contract's capabilities example lists it.
    gemma = ModelRef("gemma-4-e4b", ("gemma-4-e4b-it",))

    answers = {name: gemma.matches(name) for name in ("gemma-4-e4b", "gemma-4-e4b-it", "gemma-4")}

    assert answers == {"gemma-4-e4b": True, "gemma-4-e4b-it": True, "gemma-4": False}
    assert gemma.names == {"gemma-4-e4b", "gemma-4-e4b-it"}


def test_a_name_finds_the_model_with_that_id_before_one_that_has_it_as_an_alias() -> None:
    # One engine's model id is another engine's alias, and the alias holder is listed first.
    catalog = [
        ModelRef("qwen4-35b-a3b-splash", ("qwen4-35b-a3b", "qwen4")),
        ModelRef("qwen4-35b-a3b"),
    ]

    by_id = position_of(catalog, "qwen4-35b-a3b")
    by_alias = position_of(catalog, "qwen4")
    unknown = position_of(catalog, "gemma-4")

    assert (by_id, by_alias, unknown) == (1, 0, None)
