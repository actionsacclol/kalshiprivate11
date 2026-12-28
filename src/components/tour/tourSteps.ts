import type { PageId } from '../../state/lastPage';

/**
 * The app tour: one stop per sidebar section, in sidebar order, then the few
 * header controls a beginner has to understand before trusting anything else
 * on screen.
 *
 * Each step names a `data-tour` target rather than a selector or a label.
 * QA tooling matches nav buttons on their visible text, so the tour must not
 * depend on (or change) that text; and a CSS selector here would silently
 * stop matching the day someone restyles the sidebar. A test renders the
 * Sidebar, TopBar and TitleBar and fails if any step's target is missing, and
 * another derives the order from the Sidebar's own nav definition, so a tab
 * added later without a stop here fails the suite instead of being skipped.
 *
 * The copy is held to the app's rules: no feature that isn't there, no hint
 * that the bundled strategies make money (none has a proven edge), and agents
 * are described as starting on paper because they do.
 */

export type TourSide = 'right' | 'left' | 'bottom' | 'top';

export interface TourStep {
  /** The `data-tour` value of the element this step points at. */
  id: string;
  /** Eyebrow above the title: "Sidebar", "Status" or "Header". */
  group: string;
  title: string;
  /** One or two plain sentences: what it is for, when a beginner uses it. */
  body: string;
  /** The page "Go there" opens. Only nav steps have one. */
  page?: PageId;
  /** Where the card prefers to sit, in order. Default: right, left, bottom, top. */
  prefer?: TourSide[];
}

/** The one place the nav's `data-tour` naming lives; Sidebar uses it too. */
export const navTourId = (page: PageId): string => `nav-${page}`;

const nav = (page: PageId, title: string, body: string): TourStep => ({
  id: navTourId(page), group: 'Sidebar', title, body, page,
});

/** Header elements sit along the top and right edge; the card goes below. */
const HEADER_SIDES: TourSide[] = ['bottom', 'left', 'right', 'top'];

export const TOUR_STEPS: TourStep[] = [
  nav('dashboard', 'Dashboard',
    'What needs your attention, what is open and how the account is doing. '
    + 'It also says why the bot is not trading when it is not.'),
  nav('aiAgents', 'AI Agents',
    'Connect an AI here and give it a first job. It starts with practice money.'),
  nav('scripts', 'Strategies',
    'Make your own strategy: start from an example, write one, or have an AI write it. '
    + 'Test it on past markets, then let it run on paper.'),
  nav('terminal', 'Terminal',
    'Browse every Kalshi market, read its rules and trade by hand. '
    + 'My Book lists every position and resting order in the account, whoever placed it.'),
  nav('positions', 'Bot',
    'The built-in bot: its positions, signals, history and saved settings. '
    + 'None of its strategies has a proven edge, so try anything new in Paper first.'),
  nav('crypto15m', 'Crypto',
    'Kalshi\'s 15-minute crypto markets, with their own engine and live switch, off by default. '
    + 'Perpetuals holds the volume farmer, which chases a signup reward and is not a profit strategy.'),
  nav('settings', 'Settings',
    'Paper or Live, sizing, risk and trading hours, plus your API key, phone remote, privacy and logs. '
    + 'Changes apply immediately, and Replay onboarding lives here too.'),
  nav('guide', 'Help',
    'How the app works and what each setting does, in more depth than this tour.'),

  // The chrome around the pages.
  {
    id: 'account-mode', group: 'Header', title: 'Paper or Live',
    body: 'Paper is practice with imaginary money. Press Live to trade real money: a short checklist opens first, and nothing changes until you finish it.',
    prefer: HEADER_SIDES,
  },
  {
    id: 'wallet', group: 'Header', title: 'Balance',
    body: 'Cash plus positions, and how this session is going. In Paper it is imaginary money on Kalshi\'s real prices.',
    prefer: HEADER_SIDES,
  },
  {
    id: 'engine-status', group: 'Status', title: 'What is armed',
    body: 'PAUSED when nothing trades by itself; otherwise PAPER or LIVE, followed by each armed engine. Hover it for the details.',
  },
  {
    id: 'trading-toggle', group: 'Header', title: 'Start / Pause trading',
    body: 'Starts or pauses the main bot. Pause stops that bot only: agents, scripts and 15m runners each have their own switch.',
    prefer: HEADER_SIDES,
  },
  {
    id: 'tour-info', group: 'Header', title: 'Replay this tour',
    body: 'Click this any time to take the tour again. To see the first-run setup again, use Replay onboarding in Settings.',
    prefer: HEADER_SIDES,
  },
];
