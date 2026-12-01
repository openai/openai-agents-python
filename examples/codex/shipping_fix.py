"""Diagnose a shipping bug, reopen the conversation, and stream the fix.

Use --backend local only on a trusted, disposable host. Local commands run as
your user. The modal backend requires the Modal extra and a configured account.
"""

import argparse
import asyncio
from contextlib import aclosing, closing
from pathlib import Path
from tempfile import TemporaryDirectory

from agents import RunConfig, Runner, SQLiteSession
from agents.models.codex import CodexProvider
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Shell
from agents.sandbox.entries import File
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

SHIPPING = """def shipping_fee(subtotal_cents):
    return 0 if subtotal_cents > 5000 else 499
"""
CHECK = """from shipping import shipping_fee

assert shipping_fee(4999) == 499
assert shipping_fee(5000) == 0, "Orders of exactly $50 should ship free"
assert shipping_fee(5001) == 0
"""


async def main(backend: str) -> None:
    manifest = Manifest(
        entries={
            "shipping.py": File(content=SHIPPING.encode()),
            "check_shipping.py": File(content=CHECK.encode()),
        }
    )
    if backend == "modal":
        from agents.extensions.sandbox import ModalSandboxClient, ModalSandboxClientOptions

        modal_client = ModalSandboxClient()
        delete = modal_client.delete
        sandbox = await modal_client.create(
            manifest=manifest, options=ModalSandboxClientOptions(app_name="shipping-example")
        )
    else:
        local_client = UnixLocalSandboxClient()
        delete = local_client.delete
        sandbox = await local_client.create(manifest=manifest)

    try:
        with TemporaryDirectory() as directory:
            database = Path(directory) / "history.db"
            async with aclosing(CodexProvider()) as provider, sandbox:
                agent = SandboxAgent(name="Shipping", capabilities=[Shell()])
                config = RunConfig(
                    model_provider=provider,
                    sandbox=SandboxRunConfig(session=sandbox),
                    tracing_disabled=True,
                )
                with closing(SQLiteSession("shipping", database)) as session:
                    review = await Runner.run(
                        agent,
                        "Run python3 -B check_shipping.py and explain the failure. Leave both files unchanged.",
                        session=session,
                        run_config=config,
                    )
                    print(review.final_output)

                with closing(SQLiteSession("shipping", database)) as session:
                    result = Runner.run_streamed(
                        agent,
                        "Fix the bug you found in shipping.py and rerun the check.",
                        session=session,
                        run_config=config,
                    )
                    async for event in result.stream_events():
                        if (
                            event.type == "raw_response_event"
                            and event.data.type == "response.output_text.delta"
                        ):
                            print(event.data.delta, end="", flush=True)
                    print()

                # Run the original check even if the agent edited the copy in the workspace.
                check = await sandbox.exec("python3", "-EB", "-c", CHECK, shell=False, timeout=15)
                if check.exit_code != 0:
                    raise RuntimeError(
                        f"Shipping check failed: {check.stderr.decode(errors='replace')}"
                    )
                print("Verified shipping fees below, at, and above $50.")
    finally:
        await delete(sandbox)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("local", "modal"), required=True)
    asyncio.run(main(parser.parse_args().backend))
