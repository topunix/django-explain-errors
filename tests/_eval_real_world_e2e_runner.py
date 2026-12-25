"""Subprocess helper for test_eval_real_world_replay.RunTest.

    python -m tests._eval_real_world_e2e_runner DIR [option ...]

Runs evals.real_world.run.main() on the fixtures in DIR/fixtures, with the
OpenAI client mocked. In a process of its own, because main() configures
Django's settings and the test suite's process already has some.
"""
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch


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


def main():
    from evals.real_world.run import main as run_main

    tmp = Path(sys.argv[1])
    checkouts_dir = tmp / "checkouts"
    os.environ["OPENAI_API_KEY"] = "test-key"
    os.environ.pop("OPENAI_MODEL", None)
    with patch("openai.OpenAI", side_effect=fake_client):
        run_main(sys.argv[2:], tmp / "fixtures", checkouts_dir, tmp / "results")
    for name, module in list(sys.modules.items()):
        if (getattr(module, "__file__", None) or "").startswith(str(checkouts_dir)):
            sys.exit(f"{name} was imported from the checkout")


if __name__ == "__main__":
    main()
