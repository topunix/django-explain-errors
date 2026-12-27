"""Subprocess helper for test_eval_real_world_replay.RunTest.

    python -m tests._eval_real_world_e2e_runner DIR [option ...]

Runs evals/real_world/run.py as a script, down to its exit status, on the
fixtures in DIR/fixtures, with the OpenAI client mocked, that of the judge too. In
a process of its own, because main() configures Django's settings and the test
suite's process already has some. The prompts that the judge was sent are written
to DIR/judge_prompts.json, and to DIR/other_clients.json how many clients were made
for anything but the judge.

EVAL_E2E_JUDGE_FAILURES="0,2" makes the judge's first and third replies ones that
cannot be parsed.
"""
import json
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch


JUDGE_KEY = "judge-test-key"


def judge_reply(winner="A"):
    """A reply in which A is right about everything and B only about the cause."""
    questions = ("points_to_fix_location", "fix_would_work", "written_for_learner")
    return json.dumps({
        "a": {
            "claims": [{"claim": "order can be None", "status": "verified"}] * 2,
            "identifies_cause": True,
            **dict.fromkeys(questions, True),
        },
        "b": {
            "claims": [{"claim": "title is a method", "status": "contradicted"}],
            "identifies_cause": True,
            **dict.fromkeys(questions, False),
        },
        "winner": winner,
        "reasoning": "A names the place.",
    })


def fake_client(**kwargs):
    """A client for both the chat and the embeddings API."""
    client = MagicMock()
    client.chat.completions.create.return_value = MagicMock(
        choices=[
            MagicMock(message=MagicMock(content="Mocked explanation."), finish_reason="stop")
        ],
        usage=MagicMock(prompt_tokens=10, completion_tokens=5),
    )
    client.embeddings.create.side_effect = lambda model, input: MagicMock(
        data=[MagicMock(embedding=[0.1, 0.2, 0.3]) for _ in input]
    )
    return client


def judge_client(failures):
    """A client for the judge, whose replies numbered in `failures` are not JSON."""
    client = MagicMock()

    def create(**kwargs):
        reply = "not JSON" if client.chat.completions.create.call_count - 1 in failures else judge_reply()
        return MagicMock(
            choices=[MagicMock(message=MagicMock(content=reply), finish_reason="stop")],
            usage=MagicMock(prompt_tokens=200, completion_tokens=80),
        )

    client.chat.completions.create.side_effect = create
    return client


def main():
    tmp = Path(sys.argv.pop(1))
    checkouts_dir = tmp / "checkouts"
    os.environ.pop("OPENAI_MODEL", None)
    failures = os.environ.get("EVAL_E2E_JUDGE_FAILURES")
    judge = judge_client({int(number) for number in failures.split(",")} if failures else ())

    other_clients = []

    def make_client(**kwargs):
        if kwargs.get("api_key") == JUDGE_KEY:
            return judge
        other_clients.append(fake_client())
        return other_clients[-1]

    status = None
    with patch("openai.OpenAI", side_effect=make_client), \
            patch("evals.real_world.loader.FIXTURES_DIR", tmp / "fixtures"), \
            patch("evals.real_world.fetch.CHECKOUTS_DIR", checkouts_dir), \
            patch("evals.run.RESULTS_DIR", tmp / "results"):
        try:
            runpy.run_module("evals.real_world.run", run_name="__main__")
        except SystemExit as exc:
            status = exc.code
    prompts = [
        call.kwargs["messages"][0]["content"]
        for call in judge.chat.completions.create.call_args_list
    ]
    (tmp / "judge_prompts.json").write_text(json.dumps(prompts), encoding="utf-8")
    (tmp / "other_clients.json").write_text(json.dumps(len(other_clients)), encoding="utf-8")
    for name, module in list(sys.modules.items()):
        if (getattr(module, "__file__", None) or "").startswith(str(checkouts_dir)):
            sys.exit(f"{name} was imported from the checkout")
    sys.exit(status)


if __name__ == "__main__":
    main()
