"""The arms of a real-world run: ways to put the project's source in the prompt.

What each of them does is in "The arms" in evals/METHODOLOGY.md.
"""
import argparse
from collections import namedtuple

OFF = "off"  # without RAG
RAG = "a"  # RAG as shipped
ARMS = (OFF, RAG, "b1", "b2", "c1", "c2")
DEFAULT_ARMS = (OFF, RAG)

# The arms whose calls retrieve. The others but OFF have pins alone in the prompt.
RETRIEVING_ARMS = (RAG, "c1", "c2")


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


class Comparison(namedtuple("Comparison", ["candidate", "baseline"])):
    """Two arms that are judged against each other. The judging code that the
    synthetic harness shares calls the candidate rag_on and the baseline rag_off.
    """

    @property
    def key(self):
        """Its name in the results file."""
        return f"{self.candidate}_vs_{self.baseline}"

    def calls_in(self, calls):
        """Those of `calls` that are of its two arms."""
        return [call for call in calls if arm_of(call) in self]

    def as_sides(self, calls):
        """Its calls_in(), as the shared code takes them: with rag_enabled true for
        the candidate and false for the baseline, whether or not they had RAG.
        """
        return [
            {**call, "rag_enabled": arm_of(call) == self.candidate} for call in self.calls_in(calls)
        ]

    def judgments_in(self, judgments):
        """Those of `judgments` that are of it."""
        return [judgment for judgment in judgments if comparison_of(judgment) == self]


# Of the default arms, and of a file from before the arms were recorded.
DEFAULT_COMPARISON = Comparison(RAG, OFF)


def comparisons(arms):
    """A Comparison of each of `arms` but the first with the first, the baseline."""
    return [Comparison(candidate, arms[0]) for candidate in arms[1:]]


def arm_of(call):
    return call.get("arm", RAG if call["rag_enabled"] else OFF)


def arms_of(calls):
    """The arms of a run, in the order they were listed: each fixture's calls are in
    that order.
    """
    if any("arm" not in call for call in calls):
        return DEFAULT_ARMS
    return tuple(dict.fromkeys(call["arm"] for call in calls))


def comparison_of(judgment):
    if "candidate" not in judgment:
        return DEFAULT_COMPARISON
    return Comparison(judgment["candidate"], judgment["baseline"])
