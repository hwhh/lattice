"use client";

import { useState } from "react";

import { Section } from "@/components/settings/section";
import { Button } from "@/components/ui/button";
import {
  useExecutors,
  useModels,
  useModelsSaving,
  useSession,
  useSetExecutor,
  useSetModelTier,
  type Difficulty,
  type ExecutorConfig,
  type ExecutorProvider,
  type ModelTier,
} from "@/lib/api";

const TIERS: Record<Difficulty, { label: string; note: string }> = {
  low: { label: "Low", note: "Questions, small fixes, quick checks" },
  medium: { label: "Medium", note: "Most changes" },
  high: { label: "High", note: "Planning, big or risky changes" },
  xhigh: { label: "X-high", note: "Complex changes spanning systems" },
  max: { label: "Max", note: "The hardest reasoning problems" },
};
const MODELS: Record<string, string> = {
  opus: "Opus",
  "claude-opus-5-5": "Opus 5.5",
  sonnet: "Sonnet",
  fable: "Fable",
  haiku: "Haiku",
  "gpt-6.1-terra": "GPT-6.1 Terra",
  "gpt-6.1-sol": "GPT-6.1 Sol",
  "gpt-6.2-sol": "GPT-6.2 Sol",
  "gpt-6.2-astra": "GPT-6.2 Astra",
  "gemini-4-neon-low": "Gemini 4 Neon (low)",
  "gemini-4-neon-medium": "Gemini 4 Neon (medium)",
  "gemini-4-neon-high": "Gemini 4 Neon (high)",
  "gemini-4-neon-xhigh": "Gemini 4 Neon (xhigh)",
  "gpt-6-astra": "GPT-6 Astra",
  "gemini-flash": "Gemini Flash",
  "gemini-pro": "Gemini Pro",
  "gemini-ultra": "Gemini Ultra",
  "qwen3-coder-next": "Qwen3 Coder Next",
  "qwen3-coder:30b": "Qwen3 Coder 30B",
  "qwen3.8:27b": "Qwen3.8 27B",
  "deepseek-r1:32b": "DeepSeek-R1 32B",
};
const PROVIDER_LABELS: Record<ExecutorProvider, string> = {
  claude: "Claude (Anthropic)",
  codex: "Codex (OpenAI)",
  antigravity: "Antigravity (Google)",
  ollama: "Ollama (Local)",
};
const EFFORTS: Record<string, string> = { low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max" };
const HINT = "The router picks across active executors by difficulty, family diversity (for critics and verifiers) and live quota.";
const SELECT = "h-10 w-full rounded-xl border bg-background px-3 text-sm disabled:opacity-60";

export function ModelsSection() {
  const session = useSession(true);
  const models = useModels(true);
  const executors = useExecutors(true);
  const owner = session.data?.role === "owner";
  const [selected, setSelected] = useState<ExecutorProvider>("claude");
  const activeExecutor = executors.data?.executors.find((item) => item.provider === selected);
  return (
    <Section title="Models" hint={HINT}>
      {models.isError ? (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn’t load models. <Button variant="outline" size="sm" disabled={models.isFetching} onClick={() => models.refetch()}>Retry</Button>
        </p>
      ) : !models.data ? <p role="status" className="text-sm text-muted-foreground">Loading models…</p> : (
        <>
          {session.data && !owner && <p className="text-sm text-muted-foreground">Only the owner changes models.</p>}
          {executors.data && (
            <div className="flex flex-wrap gap-2 pb-2">
              {executors.data.executors.map((item) => (
                <Button
                  key={item.provider}
                  type="button"
                  size="sm"
                  variant={selected === item.provider ? "default" : "outline"}
                  onClick={() => setSelected(item.provider)}
                >
                  {PROVIDER_LABELS[item.provider]} {!item.enabled && "(Paused)"}
                </Button>
              ))}
            </div>
          )}
          {!activeExecutor || activeExecutor.provider === "claude" ? (
            <>
              {activeExecutor && (
                <div className="flex items-center justify-between rounded-xl border px-4 py-3">
                  <div className="flex flex-col gap-0.5">
                    <span className="text-sm font-medium">{PROVIDER_LABELS.claude}</span>
                    <span className="text-xs text-muted-foreground">Family: {activeExecutor.family}</span>
                  </div>
                  <ExecutorToggle executor={activeExecutor} editable={owner} />
                </div>
              )}
              <ul className="flex flex-col">
                {models.data.tiers.map((tier) => (
                  <Tier key={tier.difficulty} tier={tier} aliases={models.data.aliases} efforts={models.data.efforts} editable={owner} />
                ))}
              </ul>
            </>
          ) : (
            <ExecutorPanel executor={activeExecutor} efforts={executors.data?.efforts ?? models.data.efforts} editable={owner} />
          )}
          <p className="text-[13px] text-muted-foreground">Critics and verifiers automatically prefer a different model family than the writer. Changes apply to the next session.</p>
        </>
      )}
    </Section>
  );
}

function ExecutorToggle({ executor, editable }: { executor: ExecutorConfig; editable: boolean }) {
  const patch = useSetExecutor();
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      disabled={!editable || patch.isPending}
      onClick={() => patch.mutate({ provider: executor.provider, enabled: !executor.enabled })}
    >
      {executor.enabled ? "Disable executor" : "Enable executor"}
    </Button>
  );
}

function ExecutorPanel({ executor, efforts, editable }: { executor: Exclude<ExecutorConfig, { provider: "claude" }>; efforts: string[]; editable: boolean }) {
  const patch = useSetExecutor();
  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center justify-between rounded-xl border px-4 py-3">
        <div className="flex flex-col gap-0.5">
          <span className="text-sm font-medium">{PROVIDER_LABELS[executor.provider]}</span>
          <span className="text-xs text-muted-foreground">Family: {executor.family}</span>
        </div>
        <ExecutorToggle executor={executor} editable={editable} />
      </div>
      <ul className="flex flex-col">
        {executor.tiers.map((tier) => {
          const { label, note } = TIERS[tier.difficulty];
          const options = executor.models.includes(tier.model) ? executor.models : [...executor.models, tier.model];
          return (
            <li key={tier.difficulty} className="flex flex-col gap-3 border-b py-5">
              <div className="flex flex-col gap-0.5">
                <span className="text-[15px] font-semibold">{label}</span>
                <span className="text-[13px] text-muted-foreground">{note}</span>
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                <label className="flex flex-col gap-1.5 text-[13px] text-muted-foreground">
                  Model
                  <select
                    className={SELECT}
                    disabled={!editable || patch.isPending}
                    value={tier.model}
                    onChange={(e) => patch.mutate({ provider: executor.provider, difficulty: tier.difficulty, model: e.target.value, effort: tier.effort })}
                  >
                    {options.map((m) => <option key={m} value={m}>{MODELS[m] ?? m}</option>)}
                  </select>
                </label>
                <label className="flex flex-col gap-1.5 text-[13px] text-muted-foreground">
                  Thinking
                  <select
                    className={SELECT}
                    disabled={!editable || patch.isPending}
                    value={tier.effort}
                    onChange={(e) => patch.mutate({ provider: executor.provider, difficulty: tier.difficulty, model: tier.model, effort: e.target.value })}
                  >
                    {efforts.map((eff) => <option key={eff} value={eff}>{EFFORTS[eff] ?? eff}</option>)}
                  </select>
                </label>
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function Tier({ tier, aliases, efforts, editable }: { tier: ModelTier; aliases: string[]; efforts: string[]; editable: boolean }) {
  const set = useSetModelTier();
  const saving = useModelsSaving();
  // A damaged tier has no value to send with the one the owner picks, so the first pick waits here for the second.
  const [draft, setDraft] = useState<Partial<ModelTier>>({});
  const { label, note } = TIERS[tier.difficulty];
  const disabled = !editable || saving;
  const change = (patch: Partial<ModelTier>) => {
    if (disabled) return;
    const next = { ...tier, ...draft, ...patch };
    if (next.model === null || next.effort === null) return setDraft({ ...draft, ...patch });
    setDraft({});
    set.mutate({ difficulty: next.difficulty, model: next.model, effort: next.effort });
  };
  // While a write is in flight the row shows the choice; if it fails the cache is untouched, so the row shows the server's value again (the refusal is a toast).
  const shown = set.isPending ? set.variables : { ...tier, ...draft };
  const models = shown.model === null || aliases.includes(shown.model) ? aliases : [...aliases, shown.model];
  const damaged = tier.model === null || tier.effort === null;
  return (
    <li className="flex flex-col gap-3 border-b py-5">
      <div className="flex flex-col gap-0.5">
        <span className="text-[15px] font-semibold">{label}</span>
        <span className="text-[13px] text-muted-foreground">{note}</span>
        {damaged && <span className="text-[13px] text-muted-foreground">Pick a model and thinking level to fix this level.</span>}
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="flex flex-col gap-1.5 text-[13px] text-muted-foreground">
          Model
          <select className={SELECT} disabled={disabled} value={shown.model ?? ""} onChange={(e) => change({ model: e.target.value })}>
            {shown.model === null && <option value="" disabled>Choose…</option>}
            {models.map((model) => <option key={model} value={model}>{MODELS[model] ?? model}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-1.5 text-[13px] text-muted-foreground">
          Thinking
          <select className={SELECT} disabled={disabled} value={shown.effort ?? ""} onChange={(e) => change({ effort: e.target.value })}>
            {shown.effort === null && <option value="" disabled>Choose…</option>}
            {efforts.map((effort) => <option key={effort} value={effort}>{EFFORTS[effort] ?? effort}</option>)}
          </select>
        </label>
      </div>
    </li>
  );
}
