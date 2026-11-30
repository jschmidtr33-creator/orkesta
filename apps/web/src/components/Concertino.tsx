import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowRight, Check, Copy, FileText, Music2, Phone, Send, ThumbsDown, X } from "lucide-react";
import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../lib/api";
import { Alert, Badge, Button, cx } from "./ui";

/** Contexto de la consulta: la cuenta, la respuesta o la campaña desde donde se abre. */
export type AskContext = {
  label?: string;
  mode?: string;
  question?: string;
  contact_id?: string;
  deal_id?: string;
  recipient_id?: string;
  campaign_id?: string;
  autoAsk?: boolean;
  prompt?: string;
};

type Option = { code: string; name: string; why: string; text: string; record: string | null };
type Advice = {
  case_id: string | null;
  topic: string;
  topic_label: string;
  objection: string | null;
  objection_label: string | null;
  summary: string;
  options: Option[];
  tips: string[];
  sections: { title: string; items: string[] }[];
  next_step: string;
  missing: string[];
  sources: string[];
  suggestions?: string[];
  interview?: Interview | null;
  practice?: { code: string; label: string; line: string; done?: boolean } | null;
  score?: { total: number; average: number; count: number; criteria: { code: string; name: string; points: number; max: number; tip: string }[] } | null;
  deals?: DealCard[];
  understood_as?: string;
  actions?: { kind: "campana"; label: string; name: string; steps: { subject: string; body: string; delay_days: number }[] }[];
};
type DealCard = {
  id: string;
  rank: number;
  title: string;
  amount: string;
  stage: string;
  closes_in: string;
  signal: { label: string; tone: "ok" | "warn" | "bad" | "info" };
  advice: string;
  proposal_id: string | null;
  phone: string | null;
};
type Info = {
  topics: { code: string; label: string }[];
  objections: { code: string; label: string }[];
  plan: { full: boolean; topics: string[] };
  user_name?: string;
  welcome?: string;
  starters?: string[];
  interview?: Interview | null;
};
type Interview = { kind: string; question: string; step: number; total: number; required: boolean };
type Turn = { id: number; question: string; advice?: Advice; error?: string };

const QUICK: { label: string; mode?: string; question?: string; needs?: keyof AskContext }[] = [
  { label: "¿Cómo le hablo?", mode: "perfil", needs: "contact_id" },
  { label: "¿Qué hago con esta cuenta?", mode: "cuenta", needs: "deal_id" },
  { label: "Revisar mi campaña", mode: "campana" },
  { label: "Preparar una reunión", mode: "reunion" },
  { label: "¿A qué sector apunto?", mode: "estrategia" },
];
const QUIET_TOPICS = new Set(["charla", "general", "producto"]);

const Ctx = createContext<{ open: (c?: AskContext) => void }>({ open: () => undefined });

export function useConcertino() {
  return useContext(Ctx);
}

/** Concertino: el asesor de ventas de ORKESTA. Solo responde cuando se le pide. */
export function ConcertinoProvider({ children }: { children: ReactNode }) {
  const [context, setContext] = useState<AskContext | null>(null);
  return (
    <Ctx.Provider value={{ open: (c) => setContext({ ...(c ?? {}) }) }}>
      {children}
      <button
        type="button"
        onClick={() => setContext({})}
        className="ork-focus ork-gradient fixed bottom-4 right-4 z-30 grid size-12 place-items-center rounded-full text-white shadow-[0_10px_28px_rgb(37_99_235/0.35)] transition-transform hover:scale-105 print:hidden"
        aria-label="Abrir Concertino, tu asesor de ventas"
        title="Concertino"
      >
        <Music2 className="size-5" aria-hidden />
      </button>
      {context && createPortal(<Panel key={JSON.stringify(context)} initial={context} onClose={() => setContext(null)} />, document.body)}
    </Ctx.Provider>
  );
}

/** Botón para pedirle ayuda a Concertino desde una cuenta, una respuesta o una campaña. */
export function AskConcertino({ children = "Pregúntale a Concertino", size = "sm", ...context }: AskContext & { children?: ReactNode; size?: "sm" | "md" }) {
  const { open } = useConcertino();
  return (
    <Button size={size} variant="secondary" icon={<Music2 className="size-3.5" aria-hidden />} onClick={() => open(context)}>
      {children}
    </Button>
  );
}

let counter = 0;
/** Sugerencias: en el celular, una fila que se desliza hacia el lado; en pantallas grandes, varias filas. */
const ROW = "-mx-1 mt-3 flex gap-2 overflow-x-auto px-1 pb-1 [scrollbar-width:none] sm:flex-wrap sm:overflow-visible";
const CHIP = "ork-focus shrink-0 whitespace-nowrap sm:whitespace-normal rounded-full border border-ork-line bg-ork-card px-3 py-1.5 text-[12.5px] font-semibold text-ork-graphite hover:border-ork-blue/40 hover:text-ork-blue";

function InterviewBar({ step }: { step: Interview }) {
  return (
    <div className="mt-3">
      <div className="h-1.5 overflow-hidden rounded-full bg-ork-ink/5">
        <div className="ork-gradient h-full rounded-full" style={{ width: `${Math.round(((step.step - 1) / step.total) * 100)}%` }} />
      </div>
      <p className="mt-1 text-[11.5px] text-ork-mist">
        Aprendiendo lo que vendes · {step.step - 1} de {step.total} · respóndeme aquí abajo
      </p>
    </div>
  );
}

function Panel({ initial, onClose }: { initial: AskContext; onClose: () => void }) {
  const info = useQuery({ queryKey: ["concertino-info"], queryFn: () => api<Info>("/api/concertino/info"), staleTime: 300_000 });
  const [turns, setTurns] = useState<Turn[]>([]);
  const [text, setText] = useState(initial.question ?? "");
  const [trato, setTrato] = useState<"auto" | "tu" | "usted">("auto");
  // Pregunta del producto que Concertino está haciendo (la respuesta se guarda en su memoria).
  const [answering, setAnswering] = useState<string | null | undefined>(undefined);
  const pendingKind = answering === undefined ? info.data?.interview?.kind ?? null : answering;
  // Objeción del entrenamiento en juego («fin:» si ya se calificó y solo cuentan los botones).
  const [practicing, setPracticing] = useState<string | null>(null);
  const ask = useMutation({
    mutationFn: (v: { question: string; mode?: string; answering?: string | null; practicing?: string | null }) =>
      api<Advice>("/api/concertino/ask", {
        method: "POST",
        json: {
          question: v.question,
          mode: v.mode,
          answering: v.answering ?? undefined,
          practicing: v.practicing ?? undefined,
          trato,
          contact_id: initial.contact_id,
          deal_id: initial.deal_id,
          recipient_id: initial.recipient_id,
          campaign_id: initial.campaign_id,
          // Lo conversado hasta ahora: para saludar una sola vez y seguir el hilo.
          history: turns
            .filter((x) => x.advice)
            .slice(-6)
            .map((x) => ({ question: x.question.slice(0, 1000), topic: x.advice?.topic })),
        },
      }),
  });
  const input = useRef<HTMLTextAreaElement>(null);
  // El cuadro empieza en una línea y crece con lo que se escribe (hasta 5 líneas).
  const grow = (el: HTMLTextAreaElement) => {
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 128)}px`;
  };
  const send = (question: string, mode?: string, label?: string) => {
    const id = ++counter;
    setTurns((t) => [...t, { id, question: label ?? question }]);
    setText("");
    if (input.current) input.current.style.height = "";
    ask.mutate(
      { question, mode, answering: mode ? null : pendingKind, practicing: mode ? null : practicing },
      {
        onSuccess: (advice) => {
          setAnswering(advice.interview?.kind ?? null);
          setPracticing(advice.practice ? (advice.practice.done ? `fin:${advice.practice.code}` : advice.practice.code) : null);
          setTurns((t) => t.map((x) => (x.id === id ? { ...x, advice } : x)));
        },
        onError: (e) => setTurns((t) => t.map((x) => (x.id === id ? { ...x, error: e.message } : x))),
      },
    );
  };
  const started = useRef(false);
  useEffect(() => {
    if (started.current || !initial.autoAsk) return;
    started.current = true;
    send(initial.question ?? "", initial.mode, initial.prompt || initial.question || initial.label);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  // Acompaña la conversación hacia abajo mientras Concertino escribe.
  const scroller = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const box = scroller.current;
    const inner = box?.firstElementChild;
    if (!box || !inner || typeof ResizeObserver === "undefined") return;
    const follow = new ResizeObserver(() => {
      box.scrollTop = box.scrollHeight;
    });
    follow.observe(inner);
    return () => follow.disconnect();
  }, []);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  const quick = QUICK.filter((q) => !q.needs || initial[q.needs]);
  return (
    <div className="fixed inset-0 z-[60] print:hidden" role="dialog" aria-modal="true" aria-label="Concertino">
      <div className="absolute inset-0 bg-ork-sidebar/30" onClick={onClose} aria-hidden />
      <aside className="absolute inset-y-0 right-0 flex w-full max-w-[480px] flex-col bg-ork-surface shadow-[var(--shadow-pop)]">
        <header className="flex items-start justify-between gap-3 border-b border-ork-line bg-ork-card px-5 py-4">
          <div className="flex items-start gap-3">
            <span className="ork-gradient mt-0.5 grid size-9 place-items-center rounded-xl text-white">
              <Music2 className="size-4" aria-hidden />
            </span>
            <div>
              <h2 className="text-[16px] font-bold text-ork-ink">Concertino</h2>
              <p className="text-[12.5px] text-ork-mist">Tu IA de ventas: aprende lo que vendes y vende contigo.</p>
              {initial.label && <p className="mt-1 text-[12.5px] font-semibold text-ork-graphite">Sobre: {initial.label}</p>}
            </div>
          </div>
          <div className="flex items-center gap-1">
            <select
              aria-label="Trato"
              value={trato}
              onChange={(e) => setTrato(e.target.value as typeof trato)}
              className="rounded-lg border border-ork-line bg-ork-card px-2 py-1 text-[12.5px] text-ork-graphite"
            >
              <option value="auto">Trato automático</option>
              <option value="tu">Tú</option>
              <option value="usted">Usted</option>
            </select>
            <button type="button" className="ork-focus rounded-lg p-1.5 text-ork-mist hover:bg-ork-ink/5" aria-label="Cerrar Concertino" onClick={onClose}>
              <X className="size-5" />
            </button>
          </div>
        </header>
        <div ref={scroller} className="flex-1 overflow-y-auto px-5 py-5">
          <div className="space-y-5">
          <Bubble>
            <p className="whitespace-pre-line">{info.data?.welcome ?? "Hola. Soy Concertino, tu asesor de ventas. ¿En qué te ayudo hoy?"}</p>
            {info.data?.interview && turns.length === 0 && <InterviewBar step={info.data.interview} />}
            {turns.length === 0 && !info.data?.interview && (
              <div className={ROW}>
                {(info.data?.starters ?? []).map((q) => (
                  <button key={q} type="button" className={CHIP} onClick={() => send(q)}>
                    {q}
                  </button>
                ))}
                {quick
                  .filter((q) => !info.data || info.data.plan.full || info.data.plan.topics.includes(q.mode ?? ""))
                  .map((q) => (
                    <button key={q.label} type="button" className={CHIP} onClick={() => send(q.question ?? "", q.mode, q.label)}>
                      {q.label}
                    </button>
                  ))}
                {initial.recipient_id && (
                  <Button size="sm" onClick={() => send("", "respuesta", "Asísteme con esta respuesta")}>
                    Asísteme con esta respuesta
                  </Button>
                )}
              </div>
            )}
          </Bubble>
          {turns.map((t, i) => (
            <div key={t.id} className="space-y-3">
              {t.question && <p className="ml-auto w-fit max-w-[85%] rounded-2xl rounded-br-md bg-ork-blue-solid px-3.5 py-2 text-[13.5px] text-white">{t.question}</p>}
              {t.error ? (
                <Alert>{t.error}</Alert>
              ) : t.advice ? (
                <AdviceCard advice={t.advice} objections={info.data?.objections ?? []} latest={i === turns.length - 1} onAsk={(q) => send(q)} onDone={onClose} />
              ) : (
                <Thinking />
              )}
            </div>
          ))}
          </div>
        </div>
        <form
          className="border-t border-ork-line bg-ork-card px-4 py-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (text.trim()) send(text.trim());
          }}
        >
          <div className="flex items-end gap-2">
            <textarea
              ref={input}
              value={text}
              onChange={(e) => {
                setText(e.target.value);
                grow(e.target);
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  if (text.trim()) send(text.trim());
                }
              }}
              rows={1}
              maxLength={4000}
              placeholder={turns.length ? "Escribe tu respuesta o pregunta…" : "Pregúntale a Concertino…"}
              aria-label="Tu pregunta para Concertino"
              className="ork-focus max-h-32 min-h-[44px] flex-1 resize-none rounded-[22px] border border-ork-line bg-ork-surface px-4 py-[11px] text-[14px] leading-[20px] text-ork-ink placeholder:text-ork-mist"
            />
            <button
              type="submit"
              disabled={!text.trim() || ask.isPending}
              aria-label="Enviar pregunta"
              className={cx(
                "ork-focus grid size-11 shrink-0 place-items-center rounded-full text-white transition",
                text.trim() && !ask.isPending ? "ork-gradient shadow-[0_6px_18px_rgb(37_99_235/0.35)] hover:scale-105" : "bg-ork-mist/30 text-ork-mist",
              )}
            >
              <Send className="size-[18px]" aria-hidden />
            </button>
          </div>
        </form>
      </aside>
    </div>
  );
}

function Avatar() {
  return (
    <span className="ork-gradient mt-0.5 grid size-7 shrink-0 place-items-center rounded-full text-white" aria-hidden>
      <Music2 className="size-3.5" />
    </span>
  );
}

/** Mensaje de Concertino: avatar y globo de conversación. */
function Bubble({ children }: { children: ReactNode }) {
  return (
    <div className="flex items-start gap-2.5">
      <Avatar />
      <div className="min-w-0 flex-1 rounded-2xl rounded-tl-md border border-ork-line bg-ork-card px-4 py-3 text-[14px] leading-relaxed text-ork-ink">{children}</div>
    </div>
  );
}

function Thinking() {
  return (
    <div className="flex items-center gap-2.5" role="status" aria-label="Concertino está escribiendo">
      <Avatar />
      <span className="flex gap-1 rounded-2xl rounded-tl-md border border-ork-line bg-ork-card px-4 py-3.5">
        {[0, 150, 300].map((d) => (
          <span key={d} className="size-1.5 animate-bounce rounded-full bg-ork-mist" style={{ animationDelay: `${d}ms` }} />
        ))}
      </span>
    </div>
  );
}

/** Escribe el texto de a poco, como en una conversación (respeta «reducir movimiento»). */
function useTyping(text: string, active: boolean) {
  const calm = typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  const [shown, setShown] = useState(active && !calm ? 0 : text.length);
  useEffect(() => {
    if (shown >= text.length) return;
    const step = Math.max(2, Math.ceil(text.length / 90));
    const id = window.setTimeout(() => setShown((n) => Math.min(text.length, n + step)), 14);
    return () => window.clearTimeout(id);
  }, [shown, text]);
  return { typed: text.slice(0, shown), done: shown >= text.length };
}

function ScoreCard({ score }: { score: NonNullable<Advice["score"]> }) {
  const tone = score.total >= 8 ? "bg-emerald-500" : score.total >= 5 ? "bg-amber-500" : "bg-rose-500";
  return (
    <div className="mt-3 rounded-xl border border-ork-line bg-ork-card p-3">
      <div className="flex items-baseline justify-between">
        <p className="text-[13px] font-semibold text-ork-ink">Tu puntaje</p>
        <p className="text-[22px] font-bold text-ork-ink">
          {score.total}
          <span className="text-[13px] font-medium text-ork-mist">/10</span>
        </p>
      </div>
      <div className="mt-2 space-y-1.5">
        {score.criteria.map((c) => (
          <div key={c.code} className="flex items-center gap-2 text-[12px]">
            <span className="w-[190px] shrink-0 text-ork-graphite">{c.name}</span>
            <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-ork-ink/5">
              <span className={`block h-full rounded-full ${c.points === c.max ? "bg-emerald-500" : c.points ? "bg-amber-500" : "bg-rose-400"}`} style={{ width: `${Math.max(6, (c.points / c.max) * 100)}%` }} />
            </span>
          </div>
        ))}
      </div>
      <div className="mt-2 flex items-center gap-2 text-[11.5px] text-ork-mist">
        <span className={`inline-block size-2 rounded-full ${tone}`} />
        {score.count} {score.count === 1 ? "práctica" : "prácticas"} · promedio reciente {score.average}/10
      </div>
    </div>
  );
}

function AdviceCard({ advice, objections, latest, onAsk, onDone }: { advice: Advice; objections: { code: string; label: string }[]; latest: boolean; onAsk: (q: string) => void; onDone: () => void }) {
  const [fixed, setFixed] = useState(false);
  const fix = useMutation({
    mutationFn: (objection: string) => api(`/api/concertino/cases/${advice.case_id}`, { method: "POST", json: { objection } }),
    onSuccess: () => setFixed(true),
  });
  // «Lo entendí como «…»» no va en el texto: se muestra aparte, pequeño, debajo.
  const summary = advice.understood_as
    ? advice.summary
        .replace(`Lo entendí como «${advice.understood_as}». `, "")
        .replace(`Lo entendí como «${advice.understood_as}».`, "")
        .replace(/^(Hola|Claro|Perfecto|Listo|Buena pregunta|Con gusto),? [^.]{1,40}\. /, "")
        .trim()
    : advice.summary;
  const { typed, done } = useTyping(summary, latest);
  const deals = advice.deals ?? [];
  const showLabel = !QUIET_TOPICS.has(advice.topic) && advice.topic_label && deals.length === 0;
  return (
    <Bubble>
      {(showLabel || advice.objection_label) && (
        <div className="mb-2 flex flex-wrap items-center gap-2">
          {showLabel && <Badge tone="blue">{advice.topic_label}</Badge>}
          {advice.objection_label && <Badge tone="warn">{advice.objection_label}</Badge>}
        </div>
      )}
      <p className={cx("whitespace-pre-line", deals.length > 0 && "font-semibold")} aria-live={latest ? "polite" : undefined}>
        {typed}
      </p>
      {advice.understood_as && <p className="mt-1 text-[12px] text-ork-mist">Entendí: «{advice.understood_as}»</p>}
      {advice.interview && latest && <InterviewBar step={advice.interview} />}
      {done && advice.score && <ScoreCard score={advice.score} />}
      {done && (
        <div className="mt-3 space-y-3 animate-[fadeIn_.25s_ease-out]">
          {advice.objection && advice.case_id && (
            <label className="flex items-center gap-2 text-[12px] text-ork-mist">
              {fixed ? "Gracias, aprendo de la corrección." : "¿No es esta objeción?"}
              {!fixed && (
                <select className="rounded-md border border-ork-line bg-ork-card px-1.5 py-0.5 text-[12px]" defaultValue="" onChange={(e) => e.target.value && fix.mutate(e.target.value)} aria-label="Corregir el tipo de objeción">
                  <option value="">Elegir la correcta…</option>
                  {objections
                    .filter((o) => o.code !== advice.objection)
                    .map((o) => (
                      <option key={o.code} value={o.code}>
                        {o.label}
                      </option>
                    ))}
                </select>
              )}
            </label>
          )}
          {advice.options.map((o) => (
            <OptionBox key={o.code} option={o} caseId={advice.case_id} />
          ))}
          {deals.length > 0 && (
            <div>
              <p className="text-[12px] font-bold uppercase tracking-wide text-ork-mist">Esta semana, en este orden</p>
              <div className="mt-2 space-y-2">
                {deals.map((d) => (
                  <DealCardView key={d.id} deal={d} onOpen={onDone} />
                ))}
              </div>
            </div>
          )}
          {advice.sections.filter((s) => !(deals.length > 0 && s.title === "Esta semana, en este orden")).map((s) => (
            <div key={s.title}>
              <p className="text-[12px] font-bold uppercase tracking-wide text-ork-mist">{s.title}</p>
              <ul className="mt-1 list-disc space-y-1 pl-5 text-[13.5px] text-ork-graphite">
                {s.items.map((i) => (
                  <li key={i}>{i}</li>
                ))}
              </ul>
            </div>
          ))}
          {advice.tips.length > 0 && (
            <div className="rounded-xl bg-ork-surface px-3 py-2.5 text-[13px] text-ork-graphite">
              {advice.tips.map((t) => (
                <p key={t}>{t}</p>
              ))}
            </div>
          )}
          {advice.next_step && (
            <p className="text-[13px] text-ork-graphite">
              <strong>Siguiente paso:</strong> {advice.next_step}
            </p>
          )}
          {advice.missing.length > 0 && (
            <div className="rounded-xl border border-warn/30 bg-warn/5 px-3 py-2 text-[12.5px] text-ork-graphite">
              {advice.missing.map((m) => (
                <p key={m}>{m}</p>
              ))}
              <p className="font-semibold text-ork-blue">Escríbeme «actualizar mi producto» y lo completamos aquí.</p>
            </div>
          )}
          {(advice.actions ?? []).map((a) => (
            <CreateCampaign key={a.label} action={a} onDone={onDone} />
          ))}
          {advice.sources.length > 0 && <p className="text-[11.5px] text-ork-mist">Basado en: {advice.sources.join(" · ")}</p>}
          {latest && (advice.suggestions?.length ?? 0) > 0 && (
            <div className={cx(ROW, "mt-0 border-t border-ork-line pt-3")}>
              {advice.suggestions!.map((q) => (
                <button key={q} type="button" className={CHIP} onClick={() => onAsk(q)}>
                  {q}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </Bubble>
  );
}

const SIGNAL_TONE: Record<DealCard["signal"]["tone"], string> = {
  ok: "text-ok",
  warn: "text-warn",
  bad: "text-bad",
  info: "text-ork-blue",
};

/** Una oportunidad como tarjeta: prioridad, monto, etapa, señal, qué hacer y botones. */
function DealCardView({ deal, onOpen }: { deal: DealCard; onOpen: () => void }) {
  const first = deal.rank === 1;
  const action = "ork-focus inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-[12.5px] font-semibold";
  return (
    <div className={cx("rounded-xl border bg-ork-surface/60 px-3.5 py-3", first ? "border-ork-violet/40" : "border-ork-line")}>
      <div className="flex items-center gap-2.5">
        <span className={cx("grid size-6 shrink-0 place-items-center rounded-lg text-[12px] font-extrabold text-white", first ? "ork-gradient" : "bg-ork-mist/50")}>{deal.rank}</span>
        <Link to={`/crm?oportunidad=${deal.id}`} onClick={onOpen} className="min-w-0 flex-1 truncate text-[14px] font-bold text-ork-ink hover:underline">
          {deal.title}
        </Link>
        {deal.amount && <span className="shrink-0 text-[14px] font-extrabold text-ork-ink">{deal.amount}</span>}
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 pl-[34px] text-[12px] text-ork-mist">
        {deal.stage && <span className="rounded-full bg-ork-violet/15 px-2 py-0.5 font-semibold text-ork-violet">{deal.stage}</span>}
        {deal.closes_in && <span>{deal.closes_in}</span>}
        <span className={cx("font-semibold", SIGNAL_TONE[deal.signal.tone])}>● {deal.signal.label}</span>
      </div>
      <p className="mt-1.5 pl-[34px] text-[13px] leading-snug text-ork-graphite">{deal.advice}</p>
      {first && (
        <div className="mt-2.5 flex flex-wrap gap-1.5 pl-[34px]">
          {deal.phone && (
            <a href={`tel:${deal.phone.replace(/[^\d+]/g, "")}`} className={cx(action, "ork-gradient text-white")}>
              <Phone className="size-3.5" aria-hidden /> Llamar
            </a>
          )}
          <Link to={`/crm?oportunidad=${deal.id}`} onClick={onOpen} className={cx(action, deal.phone ? "border border-ork-line text-ork-ink hover:bg-ork-ink/5" : "ork-gradient text-white")}>
            Abrir oportunidad <ArrowRight className="size-3.5" aria-hidden />
          </Link>
          {deal.proposal_id && (
            <Link to={`/propuestas/${deal.proposal_id}`} onClick={onOpen} className={cx(action, "border border-ork-line text-ork-ink hover:bg-ork-ink/5")}>
              <FileText className="size-3.5" aria-hidden /> Ver propuesta
            </Link>
          )}
        </div>
      )}
    </div>
  );
}

/** Crea un borrador de campaña con lo que redactó Concertino. Solo al tocar el botón: queda en
 * borrador, sin audiencia ni envíos, para revisarla en el editor. */
function CreateCampaign({ action, onDone }: { action: NonNullable<Advice["actions"]>[number]; onDone: () => void }) {
  const navigate = useNavigate();
  const create = useMutation({
    mutationFn: async () => {
      const c = await api<{ id: string }>("/api/campaigns", { method: "POST", json: { name: action.name } });
      await api(`/api/campaigns/${c.id}`, { method: "PATCH", json: { steps: action.steps } });
      return c;
    },
    onSuccess: (c) => {
      onDone();
      navigate(`/campanas/${c.id}`);
    },
  });
  return (
    <div className="rounded-xl border border-ork-line bg-ork-surface px-3 py-2.5">
      {create.error && <Alert>{create.error.message}</Alert>}
      <Button size="sm" icon={<Send className="size-3.5" aria-hidden />} loading={create.isPending} onClick={() => create.mutate()}>
        {action.label}
      </Button>
      <p className="mt-1.5 text-[12px] text-ork-mist">Queda como borrador en Campañas: eliges a quién enviarla y nada sale sin tu confirmación.</p>
    </div>
  );
}

function OptionBox({ option, caseId }: { option: Option; caseId: string | null }) {
  const [text, setText] = useState(option.text);
  const [state, setState] = useState<"idle" | "used" | "discarded" | "closed">("idle");
  const record = useMutation({
    mutationFn: (json: Record<string, unknown>) => api(`/api/concertino/cases/${caseId}`, { method: "POST", json }),
  });
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      /* el navegador no dejó copiar: el texto sigue a la vista */
    }
    setState("used");
    if (caseId) record.mutate({ action: text === option.text ? "usada" : "editada", chosen: option.code, final_text: text });
  };
  return (
    <div className={cx("rounded-xl border p-3", state === "discarded" ? "border-ork-line opacity-60" : "border-ork-blue/25 bg-ork-blue/[0.03]")}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-[13.5px] font-bold text-ork-ink">{option.name}</p>
        {option.record && <Badge tone="ok">{option.record}</Badge>}
      </div>
      <p className="mt-0.5 text-[12.5px] text-ork-mist">{option.why}</p>
      <textarea
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={Math.min(22, text.split("\n").reduce((n, line) => n + Math.max(1, Math.ceil(line.length / 46)), 0) + 1)}
        aria-label={`Texto sugerido: ${option.name}`}
        className="ork-focus mt-2 w-full resize-y rounded-lg border border-ork-line bg-ork-card px-3 py-2 text-[13px] leading-relaxed text-ork-ink"
      />
      {state === "idle" && (
        <div className="mt-2 flex flex-wrap gap-2">
          <Button size="sm" icon={<Copy className="size-3.5" aria-hidden />} onClick={copy}>
            Copiar y usar
          </Button>
          <Button
            size="sm"
            variant="secondary"
            icon={<ThumbsDown className="size-3.5" aria-hidden />}
            onClick={() => {
              setState("discarded");
              if (caseId) record.mutate({ action: "descartada", chosen: option.code });
            }}
          >
            No me sirve
          </Button>
        </div>
      )}
      {state === "used" && (
        <div className="mt-2 flex flex-wrap items-center gap-2 text-[12.5px] text-ork-graphite">
          <Check className="size-4 text-ok" aria-hidden /> Copiado. Cuando sepas, cuéntame cómo terminó:
          {(
            [
              ["reunion", "Reunión"],
              ["interesado", "Interés"],
              ["sigue", "Sigue en curso"],
              ["no_avanzo", "No avanzó"],
            ] as const
          ).map(([value, label]) => (
            <button
              key={value}
              type="button"
              className={CHIP}
              onClick={() => {
                setState("closed");
                if (caseId) record.mutate({ outcome: value });
              }}
            >
              {label}
            </button>
          ))}
        </div>
      )}
      {state === "closed" && <p className="mt-2 text-[12.5px] text-ork-mist">Gracias: así aprendo qué le funciona a tu empresa.</p>}
    </div>
  );
}
