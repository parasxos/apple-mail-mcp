# Get started with Apple Mail MCP

These steps let your assistant read mail without giving it tools to send
or move messages. You'll need a Mac with your accounts set up in Mail and
[uv](https://docs.astral.sh/uv/getting-started/installation/), which includes `uvx`.
Search runs on your Mac. Your assistant can share results with its AI provider.

## Set up your Mac

1. macOS protects the files Apple Mail MCP reads to search your mail.
   Open **System Settings → Privacy & Security → Full Disk Access**.
   Enable your terminal app. If a separate app like Claude Desktop will
   launch Apple Mail MCP, enable that app too. Quit and reopen each app.
2. Setup prints a configuration that allows mailbox changes. For read-only
   access, skip that configuration and use the [examples below](#connect-your-assistant).
   Run this in your terminal.

   ```bash
   uvx apple-mailbox-mcp setup
   ```

3. For a first look, leave the sending address blank and answer `n` to the
   background sender and nightly index refresh. Choose `y` to search inside
   message bodies. The first index build can take several minutes. You can
   skip it and run setup again later.
4. Run this check and look for `[OK] Read mail` under **Mail access**.

   ```bash
   uvx apple-mailbox-mcp status
   ```

The terminal can show `Mode: read and write` because your assistant has
its own settings. **NEEDS ATTENTION** for a missing sending identity
doesn't prevent reading. macOS may also ask to control Mail during setup.
Automation is needed for refreshing and filing mail. You can search without it.

## Connect your assistant

Choose one app. These examples set `EMAIL_MCP_READ_ONLY=1` so this server
offers no tools to send, schedule, draft or file mail. Search can update the
local index and requested attachments are saved to disk.

If you already have servers configured, add just the `apple-mail` entry.

### Claude Code

```bash
claude mcp add --scope user apple-mail --env EMAIL_MCP_READ_ONLY=1 -- uvx apple-mailbox-mcp
```

### Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`.

```json
{
  "mcpServers": {
    "apple-mail": {
      "command": "uvx",
      "args": ["apple-mailbox-mcp"],
      "env": { "EMAIL_MCP_READ_ONLY": "1" }
    }
  }
}
```

### Cursor

Use the [Claude Desktop configuration](#claude-desktop) in
`~/.cursor/mcp.json` or the project’s `.cursor/mcp.json`.

### VS Code

In your project’s `.vscode/mcp.json`, use `servers`.

```json
{
  "servers": {
    "apple-mail": {
      "type": "stdio",
      "command": "uvx",
      "args": ["apple-mailbox-mcp"],
      "env": { "EMAIL_MCP_READ_ONLY": "1" }
    }
  }
}
```

### Codex CLI

```bash
codex mcp add apple-mail --env EMAIL_MCP_READ_ONLY=1 -- uvx apple-mailbox-mcp
```

## Ask your first question

Restart your assistant. In a new chat, ask it to run the Apple Mail MCP
`doctor` tool and confirm `read_only` is `true`. Then try this request.

> Show me the senders and subjects of my five newest inbox messages.

Compare the results with Mail. If you built the index, try searching for a
phrase you remember from the middle of a message.

## When you want to send or file mail

Removing `EMAIL_MCP_READ_ONLY` from the server configuration and restarting
the assistant enables all [tools](reference.md#tool-reference), including
mailbox changes. To send, run setup again and add a
[sending identity](reference.md#identities--transports). Recipients are
unrestricted by default. Set approval prompts in your assistant and
configure an allowlist if you want to limit recipients.

## Troubleshooting

| What happened | What to try |
|---|---|
| The app can’t find `uvx` | Run `which uvx` in your terminal and use the full path as the command. |
| The terminal can read mail but your assistant can’t | Check [Full Disk Access](reference.md#macos-full-disk-access) for the app launching the server. Quit and reopen it. |
| Older messages are missing from search | Check [index coverage](reference.md#body-search-coverage-and-recovery) with `uvx apple-mailbox-mcp status`. Run `uvx apple-mailbox-mcp fts --build` if you skipped the index. |
| Sending fails | Run `uvx apple-mailbox-mcp doctor` for the failing account and suggested fix. |

## Homebrew or pipx

If you prefer an installed command, choose one of these alternatives to `uvx`.

```bash
brew install parasxos/tap/apple-mail-mcp
```

```bash
pipx install apple-mailbox-mcp
```

Replace `uvx apple-mailbox-mcp` with `apple-mail-mcp` throughout, including
`setup` and `status`. In JSON, change `command` to the path from
`which apple-mail-mcp` and remove `args`. Check the copy you run with
`apple-mail-mcp --version` or `uvx apple-mailbox-mcp --version`.

The package is called `apple-mailbox-mcp`. The commands `apple-mail-mcp`
and `email-mcp` in diagnostics are aliases for the same program.
