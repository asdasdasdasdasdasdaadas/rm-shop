// Finance «Метрики»: MRR, ARPPU, LTV, churn and payer retention cohorts, for all money or one currency (app/revenue.py).
import React, { useState } from "react";
import { Delta } from "@/components/widgets";
import { Choice, Empty, Failure, Loading, Panel, useNavigate } from "@/components/workspace";
import { Button } from "@/components/ui/button";
import { useHashParam, useResource, type Data } from "@/lib/api";

const CURRENCIES: [string, string][] = [
  ["all", "Все валюты, в рублях"],
  ["RUB", "Рубли"],
  ["XTR", "Telegram Stars"],
  ["TON", "TON"],
];
const GRAINS: [string, string][] = [
  ["month", "По месяцам"],
  ["week", "По неделям"],
];
const BASES: [string, string][] = [
  ["gross", "До комиссий"],
  ["net", "После комиссий"],
];
const COHORT_VIEWS: [string, string][] = [
  ["paid", "Платили снова, %"],
  ["used", "Пользовались VPN, %"],
  ["ltv", "Деньги на платящего"],
];

const num = (n: unknown) => Number(n || 0).toLocaleString("ru-RU");
const pct = (n: unknown) => (n == null ? "—" : `${String(n).replace(".", ",")}%`);

function amount(v: unknown, unit: string) {
  if (v == null) return "—";
  const n = Number(v);
  if (unit === "TON") return `${n.toLocaleString("ru-RU", { maximumFractionDigits: 4 })} TON`;
  if (unit === "Stars") return `${Math.round(n).toLocaleString("ru-RU")} Stars`;
  return `${Math.round(n).toLocaleString("ru-RU")} ₽`;
}

function Heat({ value, max, children, muted }: { value: number | null; max: number; children: React.ReactNode; muted?: boolean }) {
  const share = value == null || !max ? 0 : Math.min(1, value / max);
  return (
    <td
      className={"px-2 py-1.5 text-right tabular-nums text-xs adm-heat" + (muted ? " muted" : "")}
      style={value == null ? undefined : { background: `color-mix(in srgb, var(--primary) ${Math.round(8 + share * 62)}%, transparent)` }}
    >
      {children}
    </td>
  );
}

export function MetricsTab() {
  const [currency, setCurrency] = useHashParam("currency", "all");
  const [grain, setGrain] = useHashParam("grain", "month");
  const [basis, setBasis] = useHashParam("basis", "gross");
  const [view, setView] = useState("paid");
  const navigate = useNavigate();
  const res = useResource(`finance/metrics?currency=${currency || "all"}&grain=${grain || "month"}&basis=${basis || "gross"}`);
  const d = res.data;
  const period = grain === "week" ? "неделю" : "месяц";
  const controls = (
    <div className="flex flex-wrap items-center gap-3">
      <div className="w-60"><Choice label="Валюта" value={currency || "all"} onChange={(v) => setCurrency(v || "all")} options={CURRENCIES} /></div>
      <div className="w-48"><Choice label="Шаг" value={grain || "month"} onChange={(v) => setGrain(v || "month")} options={GRAINS} /></div>
      <div className="w-52"><Choice label="Суммы" value={basis || "gross"} onChange={(v) => setBasis(v || "gross")} options={BASES} /></div>
    </div>
  );
  if (res.error) return <div className="space-y-5">{controls}<Failure message={res.error} retry={res.reload} /></div>;
  if (!d) return <div className="space-y-5">{controls}<Loading /></div>;
  if (d.empty) return <div className="space-y-5">{controls}<Empty title="Оплат в этой валюте ещё не было" /></div>;
  const k: Data = d.kpi || {};
  const unit: string = d.unit;
  const series: Data[] = d.series || [];
  const net = d.basis === "net";
  const maxRev = Math.max(1, ...series.map((r) => Number(r.revenue || 0) + (net ? Number(r.fees || 0) : 0)));
  const methods: Data[] = d.methods || [];
  const methods30: Data = Object.fromEntries((d.methods_30 || []).map((m: Data) => [m.method, m]));
  const cohorts: Data[] = d.cohorts || [];
  const width = Math.max(0, ...cohorts.map((c) => c.cells.length));
  const cellValue = (c: Data) => (view === "paid" ? c.paid_pct : view === "used" ? c.used_pct : c.ltv);
  const maxCell = Math.max(1, ...cohorts.flatMap((c) => c.cells.filter((x: Data) => x.k > 0 || view === "ltv").map(cellValue).filter((v: unknown) => v != null)));
  return (
    <div className="space-y-5">
      {controls}
      <div className="adm-funnel-sum adm-churn-sum">
        <div>
          <small>MRR · 30 дней{net ? " · после комиссий" : ""}</small>
          <b>{amount(k.mrr, unit)} <Delta now={Number(k.mrr || 0)} prev={Number(k.mrr_prev || 0)} suffix="к прошлым 30 дням" /></b>
          <span>
            до этого {amount(k.mrr_prev, unit)}
            {k.mrr_autopay ? ` · автопополнения ${amount(k.mrr_autopay, "₽")} в месяц` : ""}
          </span>
        </div>
        <div>
          <small>ARPPU · 30 дней</small>
          <b>{amount(k.arppu_30, unit)}</b>
          <span>{num(k.payers_30)} платящих за 30 дней</span>
        </div>
        <div>
          <small>Отток платящих</small>
          <b>{pct(k.churn_pay)}</b>
          <span>
            не заплатили за следующий {period}; в среднем {pct(k.churn_pay_avg)}
            {k.churn_use != null ? ` · по использованию ${pct(k.churn_use)} (${k.churn_use_period})` : ""}
          </span>
        </div>
        <div>
          <small>LTV</small>
          <b>{amount(k.ltv_real, unit)}</b>
          <span>
            уже принёс платящий в среднем · {num(k.payers_all)} чел.
            {k.ltv_model ? ` · прогноз ${amount(k.ltv_model, unit)}` : ""}
          </span>
        </div>
      </div>
      {!d.fees_configured && (
        <p className="rounded-xl border p-4 text-sm text-muted-foreground">
          Комиссии платёжных систем не заданы: суммы до и после комиссий совпадают.{" "}
          <Button variant="link" className="p-0 h-auto" onClick={() => navigate("settings?section=fees")}>Указать комиссии →</Button>
        </p>
      )}
      <p className="text-xs text-muted-foreground">
        Комиссии платёжных систем: {amount(k.fees_30, unit)} за 30 дней, {amount(k.fees_all, unit)} за всё время
        {k.fee_share != null ? ` — ${pct(k.fee_share)} от оплаченного` : ""}. Заплатили {amount(k.gross_all, unit)}, дошло {amount(k.net_all, unit)}.
      </p>
      <p className="text-xs text-muted-foreground">
        Платили больше одного раза: {pct(k.repeat_share)} платящих. Всего {net ? "после комиссий" : "получено"} {amount(k.revenue_all, unit)}.
        {k.estimated ? ` У ${num(k.estimated)} старых оплат сумма взята из цены тарифа (≈).` : ""}
      </p>

      {(d.currencies || []).length > 0 && (
        <Panel title="По валютам" description="Сколько пришло в каждой валюте и сколько это в рублях. Stars пересчитаны по цене тарифа, TON — по зачисленным рублям.">
          <div className="relative w-full overflow-auto">
            <table className="w-full text-sm adm-funnel">
              <thead>
                <tr>
                  <th className="text-left px-3">Валюта</th>
                  <th className="text-right px-3">Платежей</th>
                  <th className="text-right px-3">Платящих</th>
                  <th className="text-right px-3">За 30 дней</th>
                  <th className="text-right px-3">За всё время</th>
                  <th className="text-right px-3">В рублях</th>
                  <th className="text-right px-3">Комиссии, ₽</th>
                  <th className="text-right px-3">Дошло, ₽</th>
                </tr>
              </thead>
              <tbody>
                {(d.currencies as Data[]).map((c) => (
                  <tr key={c.currency}>
                    <td className="px-3 py-2">{c.label}</td>
                    <td className="px-3 text-right tabular-nums">{num(c.payments)}</td>
                    <td className="px-3 text-right tabular-nums">{num(c.payers)}</td>
                    <td className="px-3 text-right tabular-nums">{amount(c.native_30, c.unit)}</td>
                    <td className="px-3 text-right tabular-nums">{amount(c.native, c.unit)}</td>
                    <td className="px-3 text-right tabular-nums">{amount(c.rub, "₽")}</td>
                    <td className="px-3 text-right tabular-nums">{amount(c.fee_rub, "₽")}</td>
                    <td className="px-3 text-right tabular-nums">{amount(c.net_rub, "₽")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}

      {methods.length > 0 && (
        <Panel
          title="Комиссии по способам оплаты"
          description="По ставкам из Настройки → Комиссии платёжных систем. Ставки текущие и применяются ко всем оплатам, старым тоже. Stars — разница между ценой тарифа и тем, что приносят звёзды при выводе."
          action={<Button variant="outline" size="sm" onClick={() => navigate("settings?section=fees")}>Ставки</Button>}
        >
          <div className="relative w-full overflow-auto">
            <table className="w-full text-sm adm-funnel">
              <thead>
                <tr>
                  <th className="text-left px-3">Способ</th>
                  <th className="text-right px-3">Платежей</th>
                  <th className="text-right px-3">Оплачено, ₽</th>
                  <th className="text-right px-3">Комиссии, ₽</th>
                  <th className="text-right px-3">Доля</th>
                  <th className="text-right px-3">Дошло, ₽</th>
                  <th className="text-right px-3">Комиссии за 30 дней</th>
                </tr>
              </thead>
              <tbody>
                {methods.map((m) => (
                  <tr key={m.method}>
                    <td className="px-3 py-2">{m.label}</td>
                    <td className="px-3 text-right tabular-nums">{num(m.payments)}</td>
                    <td className="px-3 text-right tabular-nums">{amount(m.gross, "₽")}</td>
                    <td className="px-3 text-right tabular-nums">{amount(m.fee, "₽")}</td>
                    <td className="px-3 text-right tabular-nums">{pct(m.share)}</td>
                    <td className="px-3 text-right tabular-nums">{amount(m.net, "₽")}</td>
                    <td className="px-3 text-right tabular-nums">{methods30[m.method] ? amount(methods30[m.method].fee, "₽") : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}

      <Panel
        title={grain === "week" ? "По неделям" : "По месяцам"}
        description="Новые — первая оплата в этом периоде; вернувшиеся — платили раньше. Отток по оплатам — платили в прошлом периоде и не заплатили в этом. Отток по использованию — платящие, кто был в сети или платил в прошлом периоде, а в этом не включал VPN и не платил."
      >
        <div className="relative w-full overflow-auto">
          <table className="w-full text-sm adm-funnel">
            <thead>
              <tr>
                <th className="text-left px-3">Период</th>
                <th className="text-left px-3 min-w-[160px]">{net ? "Выручка после комиссий" : "Выручка"}</th>
                <th className="text-right px-3">Комиссии</th>
                <th className="text-right px-3">Платящих</th>
                <th className="text-right px-3">Новые / вернулись</th>
                <th className="text-right px-3">ARPPU</th>
                <th className="text-right px-3">Отток по оплатам</th>
                <th className="text-right px-3">По использованию</th>
              </tr>
            </thead>
            <tbody>
              {series.map((r) => (
                <tr key={r.period} className={r.partial ? "text-muted-foreground" : ""}>
                  <td className="px-3 py-2 whitespace-nowrap">{r.label}{r.partial ? " · идёт" : ""}</td>
                  <td className="px-3">
                    <div className="flex items-center gap-3">
                      <div className="adm-funnel-bar"><i style={{ width: `${(Number(r.revenue || 0) / maxRev) * 100}%` }} /></div>
                      <span className="tabular-nums whitespace-nowrap w-24 text-right">{amount(r.revenue, unit)}</span>
                    </div>
                  </td>
                  <td className="px-3 text-right tabular-nums">{amount(r.fees, unit)}</td>
                  <td className="px-3 text-right tabular-nums">{num(r.payers)}</td>
                  <td className="px-3 text-right tabular-nums">{num(r.new)} / {num(r.returning)}</td>
                  <td className="px-3 text-right tabular-nums">{amount(r.arppu, unit)}</td>
                  <td className="px-3 text-right tabular-nums" title={r.churned_pay != null ? `${r.churned_pay} чел.` : undefined}>{pct(r.churn_pay)}</td>
                  <td className="px-3 text-right tabular-nums" title={r.base_use ? `${r.churned_use} из ${r.base_use}` : "дни в сети за этот период не собирались"}>{pct(r.churn_use)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel
        title="Когорты платящих"
        description={`Строка — люди, впервые заплатившие${currency !== "all" ? " в этой валюте" : ""} в этот ${period}; столбец — сколько ${grain === "week" ? "недель" : "месяцев"} спустя. Последний столбец каждой строки — период, который ещё идёт.`}
        action={<div className="w-56"><Choice label="Показать" value={view} onChange={(v) => setView(v || "paid")} options={COHORT_VIEWS} /></div>}
      >
        <div className="relative w-full overflow-auto">
          <table className="text-sm adm-funnel adm-cohorts">
            <thead>
              <tr>
                <th className="text-left px-3">Первая оплата</th>
                <th className="text-right px-3">Людей</th>
                {Array.from({ length: width }, (_, i) => (
                  <th key={i} className="text-right px-2">{i === 0 ? "сразу" : `+${i}`}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {cohorts.map((c) => (
                <tr key={c.period}>
                  <td className="px-3 py-1.5 whitespace-nowrap">{c.label}</td>
                  <td className="px-3 text-right tabular-nums">{num(c.size)}</td>
                  {Array.from({ length: width }, (_, i) => {
                    const x: Data | undefined = c.cells[i];
                    if (!x) return <td key={i} />;
                    const v = cellValue(x);
                    const first = x.k === 0 && view !== "ltv";
                    return (
                      <Heat key={i} value={first ? null : v} max={maxCell} muted={x.partial}>
                        <span title={view === "ltv" ? undefined : `${view === "paid" ? x.paid : x.used ?? "—"} из ${c.size}`}>
                          {v == null ? "·" : view === "ltv" ? amount(v, unit) : pct(v)}
                        </span>
                      </Heat>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="text-xs text-muted-foreground mt-3">
          {view === "used"
            ? `«·» — дни в сети за этот период ещё не собирались${d.online_since ? ` (собираются с ${new Date(d.online_since).toLocaleDateString("ru-RU")})` : ""}. Пользовался — был в сети или платил.`
            : view === "ltv"
              ? "Сколько в среднем принёс один человек из когорты к концу этого периода, считая все его оплаты."
              : "Баланс можно пополнить сразу на несколько месяцев, поэтому «не платил снова» ещё не значит «ушёл» — смотрите и «Пользовались VPN»."}
        </p>
      </Panel>
      <ul className="text-xs text-muted-foreground space-y-1 list-disc pl-5">
        <li>MRR — сколько пришло за последние 30 дней. Подписки у сервиса нет, поэтому это выручка, а не обязательные платежи; обязательная часть — автопополнения.</li>
        <li>Прогноз LTV — средний ARPPU за 3 последних полных периода, делённый на средний отток по оплатам за них. Пока платящих мало, цифра скачет.</li>
        <li>В «Все валюты» каждая оплата в рублях: сумма зачисления для ₽ и TON, цена тарифа для Stars.</li>
        <li>«После комиссий» — каждая оплата за вычетом комиссии своего способа оплаты; так же считаются ARPPU, LTV, когорты и автопополнения (по ставке СБП).</li>
      </ul>
    </div>
  );
}
