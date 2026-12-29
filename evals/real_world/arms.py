"""The arms of a real-world run: ways to put the project's source in the prompt.

What each of them does is in "The arms" in evals/METHODOLOGY.md.
"""
import argparse

OFF = "off"  # without RAG
RAG = "a"  # RAG as shipped
ARMS = (OFF, RAG, "c1", "c2")
DEFAULT_ARMS = (OFF, RAG)


def parse_arms(text):
    """The value of --arms as a tuple of names, in the order given."""
    arms = tuple(text.split(","))
    unknown = [arm for arm in arms if arm not in ARMS]
    if unknown:
        raise argparse.ArgumentTypeError(
            f"no arm named {', '.join(map(repr, unknown))}. The arms are {', '.join(ARMS)}"
        )
    if len(set(arms)) < len(arms):
        raise argparse.ArgumentTypeError(f"an arm is listed twice in {text!r}")
    return arms
