import React from "react";
import { Button } from "@/components/ui/button";
import { Choice, Empty, Failure, Loading, Panel, useNavigate } from "@/components/workspace";
import { money, qs, useHashParam, useResource, type Data } from "@/lib/api";
import { Users } from "lucide-react";

const num = (n: unknown) => Number(n || 0).toLocaleString("ru-RU");
const pct = (n: unknown) => `${String(Number(n || 0)).replace(".", ",")}%`;
const hours = (h: unknown) => {
  if (h == null) return "—";
  const v = Number(h);
  if (v < 1) return `${Math.max(1, Math.round(v * 60))} мин`;
  if (v < 48) return `${Math.round(v)} ч`;
  return `${String(Math.round((v / 24) * 10) / 10).replace(".", ",")} дн.`;
};
const SOURCES: [string, string][] = [
  ["all", "Все источники"],
  ["ads", "Реклама"],
  ["referral", "Приглашения"],
  ["organic", "Сами пришли"],
];

function Bar({ share, tone }: { share: number; tone?: string }) {
  return (
    <div className="flex items-center gap-3 min-w-[120px]">
      <div className="adm-funnel-bar">
        <i style={{ width: `${Math.min(100, Math.max(share, share > 0 ? 1 : 0))}%`, ...(tone ? { background: tone } : {}) }} />
      </div>
      <span className="w-12 text-right tabular-nums">{pct(share)}</span>
    </div>
  );
}

const details = (r: Data) =>
  r.count
    ? [
        ...(r.platforms || []).map(([n, c]: [string, number]) => `${n} ${c}`),
        ...(r.clients?.length ? ["приложения: " + r.clients.map(([n, c]: [string, number]) => `${n} ${c}`).join(", ")] : []),
        ...(r.blocked && !String(r.key).endsWith("blocked") ? [`заблокировали бота ${r.blocked}`] : []),
        ...(r.complained ? [`писали в поддержку ${r.complained}`] : []),
      ].join(" · ")
    : "";

/** One reason per person who stopped; the count opens those people in «Пользователи». */
function Reasons({ rows, base, baseLabel, days, source, quiet }: {
  rows: Data[]; base: number; baseLabel: string; days: string; source: string; quiet: string[];
}) {
  const navigate = useNavigate();
  const open = (r: Data) =>
    navigate("users?" + qs({ churn: r.key, churn_days: days, churn_source: source, churn_label: r.label }));
  const lost = rows.filter((r) => !quiet.includes(r.key));
  const worst = [...lost].sort((a, b) => b.count - a.count)[0];
  if (!base) return <Empty title="Таких людей нет" description="В этом периоде никто не остановился на этом этапе." />;
  return (
    <div className="space-y-3">
      {worst && worst.count > 0 && (
        <p className="text-sm">
          Чаще всего: <b>{worst.label}</b> — {num(worst.count)} из {num(base)} {baseLabel} ({pct(worst.share)}).
        </p>
      )}
      <div className="relative w-full overflow-auto">
        <table className="w-full text-sm adm-funnel">
          <thead>
            <tr>
              <th className="text-left px-3">Причина</th>
              <th className="text-right px-3">Людей</th>
              <th className="text-left px-3 w-[24%]">Доля</th>
              <th className="px-3" />
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.key} className={(r === worst ? "worst " : "") + (quiet.includes(r.key) ? "text-muted-foreground" : "")}>
                <td className="px-3 py-2 adm-churn-reason min-w-[200px]">
                  <div className="font-medium">{r.label}</div>
                  <div className="text-xs text-muted-foreground">{r.hint}</div>
                  {details(r) && <div className="text-xs mt-1">{details(r)}</div>}
                </td>
                <td className="px-3 text-right tabular-nums">{num(r.count)}</td>
                <td className="px-3"><Bar share={Number(r.share || 0)} tone={quiet.includes(r.key) ? "var(--muted-foreground)" : undefined} /></td>
                <td className="px-3 text-right">
                  {r.count > 0 && (
                    <Button variant="ghost" size="sm" onClick={() => open(r)} aria-label={`Открыть список: ${r.label}`}>
                      <Users className="size-4" /> Список
                    </Button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Segments({ rows, title }: { rows: Data[]; title: string }) {
  return (
    <div className="relative w-full overflow-auto">
      <table className="w-full text-sm adm-funnel">
        <thead>
          <tr>
            <th className="text-left px-3">{title}</th>
            <th className="text-right px-3">Пришли</th>
            <th className="text-right px-3">Подарок</th>
            <th className="text-right px-3">Устройство</th>
            <th className="text-right px-3">Подключились</th>
            <th className="text-right px-3">Оплатили</th>
            <th className="text-right px-3">Повторно</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.name}>
              <td className="px-3 py-2">{r.name}</td>
              <td className="px-3 text-right tabular-nums">{num(r.users)}</td>
              <td className="px-3 text-right tabular-nums">{num(r.gift)}</td>
              <td className="px-3 text-right tabular-nums">{num(r.device)}</td>
              <td className="px-3 text-right tabular-nums">{num(r.online)} · {pct(r.online_pct)}</td>
              <td className="px-3 text-right tabular-nums"><b>{num(r.paid)} · {pct(r.paid_pct)}</b></td>
              <td className="px-3 text-right tabular-nums">{num(r.repeat)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const PERIODS: [string, string][] = [
  ["7", "Пришли за 7 дней"],
  ["30", "Пришли за 30 дней"],
  ["90", "Пришли за 90 дней"],
  ["365", "Пришли за год"],
];

export function ChurnTab({ days, setDays }: { days: string; setDays: (v: string) => void }) {
  const [source, setSource] = useHashParam("source", "all");
  const res = useResource(`statistics/churn?days=${days}&source=${source || "all"}`);
  const d = res.data;
  if (res.error) return <Failure message={res.error} retry={res.reload} />;
  if (!d) return <Loading />;
  const steps: Data[] = d.steps || [];
  const worstStep = [...steps].filter((s) => s.lost > 0).sort((a, b) => b.lost - a.lost)[0];
  const end: Data = d.after_end || {};
  const endSteps: [string, number][] = [
    ["Подарок закончился", end.ended],
    ["Получили напоминание", end.reminded],
    ["Нажали кнопку в напоминании", end.clicked],
    ["Открыли оплату", end.checkout],
    ["Оплатили после конца подарка", end.paid_after],
  ];
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-3">
        <div className="w-56">
          <Choice label="Период" value={days} onChange={(v) => setDays(v || "30")} options={PERIODS} />
        </div>
        <div className="w-56">
          <Choice label="Источник" value={source} onChange={(v) => setSource(v || "all")} options={SOURCES} />
        </div>
        <p className="text-sm text-muted-foreground max-w-2xl">
          Все, кто пришёл за период, и где каждый остановился. У каждого ушедшего ровно одна причина — первая подходящая.
          «Список» открывает этих людей.
        </p>
      </div>

      {!d.users ? (
        <Empty title="За период никто не пришёл" description="Выберите период подлиннее." />
      ) : (
        <>
          <div className="adm-funnel-sum adm-churn-sum">
            <div><small>Запустили бота</small><b>{num(d.users)}</b><span>за период</span></div>
            <div><small>Не подключились</small><b>{num(d.not_online)}</b><span>{pct(Math.round((d.not_online / d.users) * 1000) / 10)} от пришедших</span></div>
            <div><small>Подключились, не платят</small><b>{num(d.online_unpaid)}</b><span>из них с балансом — {num((d.pay || []).find((r: Data) => r.key === "p_balance")?.count)}</span></div>
            <div><small>Оплатили</small><b>{num(d.payers)}</b><span>{money(d.paid_rub)}</span></div>
          </div>

          <Panel title="Воронка" description="Шаг считает всех, кто дошёл до него или дальше. «Ушли» — разница с прошлым шагом.">
            <div className="relative w-full overflow-auto">
              <table className="w-full text-sm adm-funnel">
                <thead>
                  <tr>
                    <th className="text-left px-3">Шаг</th>
                    <th className="text-right px-3">Людей</th>
                    <th className="text-left px-3 w-[36%]">От запустивших</th>
                    <th className="text-right px-3">С прошлого шага</th>
                    <th className="text-right px-3">Ушли</th>
                  </tr>
                </thead>
                <tbody>
                  {steps.map((s) => (
                    <tr key={s.key} className={s === worstStep ? "worst" : ""}>
                      <td className="px-3 py-2">{s.label}</td>
                      <td className="px-3 text-right tabular-nums">{num(s.count)}</td>
                      <td className="px-3"><Bar share={Number(s.share || 0)} /></td>
                      <td className="px-3 text-right tabular-nums">{s.conv == null ? "—" : pct(s.conv)}</td>
                      <td className="px-3 text-right tabular-nums">
                        {s.lost > 0 ? <span className="text-destructive">−{num(s.lost)}</span> : <span className="text-muted-foreground">—</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Panel>

          <Panel
            title="Почему не подключились"
            description={`Запустили бота, но к VPN так и не вышли — ${num(d.not_online)} чел. Пришедшие меньше ${d.fresh_hours} ч назад показаны отдельно серым.`}
          >
            <Reasons rows={d.connect || []} base={d.not_online} baseLabel="не подключившихся" days={days} source={source} quiet={["c_fresh"]} />
          </Panel>

          <Panel
            title="Почему подключились, но не заплатили"
            description={`Были в VPN хотя бы раз и ни разу не оплатили — ${num(d.online_unpaid)} чел. Те, у кого ещё есть деньги, показаны серым.`}
          >
            <Reasons rows={d.pay || []} base={d.online_unpaid} baseLabel="не заплативших" days={days} source={source} quiet={["p_balance"]} />
          </Panel>

          <div className="grid gap-5 lg:grid-cols-2">
            <Panel title="После конца подарка" description="Что случилось с теми, у кого кончился подарок и они ещё не платили.">
              <div className="space-y-2">
                {endSteps.map(([label, n], i) => (
                  <div key={label} className="grid grid-cols-[1fr_auto] gap-2 items-center text-sm">
                    <span>{label}</span>
                    <b className="tabular-nums">{num(n)}{i > 0 && end.ended ? <span className="text-muted-foreground font-normal"> · {pct(Math.round((Number(n || 0) / end.ended) * 1000) / 10)}</span> : null}</b>
                  </div>
                ))}
                <p className="text-xs text-muted-foreground pt-2">Заблокировали бота после конца подарка: {num(end.blocked)}.</p>
              </div>
            </Panel>
            <Panel title="Сколько пользовались до ухода" description="Трафик за всё время: те, кто подключился и не заплатил (кончились деньги), против плативших.">
              <table className="w-full text-sm">
                <thead>
                  <tr className="text-muted-foreground"><th className="text-left py-1">Трафик</th><th className="text-right">Не заплатили</th><th className="text-right">Платили</th></tr>
                </thead>
                <tbody>
                  {(d.usage || []).map((r: Data) => (
                    <tr key={r.key}><td className="py-1">{r.label}</td><td className="text-right tabular-nums">{num(r.unpaid)}</td><td className="text-right tabular-nums">{num(r.paid)}</td></tr>
                  ))}
                </tbody>
              </table>
              <p className="text-xs text-muted-foreground pt-3">
                Дней в сети у не заплативших: {(d.usage_days || []).map((r: Data) => `${r.label} — ${num(r.count)}`).join(", ")}.
              </p>
            </Panel>
          </div>

          <Panel title="Сколько времени занимает каждый шаг" description="Медиана среди тех, кто прошёл оба шага.">
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
              {(d.timing || []).map((t: Data) => (
                <div key={t.label} className="rounded-lg border p-3">
                  <div className="text-xs text-muted-foreground">{t.label}</div>
                  <div className="text-xl font-medium tabular-nums">{hours(t.median_hours)}</div>
                  <div className="text-xs text-muted-foreground">{num(t.people)} чел.</div>
                </div>
              ))}
            </div>
          </Panel>

          <Panel title="Откуда пришли" description="Та же воронка по источнику: видно, какой источник приводит платящих.">
            <Segments rows={d.by_source || []} title="Источник" />
          </Panel>
          <Panel title="Какое устройство" description="По платформе первого устройства. «Без устройства» — не дошли до него.">
            <Segments rows={d.by_platform || []} title="Платформа" />
          </Panel>

          {(d.notes || []).length > 0 && (
            <div className="text-xs text-muted-foreground space-y-1">
              {(d.notes || []).map((n: Data) => (
                <p key={n.key}>
                  С {new Date(n.since).toLocaleDateString("ru-RU")}: {n.text}
                </p>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}
