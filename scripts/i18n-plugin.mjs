/**
 * Babel plugin: turns the English text in the source into lookups.
 *
 *   <p>You got <b>{n}</b> of them.</p>  ->  <p>{tx("You got <0>{1}</0> of them.", [...])}</p>
 *   toast.error('Could not save')       ->  toast.error(t("Could not save"))
 *
 * The English sentence is the key, so the source stays readable, nobody has to
 * invent ids, and a sentence without a translation simply shows in English.
 * Whole sentences are kept together, with the bold parts and numbers inside:
 * other languages put them in another order.
 *
 * `opts.onMessage(key, file)` collects the keys (scripts/i18n-extract.mjs).
 */

/** Files whose text is not the app talking to its user: scenes with their own
 *  text rules, prompts for an AI, posts that go out in English. */
const SKIP = /[\\/]src[\\/](hub|i18n)[\\/]|[\\/]utils[\\/](agentTemplates|firstMessage|share|brag|links)\.ts/;

const ATTRS = new Set([
  'title', 'subtitle', 'label', 'description', 'placeholder', 'hint', 'body', 'header', 'alt', 'aria-label',
  'confirmLabel', 'cancelLabel', 'emptyHint', 'tagline', 'note', 'suffix', 'word', 'text', 'sub', 'message', 'detail',
  'heading', 'caption', 'tooltip', 'short', 'group', 'blurb',
]);
/** Text on a component, but data in an object: { action: 'sell' } is an order. */
const JSX_ONLY = new Set(['why', 'action', 'empty', 'skipLabel']);
const INLINE = new Set(['span', 'b', 'strong', 'em', 'i', 'a', 'button', 'code', 'kbd']);
/** Typed by the user or read by a program: translated, they would stop working. */
const NEVER = new Set(['RESET', 'krypt-trader', 'From current 15m', 'dataMin - 5', 'pair {0}']);
/** Addresses, ids and code: one unbroken word with dots, brackets or x's in it. */
const CODE = /^\S*(\w\.\w|xxxx|\w\[)\S*$|^\{"/;
const HAS_WORD = /\p{L}{2}/u;
/** Free-standing text (a return value, a list entry) has to look like a phrase. */
const PHRASE = /^[A-Z“].*\s\S|^[A-Z][a-z]+-[a-z]+$/;
/** ...and so may a lower-case one ("held to the end"), if it isn't styling or a
 *  name this code compares against. */
const LOWER = /^[a-z0-9%][\w%'’/.,;:()¢-]*( [\w%'’/.,;:()¢{}—–=-]+)+[?!]?$/;
const STYLE = /(^| )(absolute|relative|fixed|hidden|inline|flex|grid|glass-\S+|solid|sans-serif|\d+px|rgba?\(\S*|\S+:\S+|[a-z]+-(\d|\[)\S*|(list|pointer|transition|outline|opacity|animate|text|bg|rounded|border)-\S+)( |$)/;
/** Single words this code only ever shows. Any other lone word may be an id. */
const ALONE = new Set([
  'Paper', 'Live', 'Buy', 'Sell', 'Won', 'Lost', 'Failed', 'Cancel', 'Confirm', 'Save', 'Settled', 'Off', 'Balance', 'Equity',
  'Position', 'Unrealized', 'Distance', 'Imported', 'Renamed', 'Deleted', 'Duplicated',
  'Dashboard', 'Terminal', 'Bot', 'Crypto', 'Strategies', 'Settings', 'Help',
]);
const looksLikeText = (s) => {
  const one = s.replace(/\s+/g, ' ').trim();
  return ALONE.has(one) || PHRASE.test(one) || (LOWER.test(one) && !STYLE.test(one));
};

export default function i18nPlugin({ types: T }, opts = {}) {
  let used;
  let file;

  const call = (fn, key, args) => {
    used.add(fn);
    opts.onMessage?.(key, file);
    return T.callExpression(T.identifier(fn === 't' ? '_t' : '_tx'),
      [T.stringLiteral(key), ...(args.length ? [T.arrayExpression(args)] : [])]);
  };

  /** A string built from literals and values: ["text", expr, ...], or null. */
  const parts = (n) => {
    if (T.isStringLiteral(n)) return [n.value];
    if (T.isTemplateLiteral(n)) {
      return n.quasis.flatMap((q, i) => [q.value.cooked, ...(i < n.expressions.length ? [n.expressions[i]] : [])]);
    }
    if (T.isBinaryExpression(n, { operator: '+' })) {
      const a = parts(n.left);
      const b = parts(n.right);
      if (!a && !b) return null;
      return [...(a ?? [n.left]), ...(b ?? [n.right])];
    }
    return null;
  };

  /** n === 1 ? '' : 's', or ' is' : 's are'. Marked {s0}, because other languages
   *  form their plurals some other way and may leave it out. */
  const isPlural = (n) => T.isConditionalExpression(n) && [n.consequent, n.alternate]
    .every((x) => T.isStringLiteral(x) && /^(e?s|y|ies| is|s are| needs?|go(es)?|it trades|they trade)?$/.test(x.value));
  const slot = (n, i) => (isPlural(n) ? `{s${i}}` : `{${i}}`);

  /** The text a value can be: {busy ? 'Hide' : 'Show'} inside a sentence. */
  const word = (n) => {
    if (T.isConditionalExpression(n) && !isPlural(n)) {
      return T.conditionalExpression(n.test, word(n.consequent), word(n.alternate));
    }
    if (T.isLogicalExpression(n)) return T.logicalExpression(n.operator, n.left, word(n.right));
    return phrase(n, false) ?? n;
  };

  /** t("...") for a string expression, or null when it holds no words. */
  const phrase = (n, strict) => {
    const ps = parts(n);
    if (!ps) return null;
    const args = [];
    let key = '';
    for (const p of ps) {
      if (typeof p === 'string') key += p;
      else { key += slot(p, args.length); args.push(word(p)); }
    }
    const bare = key.replace(/\{s?\d+\}/g, '');
    if (NEVER.has(key) || CODE.test(key) || !HAS_WORD.test(bare) || /^(https?:|\/|\.\S|#)/.test(key.trim())) return null;
    if (strict && !looksLikeText(key.replace(/^\{s?\d+\}/, 'X'))) return null;
    // Sentences are often glued to the one before with a space.
    const [, before, core, after] = /^(\s*)(.*?)(\s*)$/s.exec(key);
    let out = call('t', core, args);
    if (after) out = T.binaryExpression('+', out, T.stringLiteral(after));
    if (before) out = T.binaryExpression('+', T.stringLiteral(before), out);
    return out;
  };

  /** Replace the text an expression can evaluate to: a ? 'x' : 'y', a && 'x'. */
  const shown = (path) => {
    const n = path.node;
    if (path.isConditionalExpression()) { shown(path.get('consequent')); shown(path.get('alternate')); return; }
    if (path.isLogicalExpression()) { shown(path.get('left')); shown(path.get('right')); return; }
    if (path.isTSAsExpression() || path.isTSNonNullExpression() || path.isParenthesizedExpression()) {
      shown(path.get('expression')); return;
    }
    if (path.isBinaryExpression({ operator: '+' }) || path.isTemplateLiteral() || path.isStringLiteral()) {
      const out = phrase(n, false);
      if (out) { path.replaceWith(out); }
    }
  };

  const holdsJsx = (n) => {
    let yes = false;
    T.traverseFast(n, (x) => { if (T.isJSXElement(x) || T.isJSXFragment(x)) yes = true; });
    return yes;
  };

  const nameOf = (el) => (T.isJSXIdentifier(el.openingElement.name) ? el.openingElement.name.name : '');

  /** Children as JSX really renders them: text cleaned, comments dropped. */
  const kids = (el) => T.react.buildChildren({ children: el.children.map((c) => T.cloneNode(c, false)) })
    .map((c) => (T.isStringLiteral(c) ? c.value : c));

  const isInline = (n) => T.isJSXElement(n) && INLINE.has(nameOf(n)) && kids(n).some((c) => typeof c === 'string' && HAS_WORD.test(c))
    && kids(n).every((c) => typeof c === 'string' || isInline(c) || (T.isExpression(c) && !holdsJsx(c)));

  /** Adds children to the sentence; `args` takes the values and the wrappers. */
  const build = (list, args) => list.map((c) => {
    if (typeof c === 'string') return c;
    const i = args.length;
    if (!isInline(c)) { args.push(T.isJSXElement(c) || T.isJSXFragment(c) ? c : word(c)); return slot(c, i); }
    args.push(null);
    const inner = build(kids(c), args);
    const el = T.cloneNode(c, false);
    el.children = [T.jsxExpressionContainer(T.identifier('_c'))];
    args[i] = T.arrowFunctionExpression([T.identifier('_c')], el);
    return `<${i}>${inner}</${i}>`;
  }).join('');

  const asChild = (n) => (typeof n === 'string' ? T.jsxExpressionContainer(T.stringLiteral(n))
    : T.isJSXElement(n) || T.isJSXFragment(n) ? n : T.jsxExpressionContainer(n));

  const element = (path) => {
    let list = kids(path.node);
    if (!list.some((c) => typeof c === 'string' && HAS_WORD.test(c))) return;
    // {' '} and wrapped lines arrive as separate strings.
    list = list.reduce((out, c) => {
      if (typeof c === 'string' && typeof out.at(-1) === 'string') out[out.length - 1] += c; else out.push(c);
      return out;
    }, []);
    // An icon before the text or a block after it is not part of the sentence.
    const outside = (c) => typeof c !== 'string' && !isInline(c) && holdsJsx(c);
    const blank = (c) => typeof c === 'string' && !c.trim();
    let a = 0;
    let b = list.length;
    while (a < b && (outside(list[a]) || blank(list[a]))) a += 1;
    while (b > a && (outside(list[b - 1]) || blank(list[b - 1]))) b -= 1;
    const args = [];
    // The browser shows any run of spaces as one.
    const key = build(list.slice(a, b), args).replace(/\s+/g, ' ');
    if (NEVER.has(key.trim())) return;
    const [, before, core, after] = /^(\s*)(.*?)(\s*)$/s.exec(key);
    const mid = [before, args.length ? call('tx', core, args) : call('t', core, args), after].filter((x) => x !== '');
    path.node.children = [...list.slice(0, a), ...mid, ...list.slice(b)].map(asChild);
  };

  const isShownAttr = (path) => {
    const n = path.node.name;
    return T.isJSXIdentifier(n) && (ATTRS.has(n.name) || JSX_ONLY.has(n.name));
  };

  /** A string whose value is compared, looked up or styled with, not read. */
  const isCode = (path) => !!path.findParent((p) => (
    p.isJSXAttribute() && !isShownAttr(p) && !p.get('value').isJSXExpressionContainer())
    || p.isImportDeclaration() || p.isExportNamedDeclaration({ declaration: null }) || p.isTSType()
    || p.isThrowStatement() || p.isBinaryExpression({ operator: '===' }) || p.isBinaryExpression({ operator: '!==' })
    || p.isSwitchCase({ test: path.node })
    // What an AI is asked, not what the user reads.
    || p.isObjectProperty() && p.node.key.name === 'prompt'
    || (p.isJSXAttribute() && /^(className|style|key|id|data-.*|value|type|role)$/.test(String(p.node.name.name)))
    // The text a call is made ON is still text: [`The ${x} panel failed`].join(' ').
    || ((p.isCallExpression() || p.isOptionalCallExpression()) && !path.findParent((q) => q.parentPath === p && q.key === 'callee') && (/^(cls|require)$/.test(p.node.callee.name ?? '')
      || (/^_tx?$/.test(p.node.callee.name ?? '') && p.node.arguments[0] === path.node)
      || /^(includes|closest|startsWith|endsWith|indexOf|test|match|split|join|getItem|setItem|addEventListener|querySelector)$/
        .test(p.node.callee.property?.name ?? '')
      || p.node.callee.object?.name === 'console')));

  const literal = (path) => {
    if (path.node._i18n || isCode(path)) return;
    // The whole of 'a' + b + 'c', not its pieces.
    if (path.parentPath.isBinaryExpression({ operator: '+' }) || path.parentPath.isTemplateLiteral()
      || path.parentPath.isTaggedTemplateExpression()) {
      if (!path.parentPath.isTemplateLiteral()) return;
    }
    if (path.parentPath.isObjectProperty() && path.key === 'key') return;
    if (path.parentPath.isMemberExpression() || path.parentPath.isJSXAttribute()) return;
    if (isPlural(path.parent)) return;
    const prop = path.findParent((p) => !p.isConditionalExpression() && !p.isLogicalExpression());
    const named = prop?.isObjectProperty() && !prop.node.computed
      && ATTRS.has(prop.node.key.name ?? prop.node.key.value);
    const out = phrase(path.node, !named);
    if (out) path.replaceWith(out);
  };

  return {
    name: 'krypt-i18n',
    visitor: {
      Program: {
        enter(program, state) {
          file = state.filename ?? '';
          used = new Set();
          if (SKIP.test(file) || !/[\\/]src[\\/]/.test(file)) return;
          // Outer elements first: a sentence takes its bold words with it.
          program.traverse({
            JSXElement: element,
            JSXFragment: element,
            JSXAttribute(p) {
              if (!isShownAttr(p)) return;
              const v = p.get('value');
              if (v.isStringLiteral()) {
                const out = phrase(v.node, false);
                if (out) v.replaceWith(T.jsxExpressionContainer(out));
              } else if (v.isJSXExpressionContainer()) shown(v.get('expression'));
            },
            JSXExpressionContainer(p) {
              if (!p.parentPath.isJSXAttribute()) shown(p.get('expression'));
            },
            StringLiteral: literal,
            TemplateLiteral: literal,
            BinaryExpression(p) { if (p.node.operator === '+') literal(p); },
          });
          if (!used.size) return;
          program.unshiftContainer('body', T.importDeclaration(
            [...used].map((n) => T.importSpecifier(T.identifier(`_${n}`), T.identifier(n))),
            T.stringLiteral('@i18n')));
        },
      },
    },
  };
}
