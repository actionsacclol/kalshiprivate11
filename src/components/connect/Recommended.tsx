/**
 * Why the connect screen names Kip Agent first. One place, so its row and the
 * strip for people who do not have it yet say the same thing.
 */
export function RecommendedChip(): JSX.Element {
  return (
    <span className="ml-2 whitespace-nowrap rounded-full bg-krypt-accent/15 px-1.5 py-0.5 text-[10px] font-medium text-krypt-accent">
      Recommended
    </span>
  );
}

export function RecommendedWhy(): JSX.Element {
  return <>Krypt&apos;s own AI app. It runs your AI agents in one place, gets better at your work as it goes, and uses less of your AI plan.</>;
}
