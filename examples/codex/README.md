# Codex examples

[Install v1](../../native/codex/README.md#install-v1) in a virtual environment, then run these scripts from the repository root. Set `OPENAI_API_KEY` and `OPENAI_MODEL` for the agent examples. They make billable model requests.

| Script | What it checks |
| --- | --- |
| `python examples/codex/check_install.py` | The installed Codex runtime imports. |
| `python examples/codex/local_single_turn.py` | An agent fixes a shipping calculation in a temporary local sandbox. The original check runs again in a fresh command sandbox. |
| `python examples/codex/modal_single_turn.py` | The same fix and check run on a temporary Modal VM. Install the `codex-modal` extra and set `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` first. |
| `python examples/codex/direct_multi_turn.py` | Two turns inspect and clean a CSV through an authenticated loopback exec server. The second turn streams its reply. |
| `python examples/codex/resume_after_shutdown.py` | A second Python process restores a trusted JSON checkpoint and uses the first turn's reporting rule in a new workspace. |

On Linux, the local, direct, and resume examples require user namespaces. They also require the Codex CLI supplied with the wheel. The Modal example creates a VM and can incur Modal charges. Each example uses temporary files or a temporary VM and checks the result before reporting success.
