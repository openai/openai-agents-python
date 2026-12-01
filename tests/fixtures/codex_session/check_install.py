"""Check that the SDK can be imported from an example script."""

from agents.models import _codex_session

if __name__ == "__main__":
    print(f"Imported {_codex_session.__name__} from {_codex_session.__file__}")
