/* A catalogue as section 7.3 prints it, with one model of every kind the pickers must tell apart. */
export const catalogue = () => ({
  models: [
    { id: "frontier/claude-fable-5-2", label: "Claude Fable 5.2", route: "frontier", provider: "anthropic", roles: ["single", "orchestrator", "worker"], available: true, reason: null, price: { input_per_mtok: 8.0, output_per_mtok: 40.0 } },
    { id: "frontier/unpriced", label: "Unpriced", route: "frontier", provider: "other", roles: ["single", "orchestrator"], available: false, reason: "no_price", price: null },
    { id: "coder", label: "coder (local)", route: "local", provider: "llamacpp", roles: ["single", "worker"], available: true, reason: null, price: null },
    { id: "coder-fast", label: "coder-fast (local)", route: "local", provider: "llamacpp", roles: ["single", "worker"], available: true, reason: null, price: null },
  ],
  orchestrator: { default: "frontier/claude-fable-5-2", allow_local: false },
  tasks: [{ type: "research", model: "coder-fast", description: "look things up" }, { type: "logs", model: "coder", description: "read telemetry" }],
  defaults: { mode: "single", model: "coder" },
  tools: {
    web: { provider: "searxng", fetch: true },
    servers: [
      { slug: "traces", name: "Traces", kind: "builtin", state: "ok", tools: 8, detail: null },
      { slug: "docs", name: "Docs search", kind: "onboarded", state: "ok", tools: 1, detail: null },
      { slug: "wiki", name: "Wiki", kind: "onboarded", state: "down", tools: 2, detail: "not reachable" },
    ],
  },
  budget: { spend_usd: 1.23, soft_usd: 25.0, known: true },
  limits: { turn_cost_usd: 1.0, user_daily_cost_usd: 5.0, user_spent_today_usd: 0.41, steps: 12, turn_wall_s: 900 },
});
