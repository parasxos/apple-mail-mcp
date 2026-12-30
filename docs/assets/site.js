// The inbox examples only change the page. They never access Mail.
const examples = document.querySelector('.switch')
const announcement = document.querySelector('#demo [role=status]')
examples.hidden = false
for (const button of examples.querySelectorAll('button')) {
  button.addEventListener('click', () => {
    for (const choice of examples.querySelectorAll('button')) {
      const current = choice === button
      choice.setAttribute('aria-pressed', String(current))
      const panel = document.getElementById(choice.getAttribute('aria-controls'))
      panel.hidden = !current
      if (current) {
        announcement.textContent = panel.querySelector('h3').textContent + ' ' +
          panel.querySelector('p').textContent
      }
    }
  })
}

const filing = document.querySelector('#filing')
const preview = filing.querySelector('output')
filing.addEventListener('change', () => { preview.textContent = '' })
filing.querySelector('button').addEventListener('click', () => {
  const names = selector => Array.from(
    filing.querySelectorAll(selector), item => item.labels[0].textContent.trim()
  ).join(', ')
  const move = names('input:checked')
  const keep = names('input:not(:checked)')
  preview.textContent = move
    ? 'Move to Expenses: ' + move + '.' + (keep ? ' Keep in Inbox: ' + keep + '.' : '')
    : 'All three receipts stay in Inbox.'
})

function addCopyButton(block, label) {
  const code = block.querySelector('code')
  const button = document.createElement('button')
  const status = document.createElement('span')
  status.className = 'sr-only'
  status.setAttribute('role', 'status')
  const action = document.createElement('span')
  const target = document.createElement('span')
  target.className = 'sr-only'
  target.textContent = ' ' + label
  button.type = 'button'
  action.textContent = 'Copy'
  button.append(action, target)
  let reset
  button.addEventListener('click', async () => {
    clearTimeout(reset)
    try {
      await navigator.clipboard.writeText(code.textContent)
      action.textContent = 'Copied'
      status.textContent = 'Copied ' + label
    } catch {
      const range = document.createRange()
      range.selectNodeContents(code)
      const selection = window.getSelection()
      selection.removeAllRanges()
      selection.addRange(range)
      action.textContent = 'Press ⌘C'
      status.textContent = 'Text selected. Press Command C to copy.'
    }
    reset = setTimeout(() => {
      action.textContent = 'Copy'
      status.textContent = ''
    }, 2500)
  })
  block.append(button, status)
}

const client = document.querySelector('#client')
const config = document.querySelector('#config')
const paths = {
  desktop: '~/Library/Application Support/Claude/claude_desktop_config.json',
  cursor: '~/.cursor/mcp.json',
  vscode: '.vscode/mcp.json'
}

function showConfiguration() {
  const app = client.value
  if (!app) {
    config.replaceChildren()
    return
  }
  const help = document.createElement('p')
  const block = document.createElement('pre')
  const code = document.createElement('code')
  if (app === 'claude' || app === 'codex') {
    help.textContent = 'Run this command in your terminal.'
    const scope = app === 'claude' ? ' --scope user' : ''
    code.textContent = app + ' mcp add' + scope +
      ' apple-mail --env EMAIL_MCP_READ_ONLY=1 -- uvx apple-mailbox-mcp'
  } else {
    const path = document.createElement('code')
    path.textContent = paths[app]
    const entry = {
      command: 'uvx',
      args: ['apple-mailbox-mcp'],
      env: { EMAIL_MCP_READ_ONLY: '1' }
    }
    if (app === 'vscode') entry.type = 'stdio'
    const key = app === 'vscode' ? 'servers' : 'mcpServers'
    help.append('Use this in ', path, '. If you have other servers, add only the apple-mail entry under ' + key + '.')
    code.textContent = JSON.stringify({ [key]: { 'apple-mail': entry } }, null, 2)
  }
  block.append(code)
  addCopyButton(block, client.selectedOptions[0].textContent + ' configuration')
  config.replaceChildren(help, block)
}

addCopyButton(document.querySelector('#setup pre'), 'setup command')
client.hidden = false
client.addEventListener('change', showConfiguration)
showConfiguration()
