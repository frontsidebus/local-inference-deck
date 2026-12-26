/* A catalogue as section 7.3 prints it, with one model of every kind the pickers must tell apart, and the
   version 2 parts: health, slots and capabilities per model, the chain of a task, teams, files. */
const up = () => ({ state: "up", retry_in_s: null, hold: null });

export const catalogue = () => ({
  models: [
    { id: "frontier/claude-fable-5-2", label: "Claude Fable 5.2", route: "frontier", provider: "anthropic", roles: ["single", "orchestrator", "worker"], available: true, reason: null, price: { input_per_mtok: 8.0, output_per_mtok: 40.0 }, capabilities: ["tools", "reasoning", "json"], slots: 3, health: up() },
    { id: "frontier/unpriced", label: "Unpriced", route: "frontier", provider: "other", roles: ["single", "orchestrator"], available: false, reason: "no_price", price: null, capabilities: ["tools"], slots: 3, health: up() },
    { id: "coder", label: "coder (local)", route: "local", provider: "llamacpp", roles: ["single", "worker"], available: true, reason: null, price: null, capabilities: ["tools", "reasoning", "local"], slots: 1, health: up() },
    { id: "coder-fast", label: "coder-fast (local)", route: "local", provider: "llamacpp", roles: ["single", "worker"], available: true, reason: null, price: null, capabilities: ["tools", "local"], slots: 1, health: up() },
  ],
  orchestrator: { default: "frontier/claude-fable-5-2", allow_local: false, swarm_local_root: true },
  tasks: [
    { type: "research", model: "coder-fast", description: "look things up", models: ["coder-fast", "coder"], effective: "coder-fast", needs: ["tools"], spread: true, tools_group: "open_world", local_root_only: false },
    { type: "logs", model: "coder", description: "read telemetry", models: ["coder"], effective: "coder", needs: ["tools"], spread: false, tools_group: "sensitive", local_root_only: true },
    { type: "review", model: "coder", description: "review a text", models: ["coder"], effective: "coder", needs: [], spread: false, tools_group: null, local_root_only: false },
  ],
  swarms: [
    { name: "review-panel", origin: "index", description: "Three reviewers read the same text and vote.", pattern: "panel", rounds: 1, runs_max: 3, runs_at_once: 1,
      members: [{ name: "reviewer", role: "review", count: 3, model: "coder" }],
      takes_rounds: false, needs_items: false, local_root_only: false, available: true, reason: null },
  ],
  files: { enabled: true, upload_chars: 400000, upload_bytes: 1048576, per_turn: 8, per_conversation: 50, extensions: [".md", ".txt", ".json", ".csv", ".log"], default_class: "external" },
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
  limits: { turn_cost_usd: 1.0, user_daily_cost_usd: 5.0, user_spent_today_usd: 0.41, steps: 12, turn_wall_s: 900,
            worker_steps: 12, delegations: 8, workers_parallel: 4, swarm_rounds: 2, team_goal_chars: 4000, teams_per_user: 20 },
});

/* The same catalogue while `id` is off: held by an admin (kind "down" or "probe") or, with kind null, down
   because it does not answer. The tasks that would start on it say what a worker gets instead. */
export function catalogueWithOff(id = "coder-fast", kind = "down", instead = "coder") {
  const cat = catalogue();
  for (const m of cat.models) {
    if (m.id !== id) continue;
    m.available = false;
    m.reason = "down";
    m.health = { state: "down", retry_in_s: kind ? null : 240, hold: kind };
  }
  for (const t of cat.tasks) if (t.model === id) t.effective = instead;
  return cat;
}
