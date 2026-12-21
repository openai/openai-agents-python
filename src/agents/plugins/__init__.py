"""Use plugins in an app that already runs an agent.

To add a language to a pickup desk, open examples/basic/plugin_pickup.py.

Pass the desk's point to your pack factory. Use point.bind(reader) to add your voice.

Importing a running script can create a second point or class that the desk never uses.

Declare shared types and library-owned points once, in a module both the desk and pack import.

Use the point's bound methods. Bare ExtensionPoint class calls can lose the callback's type.

Choose the language before issuing a code. Pass the pack to PluginSet, then
call selection.for_agent(desk) to check that it supports your desk. Keep
using your existing agent and Runner to issue the code.

Give that BoundPlugins value to the display. It reads the formatters with
point.resolve(host) and chooses what to pass them. Use inspect_plugins(host)
to see which releases the display uses and in what order.

To add a pack, use the new selection returned by selection.with_plugins(another_pack(point)).

To upgrade or remove one, select the packs you want. Existing displays keep their selection.

Plugins have your app's process privileges. Import only code you trust.
"""

from ._kernel import (
    PLUGIN_API_VERSION,
    BoundPlugins,
    Extension,
    ExtensionPoint,
    Plugin,
    PluginBinding,
    PluginInfo,
    PluginSet,
    inspect_plugins,
)

__all__ = [
    "PLUGIN_API_VERSION",
    "Extension",
    "ExtensionPoint",
    "Plugin",
    "PluginBinding",
    "PluginInfo",
    "inspect_plugins",
    "BoundPlugins",
    "PluginSet",
]
