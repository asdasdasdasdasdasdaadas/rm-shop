// «Лиды»: who of the non-payers is about to buy, and which payers may not renew — each with the signals behind
// the score, the group as a list in «Пользователи», and a check of the score against what really happened.
import React from "react";
import { Button } from "@/components/ui/button";
import { Empty, Failure, Loading, Panel, useNavigate } from "@/components/workspace";
import { qs, useResource, type Data } from "@/lib/api";
import { Users } from "lucide-react";

const num = (n: unknown) => Number(n || 0).toLocaleString("ru-RU");
const day = (v: unknown) =>
  v ? new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow", day: "numeric", month: "long" }).format(new Date(String(v))) : "";
const name = (r: Data) => r.first_name || (r.username ? "@" + r.username : String(r.telegram_id));

export const LEVEL_TONE: Data = { hot: "red", warm: "amber", cold: "slate", high: "red", mid: "amber", low: "green" };

export function ScoreBadge({ score, level }: { score: number; level: string }) {
  return <span className={"adm-lead-score " + (LEVEL_TONE[level] || "slate")}>{score}</span>;
}

export function Signals({ items, max }: { items: Data[]; max?: number }) {
  const list = max ? items.slice(0, max) : items;
  return (
    <ul className="adm-lead-signals">
      {list.map((s, i) => (
        <li key={i} className={s.points < 0 ? "minus" : ""}>
          <span>{s.text}</span>
          <b>{s.points > 0 ? "+" : "−"}{Math.abs(s.points)}</b>
        </li>
      ))}
      {max && items.length > max && <li className="more">ещё {items.length - max}</li>}
    </ul>
  );
}

function Block({ d, kind, hitLabel, hitWindow }: { d: Data; kind: "intent" | "risk"; hitLabel: string; hitWindow: string }) {
  const navigate = useNavigate();
  const levels: Data[] = d.levels || [];
  const openLevel = (l: Data) => navigate("users?" + qs({ lead: l.key, lead_label: l.label }));
  const openUser = (r: Data) => navigate("users?" + qs({ q: String(r.telegram_id), open: String(r.telegram_id) }));
  const acc: Data[] = d.accuracy || [];
  const checked = acc.some((a) => a.people > 0);
  return (
    <div className="space-y-4">
      <div className="adm-funnel-sum adm-lead-sum">
        {levels.map((l) => (
          <button type="button" key={l.key} onClick={() => openLevel(l)} disabled={!l.count} className={"tone-" + (LEVEL_TONE[l.key] || "")}>
            <small>{l.label}</small>
            <b>{num(l.count)}</b>
            <span>{l.key === "cold" || l.key === "low" ? `меньше ${levels[levels.length - 2]?.min}` : `от ${l.min} баллов`} · список →</span>
          </button>
        ))}
      </div>
      {(d.signals || []).length > 0 && (
        <p className="text-sm">
          <span className="text-muted-foreground">Чаще всего у группы «{levels[0]?.label}»: </span>
          {(d.signals as Data[]).map((s) => `${s.text.charAt(0).toLowerCase() + s.text.slice(1)} (${s.count})`).join(", ")}.
        </p>
      )}
      {!d.top?.length ? (
        <Empty title="Пока никого" description="Здесь появятся люди, как только у них будут сигналы." />
      ) : (
        <div className="relative w-full overflow-auto">
          <table className="w-full text-sm adm-funnel">
            <thead>
              <tr>
                <th className="text-left px-3">Клиент</th>
                <th className="text-right px-3">Баллы</th>
                <th className="text-left px-3">Почему</th>
                <th className="text-right px-3">{kind === "risk" ? "Баланс" : "В сети"}</th>
              </tr>
            </thead>
            <tbody>
              {(d.top as Data[]).slice(0, 25).map((r) => (
                <tr key={r.telegram_id} className="cursor-pointer" onClick={() => openUser(r)}>
                  <td className="px-3 py-2 align-top">
                    <div className="font-medium">{name(r)}</div>
                    <div className="text-xs text-muted-foreground">{r.username ? "@" + r.username + " · " : ""}{r.telegram_id}</div>
                  </td>
                  <td className="px-3 py-2 text-right align-top"><ScoreBadge score={r.score} level={r.level} /></td>
                  <td className="px-3 py-2 adm-churn-reason min-w-[200px]"><Signals items={r.signals} max={4} /></td>
                  <td className="px-3 py-2 text-right align-top text-xs tabular-nums whitespace-nowrap">
                    {kind === "risk"
                      ? <>{num(r.balance_rub)} ₽{r.days_left != null && <div className="text-muted-foreground">≈ {String(r.days_left).replace(".", ",")} дн.</div>}</>
                      : r.last_online ? day(r.last_online) : "не был"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {d.total > 25 && <p className="text-xs text-muted-foreground mt-2 px-3">Показаны 25 с самыми высокими баллами. Остальные — по кнопкам групп выше.</p>}
        </div>
      )}
      <div className="adm-lead-check">
        <div className="font-medium text-sm">Проверка оценки</div>
        {checked ? (
          <>
            <p className="text-xs text-muted-foreground">
              Оценки прошлых дней сравнены с тем, что случилось потом: {hitLabel} {hitWindow}. Чем больше разница между группами, тем точнее оценка.
            </p>
            <div className="adm-lead-acc">
              {acc.map((a) => (
                <div key={a.key}>
                  <span>{a.label}</span>
                  <b>{a.people ? `${Math.round((a.hit / a.people) * 100)}%` : "—"}</b>
                  <small>{num(a.hit)} из {num(a.people)}</small>
                </div>
              ))}
            </div>
          </>
        ) : (
          <p className="text-xs text-muted-foreground">
            Оценки сохраняются раз в день. Через {hitWindow.replace("за ", "")} здесь будет видно, сколько людей из каждой группы на самом деле {hitLabel.replace("сколько ", "")}.
          </p>
        )}
      </div>
    </div>
  );
}

export function LeadsTab() {
  const res = useResource("statistics/leads");
  const d = res.data;
  if (res.error) return <Failure message={res.error} retry={res.reload} />;
  if (!d) return <Loading />;
  return (
    <div className="space-y-5">
      <p className="text-sm text-muted-foreground max-w-3xl">
        Баллы — сумма понятных сигналов: что человек делал и чего не делал. Нажмите на клиента, чтобы открыть его карточку
        и полную историю событий, или на группу — чтобы открыть всех её людей списком.
      </p>
      <Panel
        title="Намерение купить"
        description={`Ещё не платили и не ушли: ${num(d.intent?.total)} чел. Чем выше баллы, тем ближе человек к первой оплате.`}
      >
        <Block d={d.intent || {}} kind="intent" hitLabel="сколько оплатили" hitWindow="за 7 дней" />
      </Panel>
      <Panel
        title="Риск непродления"
        description={`Платили и ещё пользуются: ${num(d.risk?.total)} чел. Чем выше баллы, тем вероятнее, что не пополнят снова.`}
      >
        <Block d={d.risk || {}} kind="risk" hitLabel="сколько перестали пользоваться и не пополнили" hitWindow="за 14 дней" />
      </Panel>
      <ul className="text-xs text-muted-foreground space-y-1 list-disc pl-5">
        {d.unreachable > 0 && <li>Ещё {num(d.unreachable)} неплативших заблокировали бота — до них не достучаться, в оценку они не входят.</li>}
        {d.tracking?.events && <li>Открытие экранов оплаты в кабинете и меню оплаты в боте записывается с {day(d.tracking.events)}; созданные счета — за всё время.</li>}
        <li>Платившие без баланса и без VPN больше 30 дней считаются ушедшими — они во вкладке «Почему уходят».</li>
      </ul>
    </div>
  );
}

const dayKey = (v: string) =>
  new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow", day: "numeric", month: "long", year: "numeric" }).format(new Date(v));
const clock = (v: string) =>
  new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow", hour: "2-digit", minute: "2-digit" }).format(new Date(v));

/** «История» in the client card: the score with its signals, then every event, grouped by Moscow day. */
export function UserTimeline({ telegramId }: { telegramId: number }) {
  const res = useResource(`users/${telegramId}/timeline`);
  const [group, setGroup] = React.useState("all");
  const d = res.data;
  if (res.error) return <Failure message={res.error} retry={res.reload} />;
  if (!d) return <Loading />;
  const sc: Data | null = d.score;
  const items: Data[] = (d.items || []).filter((e: Data) => group === "all" || e.group === group);
  const days: [string, Data[]][] = [];
  for (const e of items) {
    const k = dayKey(e.at);
    if (days.length && days[days.length - 1][0] === k) days[days.length - 1][1].push(e);
    else days.push([k, [e]]);
  }
  return (
    <div className="space-y-4">
      {sc ? (
        <section className="adm-uc-card space-y-3">
          <div className="adm-uc-line">
            <span>
              {sc.kind === "intent" ? "Намерение купить" : "Риск непродления"} · {sc.level_label}
              <small className="adm-uc-hint block">
                {sc.kind === "intent" ? "чем больше баллов, тем ближе к первой оплате" : "чем больше баллов, тем вероятнее, что не пополнит"}
              </small>
            </span>
            <ScoreBadge score={sc.score} level={sc.level} />
          </div>
          {sc.signals?.length ? <Signals items={sc.signals} /> : <p className="text-xs text-muted-foreground">Сигналов пока нет.</p>}
        </section>
      ) : (
        <p className="text-xs text-muted-foreground">
          Без оценки: человек заблокировал бота, давно ушёл или заблокирован администратором.
        </p>
      )}
      <div className="adm-tl-filters">
        <button type="button" className={group === "all" ? "on" : ""} onClick={() => setGroup("all")}>Все · {d.total}</button>
        {(d.groups as Data[]).filter((g) => g.count).map((g) => (
          <button type="button" key={g.key} className={group === g.key ? "on" : ""} onClick={() => setGroup(g.key)}>
            {g.label} · {g.count}
          </button>
        ))}
      </div>
      {!items.length ? (
        <Empty title="Событий нет" />
      ) : (
        days.map(([k, list]) => (
          <div key={k}>
            <div className="adm-tl-day">{k}</div>
            <ul className="adm-tl">
              {list.map((e, i) => (
                <li key={i} className={[e.tone, "g-" + e.group].filter(Boolean).join(" ")}>
                  <time>{clock(e.at)}</time>
                  <i className={"g-" + e.group} />
                  <div>
                    <span>{e.title}</span>
                    {e.detail && <small>{e.detail}</small>}
                  </div>
                </li>
              ))}
            </ul>
          </div>
        ))
      )}
      {d.total > (d.items || []).length && (
        <p className="text-xs text-muted-foreground">Показаны последние {(d.items || []).length} из {d.total} событий.</p>
      )}
      <p className="text-xs text-muted-foreground">
        Неоплаченные счета хранятся неделю, операции по балансу и закрытые обращения — около месяца; даты регистрации,
        подарка, подключения и первой оплаты хранятся всегда.
      </p>
    </div>
  );
}
