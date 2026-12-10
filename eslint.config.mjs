// ESLint (flat config, core rules only: no plugins to install). tests/test_static.py runs it when eslint is on PATH.
const rules = Object.fromEntries([
  "no-undef", "no-unused-vars", "no-dupe-keys", "no-dupe-args", "no-duplicate-case", "no-dupe-else-if", "no-unreachable",
  "no-redeclare", "no-const-assign", "no-func-assign", "no-import-assign", "no-global-assign", "no-shadow-restricted-names",
  "no-self-assign", "no-self-compare", "no-cond-assign", "no-constant-condition", "no-constant-binary-expression",
  "no-unsafe-negation", "no-unsafe-finally", "no-unsafe-optional-chaining", "no-compare-neg-zero", "use-isnan",
  "valid-typeof", "no-sparse-arrays", "no-empty", "no-fallthrough", "no-loss-of-precision", "getter-return",
  "no-setter-return", "no-async-promise-executor", "no-unmodified-loop-condition", "no-template-curly-in-string",
  "array-callback-return", "no-useless-assignment", "no-delete-var", "no-with",
].map((r) => [r, "error"]));
const ro = (names) => Object.fromEntries(names.map((n) => [n, "readonly"]));
const browser = ro(["window", "document", "fetch", "URLSearchParams", "URL", "setTimeout", "clearTimeout",
  "setInterval", "clearInterval", "alert", "confirm", "innerWidth", "innerHeight", "console", "location", "navigator"]);
const node = ro(["require", "module", "process", "console", "__dirname", "__filename", "setTimeout", "clearTimeout",
  "setInterval", "clearInterval", "URL", "URLSearchParams", "globalThis", "Buffer"]);
export default [
  { files: ["app.js"], languageOptions: { ecmaVersion: 2022, sourceType: "script", globals: browser }, rules },
  { files: ["tests/**/*.js"], languageOptions: { ecmaVersion: 2022, sourceType: "commonjs", globals: node }, rules },
];
