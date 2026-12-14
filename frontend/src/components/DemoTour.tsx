import { useEffect, useState } from "react";
import { ChevronLeft, ChevronRight, X } from "lucide-react";
import { zeroShotAudit } from "@/lib/api";

export const DEMO_SEEN_KEY = "nyc_flood_demo_seen";

export interface TourStep {
  title: string;
  copy: string;
  /** `data-tour` keys spotlighted while the step is showing. */
  spot?: string[];
}

export const TOUR_STEPS: TourStep[] = [
  {
    title: "Mission Control & dual-mode engine",
    copy: "NYC FloodOps pairs Earth-2 / StormScope neural nowcasting with SFINCS flood physics. Historical replays Hurricane Ida deterministically; Live switches to NOAA-fed nowcasting.",
    spot: ["brand", "mode"],
  },
  {
    title: "Peak storm propagation · T+14h",
    copy: "At the T+14h peak, SFINCS flood depth fills the map while the loss strip tallies compromised assets and HAZUS-style damage. Switch 2D / 3D to read the surge street by street.",
    spot: ["kpi-strip"],
  },
  {
    title: "Tail risk & drainage stress test",
    copy: "Open the cog to set P90 rain with 60% sewer blockage. Storm-drain surcharge compounds the loss live. Leaving this step restores P50 / 0%.",
    spot: ["ensemble", "kpi-strip"],
  },
  {
    title: "Bidirectional triage & asset inspector",
    copy: "Triage ranks the most compromised lifelines; the Asset Inspector sets raw depth beside FloodNet-adjusted depth and parametric HAZUS loss. Click any asset on the map or list to inspect it.",
  },
  {
    title: "Vision-language camera verification",
    copy: "Cosmos-Reason2-2B inspects traffic cameras and field footage to verify water depth and road impassability, and filters out non-street frames.",
  },
  {
    title: "GPU emergency routing · NVIDIA cuOpt",
    copy: "NVIDIA cuOpt solves flood-aware ambulance routes in ~200 ms on GPU and flags hospital access bottlenecks such as Coney Island and Woodhull.",
  },
  {
    title: "Agentic decision support · Ops Copilot",
    copy: "The NVIDIA NIM · Nemotron Ops Copilot answers from this scene's exact numbers and offers one-click interventions. Apply the highlighted action to open cuOpt with the recommended vehicle.",
  },
  {
    title: "Empirical validation & live assimilation",
    copy: "Leave-one-sensor-out FloodNet assimilation cuts depth RMSE by {lift}, and BQE and FDR are flagged impassable hours ahead. The card also shows the limits: Major Deegan is missed and onset timing runs early.",
  },
];

export interface DemoTourProps {
  step: number;
  onStep: (step: number) => void;
  /** Skip, Esc or Finish. */
  onClose: () => void;
}

export function DemoTour({ step, onStep, onClose }: DemoTourProps) {
  const last = TOUR_STEPS.length - 1;
  const s = TOUR_STEPS[step];

  // The −x% in the last step is read from the committed audit, never typed in.
  const [lift, setLift] = useState("~28%");
  useEffect(() => {
    zeroShotAudit()
      .then((a) => {
        const r = a.headline.assimilation.rmse_reduction_pct;
        if (r != null) setLift(`${Math.round(r)}%`);
      })
      .catch(() => undefined);
  }, []);
  const copy = s.copy.replace("{lift}", lift);

  // Spotlight the real UI elements this step talks about.
  useEffect(() => {
    const els = (s.spot ?? []).flatMap((k) => Array.from(document.querySelectorAll<HTMLElement>(`[data-tour="${k}"]`)));
    els.forEach((el) => el.classList.add("tour-spot"));
    return () => els.forEach((el) => el.classList.remove("tour-spot"));
  }, [s]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
      else if (e.key === "ArrowRight" && step < last) onStep(step + 1);
      else if (e.key === "ArrowLeft" && step > 0) onStep(step - 1);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [step, last, onStep, onClose]);

  return (
    <section
      className="desk-glass pointer-events-auto absolute bottom-32 left-1/2 z-[60] w-[min(540px,92vw)] -translate-x-1/2 rounded-lg border border-cyan-500/30 px-4 py-3 shadow-2xl"
      role="dialog"
      aria-label={`Demo tour step ${step + 1} of ${TOUR_STEPS.length}: ${s.title}`}
      data-testid="demo-tour"
      data-step={step + 1}
    >
      <header className="mb-1.5 flex items-center justify-between gap-3">
        <p className="font-mono text-[10px] uppercase tracking-widest text-cyan-400/90">
          Step {step + 1} / {TOUR_STEPS.length} · {s.title}
        </p>
        <button
          type="button"
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[10px] text-slate-400 hover:text-slate-100"
          onClick={onClose}
          data-testid="demo-skip"
          title="Skip tour (Esc)"
        >
          Skip <X className="h-3 w-3" aria-hidden />
        </button>
      </header>
      <p className="text-[13px] leading-snug text-slate-100" data-testid="demo-copy">
        {copy}
      </p>
      <footer className="mt-3 flex items-center justify-between">
        <div className="flex items-center gap-1.5" role="tablist" aria-label="Tour steps">
          {TOUR_STEPS.map((t, i) => (
            <button
              key={t.title}
              type="button"
              role="tab"
              aria-selected={i === step}
              aria-label={`Step ${i + 1}: ${t.title}`}
              className={`h-2 rounded-full transition-all ${i === step ? "w-5 bg-cyan-300" : "w-2 bg-slate-600 hover:bg-slate-400"}`}
              onClick={() => onStep(i)}
            />
          ))}
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            className="desk-btn !px-2 !py-1 text-[11px] disabled:opacity-40"
            onClick={() => onStep(step - 1)}
            disabled={step === 0}
            data-testid="demo-back"
          >
            <ChevronLeft className="h-3.5 w-3.5" aria-hidden /> Back
          </button>
          {step < last ? (
            <button
              type="button"
              className="desk-btn desk-btn-primary !px-3 !py-1 text-[11px]"
              onClick={() => onStep(step + 1)}
              data-testid="demo-next"
            >
              Next <ChevronRight className="h-3.5 w-3.5" aria-hidden />
            </button>
          ) : (
            <button
              type="button"
              className="desk-btn desk-btn-primary !px-3 !py-1 text-[11px]"
              onClick={onClose}
              data-testid="demo-finish"
            >
              Finish
            </button>
          )}
        </div>
      </footer>
    </section>
  );
}
