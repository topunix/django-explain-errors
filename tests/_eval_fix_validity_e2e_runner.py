"""Subprocess helper for test_eval_fix_validity.EndToEndTest.

Runs `evals.fix_validity.main()` with the patch writer mocked, in a separate
process from the main test suite: the patch stage calls `django.setup()` with
the fixture app's settings, which the suite's process, already set up with
test_settings, cannot load (see tests/_eval_harness_e2e_runner.py).
"""
import json
import os
from unittest.mock import MagicMock, patch

from evals.oracle_fixes import FIXES


def _reply(prompt):
    """The known-good fix for a RAG-on explanation, the swallow fix for a
    RAG-off one and no fix for the control. The test's explanations read
    "sentinel-<arm>-<fixture>".
    """
    explanation = prompt.split("## Explanation\n\n")[1].strip()
    if not explanation.startswith("sentinel-"):
        return {"fix_proposed": False, "edits": []}
    _, arm, name = explanation.split("-")
    fixes = FIXES[name]
    edits = fixes.known_good if arm == "rag_on" else fixes.swallow
    return {"fix_proposed": True, "edits": [edit._asdict() for edit in edits]}


def _create(messages, **kwargs):
    content = json.dumps(_reply(messages[0]["content"]))
    return MagicMock(
        choices=[MagicMock(message=MagicMock(content=content), finish_reason="stop")],
        usage=MagicMock(prompt_tokens=10, completion_tokens=5),
    )


def main():
    os.environ["OPENAI_API_KEY"] = "patcher-test-key"
    os.environ["EVAL_PATCHER_MODEL"] = "patcher-test-model"

    client = MagicMock()
    client.with_options.return_value.chat.completions.create.side_effect = _create
    with patch("openai.OpenAI", return_value=client):
        from evals.fix_validity import main as fix_validity_main

        fix_validity_main()


if __name__ == "__main__":
    main()
