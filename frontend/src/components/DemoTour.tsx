import { useEffect } from "react";
import { ChevronLeft, ChevronRight, X } from "lucide-react";

export const DEMO_SEEN_KEY = "nyc_flood_demo_seen";

export interface TourStep {
  title: string;
  copy: string;
}

export const TOUR_STEPS: TourStep[] = [
  {
    title: "Continental storm physics",
    copy: "3 km neural weather physics tracks convective rain bands across the eastern U.S. before they reach New York City.",
  },
  {
    title: "Street-level flood depth",
    copy: "Zooming into NYC automatically tapers radar opacity to reveal street-level SFINCS flood depth, flooded arterials, and top infrastructure breaches.",
  },
  {
    title: "Infrastructure triage",
    copy: "Triage ranks exposed hospitals, substations, and transit portals with depth-damage loss estimates—click any asset on the map or list to inspect it.",
  },
  {
    title: "GPU emergency dispatch",
    copy: "NVIDIA cuOpt solves flood-aware emergency routes in ~200 ms on GPU, dynamically rerouting around submerged arterials and flagging single-access bottlenecks.",
  },
  {
    title: "Vision-language street verification",
    copy: "Cosmos-Reason2-2B inspects live traffic cameras and field footage to verify water depth and road impassability in real time.",
  },
  {
    title: "Verification & live nowcasting",
    copy: "Every forecast is benchmarked against FloodNet sensors, NOAA tide gauges, and 311 reports—and switches instantaneously to Live NOAA GOES-19/MRMS nowcasting. Ask the NVIDIA NIM Ops Copilot what to do next and apply its fix in one click.",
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
        {s.copy}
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
