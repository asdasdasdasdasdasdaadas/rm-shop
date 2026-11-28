// «Логи активности»: what people did in the bot, the cabinet and at payment, and what admins did (app/activity.py).
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Choice, DataTable, Empty, Failure, Pager, Panel, useNavigate } from "@/components/workspace";
import { qs, useHashParam, useResource, type Data } from "@/lib/api";
import { RefreshCw, User, Shield, X } from "lucide-react";

const GROUPS: [string, string][] = [
  ["", "Все события"],
  ["bot", "Действия в боте"],
  ["cab", "Кабинет"],
  ["pay", "Оплаты"],
  ["support", "Поддержка"],
  ["admin", "Админ-действия"],
];
const GROUP_TONE: Record<string, string> = { bot: "blue", cab: "violet", pay: "green", support: "amber", admin: "red" };
const stamp = (v: string) =>
  new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  }).format(new Date(v));

function Person({ id, username, name, admin, onOpen }: { id?: number | null; username?: string; name?: string; admin?: boolean; onOpen: (id: number) => void }) {
  if (!id) {
    return admin ? (
      <span className="adm-act-who"><Shield className="size-3.5" /><span><b>Админ-панель</b></span></span>
    ) : (
      <span className="text-muted-foreground">—</span>
    );
  }
  return (
    <button type="button" className="adm-act-who" onClick={() => onOpen(id)}>
      {admin ? <Shield className="size-3.5" /> : <User className="size-3.5" />}
      <span>
        <b>{name || (username ? "@" + username : String(id))}</b>
        <small>{username && name ? "@" + username + " · " : ""}ID {id}</small>
      </span>
    </button>
  );
}

export function ActivityPage() {
  const navigate = useNavigate();
  const [user, setUser] = useHashParam("user", "");
  const [group, setGroup] = useHashParam("group", "");
  const [kind, setKind] = useHashParam("kind", "");
  const [from, setFrom] = useHashParam("from", "");
  const [to, setTo] = useHashParam("to", "");
  const [order, setOrder] = useHashParam("order", "desc");
  const [page, setPage] = useState(1);
  const [draft, setDraft] = useState(user);
  const res = useResource(`activity?${qs({ user, group, kind, from, to, order, page: String(page), limit: "50" })}`);
  const d = res.data;
  const open = (id: number) => navigate("client?" + qs({ id: String(id) }));
  const reset = (fn: (v: string) => void) => (v: string) => { fn(v); setPage(1); };
  const filtered = !!(user || group || kind || from || to);
  return (
    <div className="space-y-5">
      <Panel title="Фильтры" description="События за последние дни: бот, кабинет, оплаты, поддержка и действия администраторов. Время московское.">
        <form
          className="flex flex-wrap items-end gap-2"
          onSubmit={(e) => { e.preventDefault(); setUser(draft.trim()); setPage(1); }}
        >
          <label className="text-xs text-muted-foreground space-y-1 grow min-w-[220px]">
            <span className="block">Пользователь</span>
            <Input value={draft} placeholder="ID или @username" title="Ищет и того, кто действовал, и того, кого действие касалось" onChange={(e) => setDraft(e.target.value)} />
          </label>
          <div className="w-52"><Choice label="Тип событий" value={group} onChange={reset(setGroup)} options={GROUPS} /></div>
          <label className="text-xs text-muted-foreground space-y-1"><span className="block">С</span><Input type="date" value={from} max={to || undefined} onChange={(e) => reset(setFrom)(e.target.value)} /></label>
          <label className="text-xs text-muted-foreground space-y-1"><span className="block">По</span><Input type="date" value={to} min={from || undefined} onChange={(e) => reset(setTo)(e.target.value)} /></label>
          <Button type="submit">Применить</Button>
        </form>
        <div className="flex flex-wrap items-center justify-between gap-3 mt-4">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="text-muted-foreground">Всего</span>
            <b className="tabular-nums">{d ? Number(d.total).toLocaleString("ru-RU") : "…"}</b>
            {kind && (
              <Button variant="secondary" size="sm" onClick={() => reset(setKind)("")}>
                Событие: <code className="text-xs">{kind}</code> <X className="size-3" />
              </Button>
            )}
            {filtered && (
              <Button variant="ghost" size="sm" onClick={() => { setUser(""); setDraft(""); setGroup(""); setKind(""); setFrom(""); setTo(""); setPage(1); }}>
                Сбросить всё
              </Button>
            )}
          </div>
          <Button variant="ghost" size="sm" disabled={res.loading} onClick={() => void res.reload()}>
            <RefreshCw className={res.loading ? "animate-spin" : undefined} /> Обновить
          </Button>
        </div>
      </Panel>
      {res.error ? (
        <Failure message={res.error} retry={res.reload} />
      ) : (
        <>
          <DataTable
            loading={res.loading}
            tableClass="adm-act"
            rows={d?.items || []}
            empty={<Empty title={filtered ? "Под фильтры ничего не подошло" : "Событий пока нет"} />}
            columns={[
              {
                key: "at",
                label: (
                  <button type="button" className="adm-act-sort" onClick={() => reset(setOrder)(order === "desc" ? "asc" : "desc")}>
                    Дата · МСК {order === "desc" ? "↓" : "↑"}
                  </button>
                ),
                sortDirection: order === "desc" ? "descending" : "ascending",
                cell: (r: Data) => <span className="tabular-nums whitespace-nowrap">{stamp(r.at)}</span>,
              },
              {
                key: "title",
                label: "Событие",
                cell: (r: Data) => (
                  <div className="space-y-1">
                    <div className="flex items-center gap-2">
                      <i className={"adm-act-dot " + (GROUP_TONE[r.group] || "")} />
                      <span>{r.title}</span>
                    </div>
                    <button type="button" className="adm-act-kind" title="Показать только такие события" onClick={() => reset(setKind)(r.kind)}>
                      {r.kind}
                    </button>
                  </div>
                ),
              },
              {
                key: "user",
                label: "Пользователь",
                cell: (r: Data) => (
                  <Person id={r.telegram_id} username={r.username} name={r.first_name} admin={r.actor !== "user"} onOpen={open} />
                ),
              },
              {
                key: "target",
                label: "Цель",
                cell: (r: Data) => <Person id={r.target_id} username={r.target_username} name={r.target_first_name} onOpen={open} />,
              },
              {
                key: "detail",
                label: "Подробности",
                cell: (r: Data) => <span className="text-xs text-muted-foreground break-words">{r.detail || "—"}</span>,
              },
            ]}
          />
          {d && <Pager page={page} total={d.total} limit={d.limit} onChange={setPage} />}
          {d && (
            <p className="text-xs text-muted-foreground">
              <Badge variant="outline" className="mr-2">хранение</Badge>
              Нажатия, команды, поддержка и админ-действия хранятся {d.keep_days} дн.; экраны оплаты в кабинете и счета — всегда.
              Тексты сообщений в журнал не попадают — только их длина; пароли и токены из запросов панели не записываются.
            </p>
          )}
        </>
      )}
    </div>
  );
}

/** One client's events on the client page: what they did and what admins did to them. */
export function UserActivity({ telegramId, navigate }: { telegramId: number; navigate: (p: string) => void }) {
  const [group, setGroup] = useState(""), [page, setPage] = useState(1);
  const res = useResource(`activity?${qs({ user: String(telegramId), group, page: String(page), limit: "25" })}`);
  const d = res.data;
  const open = (id: number) => id !== telegramId && navigate("client?" + qs({ id: String(id) }));
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div className="w-52"><Choice label="Тип событий" value={group} onChange={(v) => { setGroup(v); setPage(1); }} options={GROUPS} /></div>
        <div className="flex items-center gap-2">
          <Button variant="ghost" size="sm" onClick={() => navigate("activity?" + qs({ user: String(telegramId) }))}>Все логи</Button>
          <Button variant="ghost" size="sm" disabled={res.loading} onClick={() => void res.reload()}>
            <RefreshCw className={res.loading ? "animate-spin" : undefined} />
          </Button>
        </div>
      </div>
      {res.error ? (
        <Failure message={res.error} retry={res.reload} />
      ) : (
        <>
          <DataTable
            loading={res.loading}
            tableClass="adm-act"
            rows={d?.items || []}
            empty={<Empty title="Событий пока нет" />}
            columns={[
              { key: "at", label: "Дата · МСК", cell: (r: Data) => <span className="tabular-nums whitespace-nowrap">{stamp(r.at)}</span> },
              {
                key: "title",
                label: "Событие",
                cell: (r: Data) => (
                  <div className="flex items-center gap-2"><i className={"adm-act-dot " + (GROUP_TONE[r.group] || "")} /><span>{r.title}</span></div>
                ),
              },
              {
                key: "who",
                label: "Кто",
                cell: (r: Data) => <Person id={r.telegram_id} username={r.username} name={r.first_name} admin={r.actor !== "user"} onOpen={open} />,
              },
              { key: "detail", label: "Подробности", cell: (r: Data) => <span className="text-xs text-muted-foreground break-words">{r.detail || "—"}</span> },
            ]}
          />
          {d && <Pager page={page} total={d.total} limit={d.limit} onChange={setPage} />}
        </>
      )}
    </div>
  );
}
