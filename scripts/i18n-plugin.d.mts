declare const plugin: (babel: unknown, opts?: { onMessage?: (key: string, file: string) => void }) => { name: string };
export default plugin;
