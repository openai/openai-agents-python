"""Check that the SDK can be imported from an example script."""

import openai_agents.codex as codex

if __name__ == "__main__":
    print(f"Imported {codex.__name__} from {codex.__file__}")
