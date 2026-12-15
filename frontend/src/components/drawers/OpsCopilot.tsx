import { useCallback, useEffect, useRef, useState } from "react";
import { Activity, Archive, Loader2, Route, Send, ShieldAlert, SlidersHorizontal, X, Zap } from "lucide-react";
import { agentQuery } from "@/lib/api";
import type { AgentAction, AgentQueryBody, AgentResponse, EventMode } from "@/lib/types";

export interface CopilotMessage {
  id: number;
  role: "user" | "assistant";
  text: string;
  response?: AgentResponse;
  error?: boolean;
  applied: string[];
}

/** Chat history lives in App, so closing the drawer (or the tour moving on) never loses the conversation. */
export function useCopilotChat() {
  const [messages, setMessages] = useState<CopilotMessage[]>([]);
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);

  const ask = useCallback(async (message: string, params: Omit<AgentQueryBody, "message">) => {
    const text = message.trim();
    if (!text) return;
    setMessages((m) => [...m, { id: ++seq.current, role: "user", text, applied: [] }]);
    setBusy(true);
    try {
      const response = await agentQuery({ message: text, ...params });
      setMessages((m) => [...m, { id: ++seq.current, role: "assistant", text: response.answer, response, applied: [] }]);
    } catch (e) {
      const why = e instanceof Error ? e.message : String(e);
      setMessages((m) => [...m, { id: ++seq.current, role: "assistant", text: `Copilot request failed: ${why}`, error: true, applied: [] }]);
    } finally {
      setBusy(false);
    }
  }, []);

  const markApplied = useCallback((messageId: number, actionId: string) => {
    setMessages((m) => m.map((x) => (x.id === messageId ? { ...x, applied: [...x.applied, actionId] } : x)));
  }, []);

  return { messages, busy, ask, markApplied };
}
export type CopilotChat = ReturnType<typeof useCopilotChat>;

const ACTION_ICON: Record<AgentAction["type"], typeof Route> = {
  select_asset: ShieldAlert,
  open_dispatch: Route,
  set_scenario: SlidersHorizontal,
  open_cosmos: Activity,
  open_validation: Archive,
};

export function suggestedPrompts(mode: EventMode, hasSelection: boolean): string[] {
  const base =
    mode === "live"
      ? [
          "Summarize peak loss & top breaches",
          "Which hospitals lose ambulance access?",
          "What interventions reduce risk right now?",
          "Compare P50 vs P90 exposure",
        ]
      : [
          "Which hospitals lose ambulance access?",
          "Summarize peak loss & top breaches",
          "What interventions reduce risk right now?",
          "Compare P50 vs P90 exposure",
        ];
  // With an asset selected, its own question replaces the generic summary (the other three stay).
  return hasSelection ? ["Tell me about this asset", ...base.filter((p) => !p.startsWith("Summarize"))] : base;
}

export interface OpsCopilotProps {
  chat: CopilotChat;
  eventMode: EventMode;
  eventId: string;
  quantile: string;
  sewer: number;
  /** Timeline frame (10-minute step). */
  step: number;
  /** "Ida · T+14h · P50 · Sewer 0%" style pill for the live scene on screen. */
  contextLabel: string;
  selectedAssetId: string | null;
  onApply: (action: AgentAction) => void;
  onClose: () => void;
  /** Demo tour: ask this once (skipped if it was already asked) and spotlight the first recommended action. */
  autoPrompt?: string | null;
}

export function OpsCopilot({
  chat,
  eventMode,
  eventId,
  quantile,
  sewer,
  step,
  contextLabel,
  selectedAssetId,
  onApply,
  onClose,
  autoPrompt = null,
}: OpsCopilotProps) {
  const [draft, setDraft] = useState("");
  const endRef = useRef<HTMLDivElement>(null);
  const { messages, busy, ask, markApplied } = chat;

  const send = useCallback(
    (text: string) => {
      void ask(text, {
        mode: eventMode,
        event_id: eventMode === "live" ? "live" : eventId,
        quantile,
        sewer_blockage: sewer,
        step_idx: step,
        selected_asset_id: selectedAssetId,
      });
    },
    [ask, eventMode, eventId, quantile, sewer, step, selectedAssetId],
  );

  useEffect(() => {
    if (!autoPrompt || busy) return;
    if (messages.some((m) => m.role === "user" && m.text === autoPrompt)) return;
    send(autoPrompt);
  }, [autoPrompt, busy, messages, send]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "end" });
  }, [messages.length, busy]);

  // Tour: the answer to the auto question gets its first action spotlighted and scrolled into view.
  const spotId = autoPrompt
    ? [...messages].reverse().find((m) => m.role === "assistant" && m.response?.recommended_actions.length)?.id
    : undefined;
  const spotRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (spotId != null) spotRef.current?.scrollIntoView({ block: "center" });
  }, [spotId]);

  return (
    <aside className="desk-drawer left-3 top-16 !max-h-[min(74vh,600px)]" data-testid="ops-copilot" aria-label="Ops Copilot">
      <header className="border-b border-slate-700/60 px-3 py-2.5">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <p className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-widest" style={{ color: "#76B900" }}>
              <span className="h-1.5 w-1.5 rounded-full" style={{ background: "#76B900" }} aria-hidden />
              NVIDIA NIM · Nemotron Ops Copilot
            </p>
            <h2 className="mt-0.5 text-sm font-semibold text-slate-100">Ops Copilot</h2>
          </div>
          <button type="button" className="desk-btn !p-1.5" onClick={onClose} aria-label="Close Ops Copilot">
            <X className="h-4 w-4" aria-hidden />
          </button>
        </div>
        <p
          className="mt-1.5 inline-block rounded border border-slate-600/70 bg-slate-900/60 px-2 py-0.5 font-mono text-[10px] text-slate-300"
          data-testid="copilot-context"
          title="The scene every answer is grounded in"
        >
          {contextLabel}
        </p>
      </header>

      <div className="flex-1 space-y-3 overflow-y-auto p-3 text-xs" data-testid="copilot-log">
        {messages.length === 0 ? (
          <p className="text-slate-400">
            Ask about the scene on screen. Answers cite the exact depths, HAZUS losses, cuOpt reachability and Validate metrics
            of this timeline step, and each recommendation can be applied with one click.
          </p>
        ) : null}

        {messages.map((m) =>
          m.role === "user" ? (
            <p key={m.id} className="ml-8 rounded-lg bg-cyan-900/30 px-2.5 py-1.5 text-slate-100">
              {m.text}
            </p>
          ) : (
            <article
              key={m.id}
              className={`rounded-lg border px-2.5 py-2 ${m.error ? "border-red-500/40 bg-red-950/30" : "border-slate-700/70 bg-slate-900/50"}`}
              data-testid="copilot-answer"
            >
              <p className="text-[13px] font-medium leading-snug text-slate-50">{m.text}</p>
              {m.response ? (
                <>
                  <ul className="mt-1.5 space-y-1 text-slate-300">
                    {m.response.takeaways.map((t, i) => (
                      <li key={i} className="flex gap-1.5 leading-snug">
                        <span className="mt-1.5 h-1 w-1 shrink-0 rounded-full bg-slate-500" aria-hidden />
                        <span>{t}</span>
                      </li>
                    ))}
                  </ul>
                  {m.response.recommended_actions.length ? (
                    <div className="mt-2 flex flex-col gap-1.5" data-testid="copilot-actions">
                      {m.response.recommended_actions.map((a, ai) => {
                        const Icon = ACTION_ICON[a.type] ?? Zap;
                        const done = m.applied.includes(a.id);
                        return (
                          <button
                            key={a.id}
                            type="button"
                            className={`desk-btn !justify-between !px-2 !py-1.5 text-left text-[11px] ${spotId === m.id && ai === 0 ? "tour-spot" : ""}`}
                            ref={spotId === m.id && ai === 0 ? spotRef : undefined}
                            data-testid={`copilot-action-${a.type}`}
                            onClick={() => {
                              onApply(a);
                              markApplied(m.id, a.id);
                            }}
                          >
                            <span className="flex min-w-0 items-center gap-1.5">
                              <Icon className="h-3.5 w-3.5 shrink-0" aria-hidden />
                              <span className="truncate">{a.label}</span>
                            </span>
                            <span className="shrink-0 font-mono text-[10px] uppercase" style={{ color: done ? "#9ca3af" : "#76B900" }}>
                              {done ? "Applied ✓" : "Apply"}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  ) : null}
                  {m.response.citations.length ? (
                    <details className="mt-2 text-[10px] text-slate-400">
                      <summary className="cursor-pointer select-none">Grounding · {m.response.citations.length} source(s)</summary>
                      <ul className="mt-1 space-y-1">
                        {m.response.citations.map((c) => (
                          <li key={c.id} className="leading-snug">
                            <span className="text-slate-300">{c.label}:</span> {c.value}{" "}
                            <span className="font-mono text-slate-500">[{c.source}]</span>
                          </li>
                        ))}
                      </ul>
                    </details>
                  ) : null}
                  <p className="mt-1.5 font-mono text-[9px] text-slate-500">
                    {m.response.context.scenario_label} · {m.response.engine} · {m.response.latency_ms} ms
                    {m.response.engine_note ? ` · ${m.response.engine_note}` : ""}
                  </p>
                </>
              ) : null}
            </article>
          ),
        )}
        {busy ? (
          <p className="flex items-center gap-2 text-slate-400" data-testid="copilot-busy">
            <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden /> Reading the scene…
          </p>
        ) : null}
        <div ref={endRef} />
      </div>

      <footer className="border-t border-slate-700/60 p-2.5">
        <div className="mb-2 flex flex-wrap gap-1.5" data-testid="copilot-chips">
          {suggestedPrompts(eventMode, selectedAssetId != null).map((p) => (
            <button
              key={p}
              type="button"
              className="rounded-full border border-slate-600/70 bg-slate-900/60 px-2 py-0.5 text-[10px] text-slate-200 hover:border-[#76B900] hover:text-white disabled:opacity-50"
              disabled={busy}
              onClick={() => send(p)}
            >
              {p}
            </button>
          ))}
        </div>
        <form
          className="flex gap-1.5"
          onSubmit={(e) => {
            e.preventDefault();
            if (!draft.trim() || busy) return;
            send(draft);
            setDraft("");
          }}
        >
          <input
            className="min-w-0 flex-1 rounded border border-slate-600/70 bg-slate-950/70 px-2 py-1.5 text-xs text-slate-100 placeholder:text-slate-500 focus:border-[#76B900] focus:outline-none"
            placeholder="Ask about this scene…"
            value={draft}
            maxLength={1000}
            onChange={(e) => setDraft(e.target.value)}
            data-testid="copilot-input"
          />
          <button type="submit" className="desk-btn !px-2.5" disabled={busy || !draft.trim()} aria-label="Send">
            <Send className="h-3.5 w-3.5" aria-hidden />
          </button>
        </form>
      </footer>
    </aside>
  );
}
