<!-- mcp-name: io.github.parasxos/apple-mail-mcp -->

<h1>
  <picture>
    <source media="(max-width: 600px)" srcset="docs/assets/cover-mobile.png">
    <source media="(min-width: 601px)" srcset="docs/assets/cover.png">
    <img alt="Apple Mail MCP. Find the email you almost remember." src="https://raw.githubusercontent.com/parasxos/apple-mail-mcp/main/docs/assets/cover.png">
  </picture>
</h1>

**Ask your AI assistant to search Apple Mail on your Mac.** Start with a detail
from the message, even if you’ve forgotten the sender and subject.

> **You** &nbsp; Which hotel said we could arrive after midnight? Find the booking number.
>
> **Assistant** &nbsp; Hotel Lido in Como. Your booking number is **LC4821**.
> Ring the bell at the side entrance.

<details>
<summary>Read the sample confirmation</summary>

**Hotel Lido** · Your stay in Como · 14 May

Thanks for letting us know about the late train. For booking LC4821, you
can arrive after midnight. Ring the bell at the side entrance.

You can try three examples with fictional mail. Open `docs/index.html`
in a local copy of this repository. No connection to Mail is needed.

</details>

## Start with read-only access

[**Set up on your Mac**](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/getting-started.md)
with Claude Desktop, Claude Code, Codex CLI, Cursor or VS Code.

Search runs on your Mac. Your assistant receives the results it requests
and may share them with its AI provider. Use the guide’s read-only settings
to disable the sending and filing tools included by default.

macOS protects Mail’s local files. Give your terminal and the app that
launches the server [Full Disk Access](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/getting-started.md#set-up-your-mac).
Then run this command with [uv](https://docs.astral.sh/uv/getting-started/installation/).

```sh
uvx apple-mailbox-mcp setup
```

Skip sending and both background jobs. Build the index to search inside
messages. [Connect your assistant](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/getting-started.md#connect-your-assistant)
and try “Show me the senders and subjects of my five newest inbox messages.”

## What else can you ask?

| When you need to | Try asking your assistant |
|---|---|
| Find the right attachment | “Which kitchen quote did we approve? Show me the reply and get the matching PDF.” |
| Catch up before a meeting | “What changed in the launch thread since Friday? Quote the new deadline.” |
| [File mail](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/reference.md#triage-triage_plan--triage_apply--mailbox_create--mailbox_delete) | “Show me which receipts you’d move to Expenses. Leave them in place for now.” |
| [Prepare a reply](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/reference.md#drafts-create_draft) | “Save a reply in my Exchange Drafts confirming the new date.” |

Filing and drafting require write access. Saving drafts also needs a connected
Exchange account. With a sending address configured, you can
[send or schedule replies](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/reference.md#scheduled-send-schedule_email--list_scheduled--cancel_scheduled).
Your assistant controls approval prompts.

On one Mac with 266,238 messages, [local searches took 145 to 181 ms at the median](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/benchmarks.md#searching-the-whole-store).
Your assistant takes additional time to answer.

[Troubleshooting](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/getting-started.md#troubleshooting)
· [Tool reference](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/reference.md#tool-reference)
· [Architecture](https://github.com/parasxos/apple-mail-mcp/blob/main/docs/architecture.md)
· [MIT license](https://github.com/parasxos/apple-mail-mcp/blob/main/LICENSE)
