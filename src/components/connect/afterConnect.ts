import type { AiAppId } from '@shared/aiApps';

/** What makes each app read its settings again: nearly every "I connected it and
 *  nothing happened" is an app that only does so when it starts. */
export const AFTER_CONNECT: Record<AiAppId, { text: string }> = {
  // Kip Agent 1.0.1 loads Claude Code's servers into threads, but by default not
  // into Kip's own conversation or automation runs (its Settings, Token use,
  // Your MCP servers). A connector brought in under its Connectors loads in all.
  'krypt-agent': { text: 'Start a new thread. To use it with Kip himself or in an automation too, open Settings, Connectors and press Bring in beside krypt-trader.' },
  'claude-code': { text: 'Start a new session.' },
  'claude-desktop': { text: 'Quit it fully (right-click its icon by the clock, Quit), then open it again.' },
  codex: { text: 'In the ChatGPT desktop app (not the website) open Settings, MCP servers, and press Restart. In Codex start a new session.' },
  cursor: { text: 'Restart it, open Customize, MCPs, check that krypt-trader is on, then start a new chat.' },
  vscode: { text: 'Open the chat in Agent mode. If it asks whether to trust krypt-trader, say yes.' },
  antigravity: { text: 'Restart it, then type /mcp in a chat to check that krypt-trader is there.' },
  qwen: { text: 'Start a new session.' },
  'gemini-cli': { text: 'Start a new session.' },
  kilo: { text: 'Start a new session.' },
  opencode: { text: 'Start a new session.' },
  windsurf: { text: 'Restart it, open Customize, MCPs, then start a new chat.' },
  cline: { text: 'Open the MCP servers list in Cline and check that krypt-trader is on.' },
  lmstudio: { text: 'Open the chat and switch krypt-trader on under Integrations. The model must be able to use tools.' },
  zed: { text: 'Open the Agent settings and look for a green dot beside krypt-trader.' },
  kiro: { text: 'Open its MCP servers list and check that krypt-trader is on.' },
  junie: { text: 'Start a new session.' },
  warp: { text: 'Open Settings, MCP servers, and check that krypt-trader is running.' },
  droid: { text: 'Start a new session.' },
  amp: { text: 'Start a new session.' },
  'krypt-code': { text: 'Start a new session.' },
};
