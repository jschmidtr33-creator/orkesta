import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Check, CheckCircle2, ChevronRight, TrendingUp } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { Avatar, Badge, Card, CardHeader, cx, PageHeader, Spinner } from "../components/ui";
import { api } from "../lib/api";
import { money } from "../lib/format";
import { useSession } from "../lib/session";

type Summary = {
  team: { members: number; pending_invitations: number };
  contacts: number;
  kpis: Record<"contacts_found" | "emails_validated" | "open_opportunities" | "conversion_rate", number | null>;
  contacts_week?: number;
  pipeline?: Record<string, number>;
  won_month?: { count: number; value: Record<string, number> };
  integrations: { google_sign_in: boolean };
};

type AuditItem = { id: string; at: string; actor: string; actor_avatar?: string | null; label: string };
type Task = { id: string; body: string; due_at: string | null; done_at: string | null; contact_id: string | null; deal_id: string | null; contact_name: string | null; deal_title: string | null };
type ProposalRow = { id: string; number: number; title: string; status: "draft" | "sent" | "viewed" | "accepted" | "rejected"; status_label: string; currency: string; totals: { total: number | null; from?: number }; contact: { full_name: string } | null };
const PROPOSAL_TONE = { draft: "neutral", sent: "blue", viewed: "violet", accepted: "ok", rejected: "bad" } as const;

function dueLabel(iso: string | null): { text: string; short: string; tone: "bad" | "warn" | "neutral" } {
  if (!iso) return { text: "Sin fecha", short: "Sin fecha", tone: "neutral" };
  const due = new Date(iso);
  const today = new Date();
  const startToday = new Date(today.getFullYear(), today.getMonth(), today.getDate());
  const startDue = new Date(due.getFullYear(), due.getMonth(), due.getDate());
  const days = Math.round((startDue.getTime() - startToday.getTime()) / 86400000);
  const time = due.toLocaleTimeString("es", { hour: "numeric", minute: "2-digit" });
  const day = due.toLocaleDateString("es", { day: "numeric", month: "short" });
  if (due.getTime() < today.getTime()) return { text: days === 0 ? `Venció hoy ${time}` : `Vencida · ${formatWhen(iso)}`, short: days === 0 ? time : day, tone: "bad" };
  if (days === 0) return { text: `Hoy ${time}`, short: time, tone: "warn" };
  if (days === 1) return { text: `Mañana ${time}`, short: `Mañana ${time}`, tone: "neutral" };
  const weekday = due.toLocaleDateString("es", { weekday: "short" });
  return { text: formatWhen(iso), short: days < 7 ? `${weekday.charAt(0).toUpperCase()}${weekday.slice(1)} ${time}` : day, tone: "neutral" };
}

/** En qué grupo va una tarea: vencida, hoy, esta semana o más adelante. */
function bucket(iso: string | null): "vencidas" | "hoy" | "semana" | "despues" {
  if (!iso) return "despues";
  const due = new Date(iso);
  const now = new Date();
  if (due.getTime() < now.getTime()) return "vencidas";
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const days = Math.floor((due.getTime() - start.getTime()) / 86400000);
  return days < 1 ? "hoy" : days < 7 ? "semana" : "despues";
}
const GROUPS = [
  { key: "hoy", title: "Hoy" },
  { key: "semana", title: "Esta semana" },
  { key: "despues", title: "Más adelante" },
] as const;

/** Lo primero que se ve: tareas pendientes, agrupadas, y las propuestas recientes. */
function TodayPanel() {
  const client = useQueryClient();
  const tasks = useQuery({ queryKey: ["crm-tasks"], queryFn: () => api<Task[]>("/api/crm/tasks"), refetchInterval: 30000, refetchOnWindowFocus: true });
  const proposals = useQuery({ queryKey: ["proposals-recent"], queryFn: () => api<ProposalRow[]>("/api/proposals"), refetchInterval: 60000 });
  const done = useMutation({
    mutationFn: (id: string) => api(`/api/crm/activities/${id}/done`, { method: "POST" }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["crm-tasks"] });
      client.invalidateQueries({ queryKey: ["notifications"] });
    },
  });
  const pending = (tasks.data ?? []).filter((t) => !t.done_at);
  const overdue = pending.filter((t) => bucket(t.due_at) === "vencidas");
  const rest = pending.filter((t) => bucket(t.due_at) !== "vencidas");
  // Las vencidas van plegadas para que no todo grite; si no hay nada más, se muestran abiertas.
  const [showOverdue, setShowOverdue] = useState<boolean | null>(null);
  const overdueOpen = showOverdue ?? rest.length === 0;
  const row = (t: Task) => {
    const due = dueLabel(t.due_at);
    const target = t.deal_id ? `/crm?oportunidad=${t.deal_id}` : t.contact_id ? "/contactos" : "/crm?vista=tareas";
    return (
      <li key={t.id} className="flex items-start gap-3 py-2.5">
        <button
          type="button"
          aria-label={`Marcar como hecha: ${t.body}`}
          onClick={() => done.mutate(t.id)}
          className="ork-focus mt-0.5 inline-flex size-5 shrink-0 items-center justify-center rounded-full border-2 border-ork-line text-transparent hover:border-ok hover:text-ok"
        >
          <Check className="size-3" aria-hidden />
        </button>
        <Link to={target} className="min-w-0 flex-1">
          <p className="text-[14px] font-medium text-ork-ink">{t.body}</p>
          <p className="text-[12.5px] text-ork-mist">{[t.contact_name, t.deal_title].filter(Boolean).join(" · ") || "Tarea"}</p>
        </Link>
        <span className={cx("shrink-0 pt-0.5 text-[12.5px] font-semibold", due.tone === "bad" ? "text-bad" : "text-ork-mist")}>{due.short}</span>
      </li>
    );
  };
  const recent = (proposals.data ?? []).slice(0, 5);
  return (
    <div className="mb-6 grid gap-6 lg:grid-cols-[1.1fr_1fr]">
      <Card>
        <CardHeader
          title="Tus pendientes"
          description={pending.length ? `${pending.length} tarea(s)` : "Tareas de seguimiento de tus contactos y oportunidades."}
          action={
            <Link to="/crm?vista=tareas" className="inline-flex items-center gap-1 text-[13px] font-semibold text-ork-blue hover:underline">
              Ver todas <ArrowRight className="size-3.5" aria-hidden />
            </Link>
          }
        />
        {tasks.isLoading ? (
          <Spinner />
        ) : pending.length === 0 ? (
          <p className="flex items-center gap-2 py-6 text-[13.5px] text-ork-mist">
            <CheckCircle2 className="size-4 text-ok" aria-hidden /> Estás al día: no tienes tareas pendientes.
          </p>
        ) : (
          <div>
            {overdue.length > 0 && (
              <div className="border-b border-ork-line">
                <button
                  type="button"
                  aria-expanded={overdueOpen}
                  onClick={() => setShowOverdue(!overdueOpen)}
                  className="ork-focus flex w-full items-center gap-2 py-2.5 text-left text-[14px] font-bold text-ork-ink"
                >
                  <ChevronRight className={cx("size-4 text-ork-mist transition-transform", overdueOpen && "rotate-90")} aria-hidden />
                  Vencidas
                  <span className="rounded-full bg-bad/12 px-2 py-0.5 text-[12px] font-extrabold text-bad">{overdue.length}</span>
                </button>
                {overdueOpen && <ul className="divide-y divide-ork-line pb-1 pl-6">{overdue.slice(0, 8).map(row)}</ul>}
              </div>
            )}
            {GROUPS.map(({ key, title }) => {
              const items = rest.filter((t) => bucket(t.due_at) === key);
              if (!items.length) return null;
              return (
                <div key={key} className="pt-3">
                  <p className="text-[13px] font-bold text-ork-ink">{title}</p>
                  <ul className="divide-y divide-ork-line">{items.slice(0, 6).map(row)}</ul>
                </div>
              );
            })}
          </div>
        )}
      </Card>
      <Card>
        <CardHeader
          title="Propuestas recientes"
          description="Cómo van las últimas propuestas que enviaste."
          action={
            <Link to="/propuestas" className="inline-flex items-center gap-1 text-[13px] font-semibold text-ork-blue hover:underline">
              Ver todas <ArrowRight className="size-3.5" aria-hidden />
            </Link>
          }
        />
        {proposals.isLoading ? (
          <Spinner />
        ) : recent.length === 0 ? (
          <p className="py-6 text-[13.5px] text-ork-mist">Cuando envíes una propuesta, aquí verás si la abrieron, la aceptaron o la rechazaron.</p>
        ) : (
          <ul className="divide-y divide-ork-line">
            {recent.map((p) => (
              <li key={p.id}>
                <Link to={`/propuestas/${p.id}`} className="flex items-center gap-3 py-2.5 hover:bg-ork-ink/[0.02]">
                  <span className="w-9 shrink-0 text-[13px] text-ork-mist">#{p.number}</span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-[14px] font-medium text-ork-ink">{p.title}</span>
                    {p.contact && <span className="block truncate text-[12.5px] text-ork-mist">{p.contact.full_name}</span>}
                  </span>
                  <span className="shrink-0 text-[14px] font-extrabold text-ork-ink">
                    {p.totals.total != null ? money(p.totals.total, p.currency) : p.totals.from ? `Desde ${money(p.totals.from, p.currency)}` : "—"}
                  </span>
                  <Badge tone={PROPOSAL_TONE[p.status]}>{p.status_label}</Badge>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </Card>
    </div>
  );
}

/** Las cifras del inicio, cada una con contexto: cuánto cambió, qué parte está lista, cuánto vale. */
function Kpis({ data }: { data: Summary | undefined }) {
  const contacts = data?.contacts ?? 0;
  const valid = data?.kpis.emails_validated ?? null;
  const open = data?.kpis.open_opportunities ?? null;
  const pct = valid !== null && contacts > 0 ? Math.min(100, Math.round((valid / contacts) * 100)) : null;
  const pipeline = data?.pipeline ?? {};
  const won = data?.won_month ?? { count: 0, value: {} };
  const rate = data?.kpis.conversion_rate;
  const label = "text-[13px] font-medium text-ork-mist";
  const big = "text-[28px] font-bold leading-none text-ork-ink";
  const sub = "text-[12.5px] font-semibold";
  return (
    <div className="mb-6 grid grid-cols-2 gap-3 sm:gap-4 xl:grid-cols-4">
      <Card className="flex flex-col gap-3">
        <p className={label}>Contactos en tu base</p>
        <p className={big}>{contacts.toLocaleString("es")}</p>
        {data?.contacts_week ? (
          <p className={cx(sub, "flex items-center gap-1 text-ok")}>
            <TrendingUp className="size-3.5" aria-hidden /> {data.contacts_week.toLocaleString("es")} esta semana
          </p>
        ) : (
          <Link to="/contactos" className={cx(sub, "self-start text-ork-blue hover:underline")}>Ver contactos</Link>
        )}
      </Card>
      <Card className="flex flex-col gap-3">
        <p className={label}>Correos validados</p>
        <p className={big}>
          {valid === null ? "—" : valid.toLocaleString("es")}
          {valid !== null && contacts > 0 && <span className="ml-1.5 text-[15px] font-semibold text-ork-mist">de {contacts.toLocaleString("es")}</span>}
        </p>
        {pct !== null && (
          <div>
            <div className="h-1.5 overflow-hidden rounded-full bg-ork-ink/5" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100} aria-label="Correos validados">
              <div className="ork-gradient h-full rounded-full" style={{ width: `${Math.max(3, pct)}%` }} />
            </div>
            <p className={cx(sub, "mt-1.5 font-medium text-ork-mist")}>{pct} % listos para campaña</p>
          </div>
        )}
      </Card>
      <Card className="flex flex-col gap-3">
        <p className={label}>Oportunidades abiertas</p>
        <p className={big}>{open === null ? "—" : open.toLocaleString("es")}</p>
        <p className={cx(sub, "font-medium text-ork-mist")}>{Object.keys(pipeline).length ? `${money(pipeline)} en juego` : "Sin valor estimado todavía"}</p>
      </Card>
      <Card className="flex flex-col gap-3">
        <p className={label}>Ganadas este mes</p>
        <p className={big}>{money(won.value)}</p>
        <p className={cx(sub, won.count ? "text-ok" : "font-medium text-ork-mist")}>
          {won.count ? `${won.count} oportunidad${won.count === 1 ? "" : "es"} ganada${won.count === 1 ? "" : "s"}` : "Aún ninguna este mes"}
          {rate != null && <span className="font-medium text-ork-mist"> · conversión {rate} %</span>}
        </p>
      </Card>
    </div>
  );
}

export function formatWhen(iso: string): string {
  return new Intl.DateTimeFormat("es", { dateStyle: "medium", timeStyle: "short" }).format(new Date(iso));
}

type Step = { done: boolean; title: string; hint: string; to: string; action: string };

/** Primeros pasos: qué hacer, en orden, para empezar a vender con ORKESTA sin capacitación. */
function FirstSteps({ data }: { data: Summary | undefined }) {
  const [hidden, setHidden] = useState(() => {
    try {
      return localStorage.getItem("ork-primeros-pasos") === "oculto";
    } catch {
      return false;
    }
  });
  const boxes = useQuery({ queryKey: ["mailboxes"], queryFn: () => api<{ items: unknown[] }>("/api/mailboxes") });
  const campaigns = useQuery({ queryKey: ["campaigns"], queryFn: () => api<{ items: unknown[] }>("/api/campaigns") });
  if (!data || boxes.isLoading || campaigns.isLoading) return null;
  const steps: Step[] = [
    { done: data.contacts > 0, title: "Trae tus contactos", hint: "Importa un Excel, búscalos en Prospección o guárdalos desde LinkedIn con la extensión.", to: "/prospeccion", action: "Buscar contactos" },
    { done: (data.kpis.emails_validated ?? 0) > 0, title: "Completa y valida sus correos", hint: "Selecciónalos en Contactos y toca «Enriquecer» y luego «Validar correos».", to: "/contactos", action: "Ir a Contactos" },
    { done: (boxes.data?.items.length ?? 0) > 0, title: "Conecta tu correo", hint: "Gmail, Outlook o el de tu empresa: las campañas salen desde tu buzón.", to: "/campanas", action: "Conectar correo" },
    { done: (campaigns.data?.items.length ?? 0) > 0, title: "Lanza tu primera campaña", hint: "Elige a quién escribirle y Concertino te ayuda a redactar los correos.", to: "/campanas", action: "Crear campaña" },
    { done: (data.kpis.open_opportunities ?? 0) > 0, title: "Lleva tus oportunidades en el CRM", hint: "Cuando alguien responde, créale una oportunidad y envíale una propuesta.", to: "/crm", action: "Abrir CRM" },
  ];
  const done = steps.filter((st) => st.done).length;
  if (hidden || done === steps.length) return null;
  const next = steps.findIndex((st) => !st.done);
  return (
    <Card className="mb-6">
      <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="text-[16px] font-bold text-ork-ink">Primeros pasos</p>
          <p className="text-[13px] text-ork-mist">{done} de {steps.length} listos · sigue el orden y en minutos estás enviando.</p>
        </div>
        <button
          type="button"
          className="text-[12.5px] font-semibold text-ork-mist hover:text-ork-ink"
          onClick={() => {
            setHidden(true);
            try {
              localStorage.setItem("ork-primeros-pasos", "oculto");
            } catch {
              /* sin almacenamiento: solo se oculta ahora */
            }
          }}
        >
          Ocultar
        </button>
      </div>
      <div className="mb-4 h-1.5 overflow-hidden rounded-full bg-ork-ink/5">
        <div className="ork-gradient h-full rounded-full" style={{ width: `${Math.max(4, (done / steps.length) * 100)}%` }} />
      </div>
      <ol className="flex flex-col gap-2">
        {steps.map((st, i) => (
          <li
            key={st.title}
            className={cx(
              "flex flex-wrap items-center gap-3 rounded-xl border px-3 py-2.5",
              i === next ? "border-ork-blue/40 bg-ork-blue/5" : "border-ork-line",
            )}
          >
            {st.done ? (
              <CheckCircle2 className="size-5 shrink-0 text-ok" aria-hidden />
            ) : (
              <span className="grid size-5 shrink-0 place-items-center rounded-full border border-ork-line text-[11px] font-bold text-ork-mist">{i + 1}</span>
            )}
            <span className="min-w-0 flex-1">
              <span className={cx("block text-[14px] font-semibold", st.done ? "text-ork-mist line-through" : "text-ork-ink")}>{st.title}</span>
              {!st.done && <span className="block text-[12.5px] text-ork-mist">{st.hint}</span>}
            </span>
            {!st.done && (
              <Link
                to={st.to}
                className={cx(
                  "inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-[13px] font-semibold",
                  i === next ? "bg-ork-blue text-white" : "text-ork-blue hover:bg-ork-blue/5",
                )}
              >
                {st.action} <ArrowRight className="size-3.5" aria-hidden />
              </Link>
            )}
          </li>
        ))}
      </ol>
    </Card>
  );
}

/** Varias acciones iguales seguidas («creó un contacto» ×6) se muestran en una sola línea. */
function grouped(items: AuditItem[]): (AuditItem & { times: number })[] {
  const out: (AuditItem & { times: number })[] = [];
  for (const item of items) {
    const last = out[out.length - 1];
    if (last && last.actor === item.actor && last.label === item.label) last.times += 1;
    else out.push({ ...item, times: 1 });
  }
  return out;
}

export function DashboardPage() {
  const { session } = useSession();
  const canSeeAudit = session?.workspace?.role !== "vendedor";
  const summary = useQuery({ queryKey: ["dashboard"], queryFn: () => api<Summary>("/api/dashboard/summary"), refetchInterval: 60000 });
  const audit = useQuery({
    queryKey: ["audit", 20],
    queryFn: () => api<AuditItem[]>("/api/audit?limit=20"),
    enabled: canSeeAudit,
  });
  const firstName = session?.user.full_name.split(" ")[0];

  if (summary.isLoading) return <Spinner />;
  const data = summary.data;
  return (
    <>
      <PageHeader
        title={`Resumen general${firstName ? `, ${firstName}` : ""}`}
        description={`Espacio de trabajo ${session?.workspace?.name}.`}
      />
      <FirstSteps data={summary.data} />
      <Kpis data={data} />
      <TodayPanel />

      <div className="grid gap-6">
        <Card>
          <CardHeader title="Actividad reciente" description="Lo último que pasó en tu espacio de trabajo." />
          {!canSeeAudit && <p className="text-[13.5px] text-ork-mist">Visible para administradores y supervisores.</p>}
          {canSeeAudit && audit.isLoading && <Spinner />}
          {canSeeAudit && audit.data && audit.data.length === 0 && (
            <p className="text-[13.5px] text-ork-mist">Sin actividad todavía.</p>
          )}
          <ul className="flex flex-col gap-3">
            {grouped(audit.data ?? []).slice(0, 6).map((item) => (
              <li key={item.id} className="flex gap-3">
                <Avatar name={item.actor} email="" size={28} src={item.actor_avatar} />
                <div>
                  <p className="text-[13.5px] text-ork-ink">
                    <strong>{item.actor}</strong> {item.label}
                    {item.times > 1 && <span className="ml-1 rounded-full bg-ork-ink/5 px-2 py-0.5 text-[11.5px] font-semibold text-ork-mist">×{item.times}</span>}
                  </p>
                  <p className="text-[12px] text-ork-mist">{formatWhen(item.at)}</p>
                </div>
              </li>
            ))}
          </ul>
        </Card>
      </div>
    </>
  );
}
