# Install Apple Mail MCP in read-only mode

Start on a Mac with an account in Mail and `uvx` available. The PyPI package
is `apple-mailbox-mcp`. Search runs on the Mac. The assistant receives the
results and may share them with its model provider.

1. Ask the user to grant Full Disk Access to the terminal and the app that
   launches the server in System Settings > Privacy & Security > Full Disk
   Access. Quit and reopen those apps.
2. Run `uvx apple-mailbox-mcp setup`. For a first read, leave the sending
   address blank and decline both background jobs. The optional index lets
   you search inside messages. Setup waits for the build if you choose it.
3. Register `apple-mail` over stdio with command `uvx`, arguments
   `["apple-mailbox-mcp"]` and environment `{"EMAIL_MCP_READ_ONLY":"1"}`.
   Add this setting even if you skipped sending. The default configuration
   includes tools that can move mail.
4. Run `uvx apple-mailbox-mcp status`. Restart the client and call `doctor`
   there to check Mail access from the app. Confirm that `search_emails` is
   available and `send_email` and `triage_apply` are absent.

Diagnostics may prompt for Mail Automation. Basic search works without it.
Read-only mode still allows local indexing, saving requested attachments and
asking Mail to sync. See the [client examples](docs/getting-started.md#connect-your-assistant)
and [tool reference](docs/reference.md#tool-reference).
