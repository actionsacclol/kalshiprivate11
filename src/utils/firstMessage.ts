/**
 * The first message a user gives their AI. One paste has to end in something to
 * look at: "tell me what you can do" ended in a list of tools.
 *
 * English in every language: the tool names are English and every one of these
 * AIs reads it. A forecast is what it asks for. An order is never promised,
 * because most honest runs end without one.
 */
export function firstMessage(canPractise: boolean, server = 'krypt-trader'): string {
  return [
    `Use ${server}. If you cannot see it, tell me to restart this app.`,
    '1. Call get_status.',
    '2. Use discover_markets (column volume, within_hours 48, min_minutes 60) to find busy markets that end in the next 48 hours. Pick three you can reason about and read their rules with get_market.',
    '3. Save your own honest forecast for all three with one record_forecasts call.',
    canPractise
      ? '4. If one clears the minimum edge after fees, you may place one practice order of up to 10 contracts. Placing no order is a normal result.'
      : '4. Do not place any orders.',
    '5. Tell me in plain words what you found.',
  ].join('\n');
}
