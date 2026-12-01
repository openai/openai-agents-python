# End a live network review when its requester disconnects

The pinned runtime drops its approval receiver when a network client disconnects. The command and turn can keep running, and neither identifies which network review ended. A Python handler can then wait for a prompt that no longer exists.

[This patch](04-network-review-lifetime.patch) lets the private reader subscribe to the lifetime of the exact pending review. Only the waiting future holds the sender. Dropping the future closes that signal even if the caller subscribes after the disconnect. The existing decision channel still carries every approval. This change adds no protocol event and grants no permissions.

Follow the [wheel verification steps](README.md#test-a-change). Start a local network review, close that client and hold the next model response open. The matching handler should cancel while other reviews can still return their own decisions. Check the usual approve, deny and interrupt paths. Remove this patch when the pinned runtime supplies a per-prompt resolution notification.
