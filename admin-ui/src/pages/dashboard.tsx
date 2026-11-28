// «Дашборд»: people by VPN access and the money — MRR, the chosen period, today — before and after fees (app/dashboard.py).
import { useState, type ReactNode } from "react";
import { Area, CartesianGrid, ComposedChart, Line, XAxis, YAxis } from "recharts";
import { ChartContainer, ChartTooltip } from "@/components/ui/chart";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Failure, Loading, Panel, useNavigate } from "@/components/workspace";
import { compact, qs, useHashParam, useResource, type Data } from "@/lib/api";

const RANGES: [string, string][] = [
  ["7d", "7 дн."], ["14d", "14 дн."], ["30d", "30 дн."], ["90d", "90 дн."], ["180d", "6 мес."],
  ["1y", "1 г."], ["2y", "2 г."], ["3y", "3 г."], ["all", "Всё время"], ["custom", "Свой период"],
];
const GRAINS: [string, string][] = [["day", "По дням"], ["week", "По неделям"], ["month", "По месяцам"], ["year", "По годам"]];
const num = (n: unknown) => Number(n || 0).toLocaleString("ru-RU");
const rub = (n: unknown) => `${Number(n || 0).toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;
const pct = (n: unknown) => (n == null ? "—" : `${String(n).replace(".", ",")}%`);
const MONTHS = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
const d = (v: string) => new Date(v + "T12:00:00Z");
const dm = (v: string) => `${v.slice(8)}.${v.slice(5, 7)}`;

function bucketLabel(r: Data, grain: string, long = false) {
  if (grain === "day") return long ? d(r.start).toLocaleDateString("ru-RU", { day: "numeric", month: "long", year: "numeric" }) : dm(r.start);
  if (grain === "week") return `${dm(r.from)}–${dm(r.to)}`;
  if (grain === "month") return `${MONTHS[Number(r.start.slice(5, 7)) - 1]} ${r.start.slice(0, 4)}`;
  return r.start.slice(0, 4);
}

function Lines({ rows }: { rows: [string, ReactNode, boolean?][] }) {
  return (
    <dl className="adm-dash-lines">
      {rows.map(([k, v, strong]) => (
        <div key={k} className={strong ? "strong" : ""}>
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
    </dl>
  );
}

function Card({ title, children, badge, className }: { title: string; children: ReactNode; badge?: ReactNode; className?: string }) {
  return (
    <section className={"adm-dash-card " + (className || "")}>
      <header>
        <small>{title}</small>
        {badge != null && <span className="adm-dash-badge">{badge}</span>}
      </header>
      {children}
    </section>
  );
}

function Link({ to, children }: { to: string; children: ReactNode }) {
  const navigate = useNavigate();
  return (
    <button type="button" className="adm-link" onClick={() => navigate(to)}>
      {children}
    </button>
  );
}

export function PeopleCards({ p }: { p: Data }) {
  const users = (access: string) => "users?" + qs({ access });
  return (
    <div className="adm-dash-grid3">
      <Card title="Пользователи" badge={`+${num(p.new_today)} за сутки`}>
        <b className="adm-dash-big">{num(p.total)}</b>
        <div className="adm-dash-foot">
          <p>
            <strong>В бане: <Link to="users?status=block">{num(p.banned)}</Link></strong>
          </p>
          <p>
            Рефералы: <Link to="referrals">{num(p.referred)}</Link>
            {` · +${num(p.referred_today)} за сутки`}
          </p>
        </div>
      </Card>
      <Card title="Активные пользователи" badge={pct(p.active_pct)}>
        <b className="adm-dash-big"><Link to={users("active")}>{num(p.active)}</Link></b>
        <div className="adm-dash-foot">
          <p>
            <strong>
              Платные: <Link to={users("paid")}>{num(p.paid)}</Link> · Бесплатные: <Link to={users("free")}>{num(p.free)}</Link> ·
              Пробные: <Link to={users("trial")}>{num(p.trial)}</Link>
            </strong>
          </p>
          <p>VPN сейчас работает · {pct(p.active_pct)} от всех пользователей</p>
        </div>
      </Card>
      <Card title="Без активной подписки" badge={pct(p.none_pct)}>
        <b className="adm-dash-big"><Link to={users("none")}>{num(p.none)}</Link></b>
        <div className="adm-dash-foot">
          <p>
            <strong>Платили, но доступ кончился: <Link to={users("lapsed")}>{num(p.lapsed)}</Link></strong>
          </p>
          <p>
            {num(p.none)} из {num(p.total)} пользователей · {pct(p.none_pct)}
          </p>
        </div>
      </Card>
    </div>
  );
}

function MoneyChart({ rows, grain, picked, onPick }: { rows: Data[]; grain: string; picked: number; onPick: (i: number) => void }) {
  const [hover, setHover] = useState<number | null>(null);
  const shown = rows[hover ?? picked];
  const config = { net: { label: "Чистый доход", color: "#2fbf6f" }, gross: { label: "Сумма платежей", color: "#3e88f7" } };
  return (
    <div className="space-y-3">
      <ChartContainer className="h-64 w-full min-w-0 aspect-auto" config={config}>
        <ComposedChart
          data={rows}
          margin={{ left: 4, right: 8, top: 8 }}
          onMouseMove={(s: Data) => setHover(s?.activeTooltipIndex ?? null)}
          onMouseLeave={() => setHover(null)}
          onClick={(s: Data) => s?.activeTooltipIndex != null && onPick(Number(s.activeTooltipIndex))}
        >
          <defs>
            <linearGradient id="dash-net" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="var(--color-net)" stopOpacity={0.4} />
              <stop offset="100%" stopColor="var(--color-net)" stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid vertical={false} strokeDasharray="3 6" />
          <XAxis dataKey="start" tickLine={false} axisLine={false} minTickGap={28} tickFormatter={(_v, i) => (rows[i] ? bucketLabel(rows[i], grain) : "")} />
          <YAxis width={64} tickLine={false} axisLine={false} allowDecimals={false} tickFormatter={compact} />
          <ChartTooltip cursor={{ stroke: "var(--border)" }} content={() => null} />
          <Line type="monotone" dataKey="gross" stroke="var(--color-gross)" strokeOpacity={0.5} strokeWidth={1.5} strokeDasharray="4 4" dot={false} activeDot={false} isAnimationActive={false} />
          <Area type="monotone" dataKey="net" stroke="var(--color-net)" strokeWidth={2.5} fill="url(#dash-net)"
            dot={rows.length <= 40 ? { r: 3, fill: "var(--color-net)" } : false} activeDot={{ r: 5, strokeWidth: 2, stroke: "var(--card)" }} isAnimationActive={false} />
        </ComposedChart>
      </ChartContainer>
      {shown && (
        <div className="adm-dash-pick">
          <div className="flex items-baseline justify-between gap-3">
            <b>{bucketLabel(shown, grain, true)}{shown.partial ? " · идёт" : ""}</b>
            {hover == null && <small className="text-muted-foreground">наведите на график или нажмите, чтобы выбрать другой</small>}
          </div>
          <Lines rows={[
            ["Чистый доход", rub(shown.net), true],
            ["Сумма платежей", rub(shown.gross)],
            ["Комиссия", rub(shown.fee)],
            ["Платежей", `${num(shown.payments)} · платили ${num(shown.payers)} чел.`],
          ]} />
        </div>
      )}
      <p className="text-xs text-muted-foreground">Сплошная — чистый доход после комиссий, пунктир — сумма платежей.</p>
    </div>
  );
}

export function MoneyBoard() {
  const navigate = useNavigate();
  const [range, setRange] = useHashParam("range", "14d");
  const [grain, setGrain] = useHashParam("grain", "day");
  const [from, setFrom] = useState(""), [to, setTo] = useState("");
  const [applied, setApplied] = useState<{ from: string; to: string } | null>(null);
  const [picked, setPicked] = useState<number | null>(null);
  const custom = range === "custom";
  const query = qs({ range: custom && !applied ? "14d" : range, grain, ...(custom && applied ? applied : {}) });
  const res = useResource(`dashboard?${query}`, 300000);
  const m: Data | undefined = res.data?.money;
  const people: Data | undefined = res.data?.people;
  const rows: Data[] = m?.series || [];
  const pick = picked != null && picked < rows.length ? picked : rows.length - 1;
  const change = (v: unknown, suffix: string) =>
    v == null ? null : <span className={"adm-dash-chip " + (Number(v) >= 0 ? "up" : "down")}>{Number(v) >= 0 ? "↑" : "↓"} {pct(Math.abs(Number(v)))} {suffix}</span>;
  return (
    <div className="space-y-5">
      {people && <PeopleCards p={people} />}
      {res.error && <Failure message={res.error} retry={res.reload} />}
      {!m ? (
        !res.error && <Loading />
      ) : (
        <>
          {!m.fees_configured && (
            <p className="rounded-xl border p-3 text-sm text-muted-foreground">
              Комиссии платёжных систем не заданы — чистый доход равен сумме платежей.{" "}
              <Button variant="link" className="p-0 h-auto" onClick={() => navigate("settings?section=fees")}>Указать комиссии →</Button>
            </p>
          )}
          <div className="adm-dash-grid3">
            <Card title="Текущий оборот (MRR)">
              <b className="adm-dash-big">{rub(m.mrr.gross)} <span className="adm-dash-unit">/ мес.</span></b>
              <div className="adm-dash-foot">
                <p>
                  Оплаты за последние 30 дней, до комиссий · после комиссий {rub(m.mrr.net)}
                  {m.mrr.autopay ? ` · автопополнения ${rub(m.mrr.autopay)} в месяц` : ""}
                </p>
                {change(m.mrr.change, "к прошлым 30 дням")}
              </div>
            </Card>
            <Card title="За выбранный период">
              <Lines rows={[
                ["Чистый доход", rub(m.period.net), true],
                ["Комиссия", rub(m.period.fee)],
                ["Сумма платежей", rub(m.period.gross)],
              ]} />
              <div className="adm-dash-foot">
                <p>{d(m.period.from).toLocaleDateString("ru-RU")} – {d(m.period.to).toLocaleDateString("ru-RU")} · {num(m.period.days)} дн.</p>
                {change(m.period.change_net, `к прошлым ${num(m.period.days)} дн.`)}
              </div>
            </Card>
            <Card title="Доход за день">
              <Lines rows={[
                ["Чистый доход", rub(m.day.net), true],
                ["Комиссия", rub(m.day.fee)],
                ["Сумма платежей", rub(m.day.gross)],
              ]} />
              <div className="adm-dash-foot">
                <p>Сегодня с 00:00 по Москве · вчера {rub(m.yesterday.net)}</p>
              </div>
            </Card>
          </div>

          <Panel
            title="Выручка после комиссий"
            description="Все способы оплаты в рублях: Stars — по цене тарифа, TON — по зачисленным рублям. Дни — по московскому времени."
          >
            <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
              <div className="adm-seg" role="group" aria-label="Шаг графика">
                {GRAINS.map(([k, l]) => (
                  <Button key={k} variant="ghost" size="sm" aria-pressed={grain === k} onClick={() => { setGrain(k); setPicked(null); }}>{l}</Button>
                ))}
              </div>
              <div className="adm-seg flex-wrap" role="group" aria-label="Период">
                {RANGES.map(([k, l]) => (
                  <Button key={k} variant="ghost" size="sm" aria-pressed={range === k} onClick={() => { setRange(k); setPicked(null); }}>{l}</Button>
                ))}
              </div>
            </div>
            {custom && (
              <form
                className="flex flex-wrap items-end gap-2 mb-4"
                onSubmit={(e) => { e.preventDefault(); if (from && to) { setApplied({ from, to }); setPicked(null); } }}
              >
                <label className="text-xs text-muted-foreground space-y-1"><span className="block">С</span><Input type="date" value={from} max={to || undefined} onChange={(e) => setFrom(e.target.value)} /></label>
                <label className="text-xs text-muted-foreground space-y-1"><span className="block">По</span><Input type="date" value={to} min={from || undefined} onChange={(e) => setTo(e.target.value)} /></label>
                <Button type="submit" variant="outline" disabled={!from || !to}>Показать</Button>
                {!applied && <span className="text-xs text-muted-foreground">Пока показаны последние 14 дней.</span>}
              </form>
            )}
            {rows.length ? <MoneyChart rows={rows} grain={grain} picked={pick} onPick={setPicked} /> : <p className="text-sm text-muted-foreground">За этот период оплат нет.</p>}
          </Panel>

          <div className="adm-dash-grid2">
            <Card title="Платежей за день">
              <b className="adm-dash-big">{num(m.day.payments)}</b>
              <div className="adm-dash-foot"><p>{m.day.payers ? `заплатили ${num(m.day.payers)} чел.` : "сегодня оплат не было"} · вчера {num(m.yesterday.payments)}</p></div>
            </Card>
            <Card title="Средний чек (сегодня)">
              <b className="adm-dash-big">{m.day.avg == null ? "—" : rub(m.day.avg)}</b>
              <div className="adm-dash-foot"><p>{m.day.avg == null ? "Сегодня без успешных платежей" : "сумма платежей за сегодня ÷ их число"} · за 30 дней {m.mrr.avg == null ? "—" : rub(m.mrr.avg)}</p></div>
            </Card>
            {([
              ["Скользящие 7 дн.", m.rolling_7, "последние 7 × 24 часа"],
              ["Скользящие 30 дн.", m.rolling_30, "последние 30 × 24 часа"],
              ["Последние 7 дн. (календарь)", m.calendar_7, "сегодня и 6 полных дней до него"],
              ["Всё время", m.all_time, `с ${d(m.first_day).toLocaleDateString("ru-RU")}`],
            ] as [string, Data, string][]).map(([title, v, hint]) => (
              <Card key={title} title={title}>
                <Lines rows={[
                  ["Чистый доход", rub(v.net), true],
                  ["Комиссия", rub(v.fee)],
                  ["Платежей", num(v.payments)],
                ]} />
                <div className="adm-dash-foot"><p>{hint}</p></div>
              </Card>
            ))}
          </div>
        </>
      )}
    </div>
  );
}
